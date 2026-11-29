"""Recover thin red overprints using their appearance on independent approved photos."""
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from .local_stroke_repair import _directional_fill, _residual_read
from .supplier_text_locator import _red_strokes


def _crop(source):
    path, expected, bbox = source
    data = Path(path).read_bytes()
    if sha256(data).hexdigest() != expected:
        raise ValueError('STYLE_REFERENCE_CHANGED')
    with Image.open(BytesIO(data)) as original:
        box = tuple(round(v*n) for v,n in zip(bbox, original.size*2))
        return np.asarray(original.convert('RGB')), box


def _source(row):
    return row['path'], row['source'], tuple(row['bbox'])


def _registered_samples(anchor, sources):
    frame, (l,t,r,b) = _crop(anchor)
    template = _red_strokes(frame[t:b,l:r])
    h,w = template.shape
    output = []
    for source in dict.fromkeys([anchor, *sources]):
        image, (x,y,right,bottom) = _crop(source)
        # Small differences in the approved rectangular margins are translations.
        # Align the original pixels before combining independent samples.
        if abs((right-x)/w-1) > .10:
            continue
        margin = max(12, h//2)
        left,top = max(0,x-margin), max(0,y-margin)
        window = image[top:bottom+margin,left:right+margin]
        if window.shape[0] < h or window.shape[1] < w:
            continue
        response = cv2.matchTemplate(_red_strokes(window), template, cv2.TM_CCOEFF_NORMED)
        _,score,_,(dx,dy) = cv2.minMaxLoc(response)
        if score < .73:
            continue
        output.append(window[dy:dy+h,dx:dx+w])
    return output


@lru_cache(maxsize=16)
def _calibration(anchor, sources):
    samples = _registered_samples(anchor, sources)
    if len(samples) < 3:
        raise ValueError('INDEPENDENT_RED_STROKE_SAMPLES_REQUIRED')
    planes = np.float32([cv2.cvtColor(s,cv2.COLOR_RGB2YCrCb) for s in samples])
    ink = np.median([_red_strokes(s) for s in samples], axis=0)
    # Learn the per-pixel transfer function only from photos with stable background
    # colours on both sides of the line. Differently coloured toys supply contrast.
    borders = np.concatenate([planes[:,:2],planes[:,-2:]], axis=1)
    background = np.median(borders,axis=1,keepdims=True)
    scatter = np.max(np.abs(borders-background),axis=(1,3))[:,None,:,None]
    weights = 1/(1+(scatter/12)**3)
    def fit(weights):
        total = np.maximum(weights.sum(axis=0), 1e-7)
        base = (background*weights).sum(axis=0)/total
        marked = (planes*weights).sum(axis=0)/total
        delta = background-base
        variance = (delta[:,:,:,:1]**2*weights).sum(axis=0)/total
        slope = ((planes[:,:,:,:1]-marked[:,:,:1])*delta[:,:,:,:1]*weights).sum(axis=0)
        slope = np.clip(slope/np.maximum(variance*total,1e-7),0,1)
        return base,marked,variance,slope
    base,marked,var,slope = fit(weights)
    error = np.abs(planes[:,:,:,:1]-marked[:,:,:1]-(background[:,:,:,:1]-base[:,:,:1])*slope)
    weights = weights/(1+(error/9)**2)
    base,marked,var,slope = fit(weights)
    strong = ink > 30
    if strong.sum() < 32 or np.mean((var[:,:,0] > 300)[strong]) < .72:
        raise ValueError('RED_REFERENCE_BACKGROUND_CONTRAST_REQUIRED')
    # Luma and chroma have different sampling in a JPEG. A blur of the luma
    # stencil estimates how much background colour survives at the fringes.
    chroma_ink = marked[:,:,1]-128 - (base[:,:,1]-128)*slope[:,:,0]
    dense = (ink > 40) & (slope[:,:,0] < .55)
    if dense.sum() < 16:
        raise ValueError('RED_OVERPRINT_COLOUR_UNPROVEN')
    peak = np.percentile(chroma_ink[dense], 94)
    if peak < 15:
        raise ValueError('RED_OVERPRINT_COLOUR_UNPROVEN')
    # Estimate opaque ink chroma from the strongly coloured pixels, correcting
    # for attenuation to handle translucent lettering as well as solid strokes.
    full = np.median(chroma_ink[dense] / np.maximum(.2,1-slope[:,:,0][dense]))
    chroma_transmission = 1-np.clip(chroma_ink/max(peak,full),0,1)
    transmission = np.dstack([slope[:,:,0],chroma_transmission,chroma_transmission])
    intercept = marked - base*transmission
    return ink.astype(np.float32),transmission,intercept


def restore(rgb,mark):
    ref = mark.get('reference') or {}
    support = ref.get('red_supplier_support')
    if mark.get('content_type') != 'TEXT' or not support or ref.get('manual_strokes'):
        raise ValueError('APPROVED_RED_SUPPLIER_STROKES_REQUIRED')
    height,width = rgb.shape[:2]
    l,t,r,b = [round(v*n) for v,n in zip(mark['bbox'],(width,height,width,height))]
    if not (0 <= l < r <= width and 0 <= t < b <= height and 6 <= b-t <= 160 and 4*(b-t) <= r-l <= 1800):
        raise ValueError('RED_SUPPLIER_LINE_GEOMETRY_REQUIRED')
    # Validate identity on replay even if the fitted field is cached.
    keys = tuple(_source(row) for row in support)
    anchor = _source(ref)
    for path,expected,_ in set((anchor,*keys)):
        if sha256(Path(path).read_bytes()).hexdigest() != expected:
            raise ValueError('STYLE_REFERENCE_CHANGED')
    ink,transmission,intercept = _calibration(anchor,keys)
    size = (r-l,b-t)
    ink = cv2.resize(ink,size)
    transmission = cv2.resize(transmission,size)
    intercept = cv2.resize(intercept,size)
    tile = rgb[t:b,l:r]
    reading = _red_strokes(tile).astype(np.float32)
    if cv2.matchTemplate(reading,ink,cv2.TM_CCOEFF_NORMED)[0,0] < .78:
        raise ValueError('APPROVED_RED_STROKES_NOT_PRESENT')
    envelope = cv2.dilate((ink>12).astype(np.uint8),np.ones((5,5),np.uint8))>0
    footprint = envelope & ((ink>5) | np.any(abs(transmission-1)>.075,axis=2))
    mask = np.zeros((height,width),np.uint8)
    mask[t:b,l:r] = footprint*255
    padding = 18
    win = np.s_[max(0,t-padding):min(height,b+padding),max(0,l-padding):min(width,r+padding)]
    inside = np.s_[min(t,padding):min(t,padding)+b-t,min(l,padding):min(l,padding)+r-l]
    context = rgb[win]
    stencil = mask[win]
    estimated = cv2.inpaint(context,stencil,2,cv2.INPAINT_NS)
    directional,reliable = _directional_fill(context,stencil>0,estimated.astype(np.float32))
    estimated[reliable] = np.rint(directional[reliable]).clip(0,255).astype(np.uint8)
    prior = cv2.cvtColor(estimated[inside],cv2.COLOR_RGB2YCrCb).astype(np.float32)
    actual = cv2.cvtColor(tile,cv2.COLOR_RGB2YCrCb).astype(np.float32)
    # Stabilized inverse compositing preserves product detail transmitted through
    # the stroke and smoothly falls back to local interpolation for opaque ink.
    residual = actual-(transmission*prior+intercept)
    reconstructed = prior + transmission*residual/(transmission**2+.045)
    # Reflected highlights and JPEG subsampling can make inverse chroma unstable.
    # A recovered point must fit the local palette of neighbouring untouched
    # pixels. Flat background is constrained much more tightly than a seam.
    context_ycc = cv2.cvtColor(context,cv2.COLOR_RGB2YCrCb)
    support = stencil > 0
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(9,9))
    lo = cv2.erode(np.where(support[:,:,None],255,context_ycc).astype(np.uint8),kernel)[inside]
    hi = cv2.dilate(np.where(support[:,:,None],0,context_ycc).astype(np.uint8),kernel)[inside]
    near = np.where(lo <= hi, np.minimum(hi,np.maximum(lo,reconstructed)), prior)
    # Use the interpolated background where calibration and neighbouring
    # colour disagree. Preserve strong luminance changes at supported seams.
    blend = np.exp(-np.square((reconstructed-prior) / np.float32([38,12,12])))
    reconstructed = prior + blend*(near-prior)
    final = cv2.cvtColor(np.rint(reconstructed).clip(0,255).astype(np.uint8),cv2.COLOR_YCrCb2RGB)
    pixels = rgb.copy()
    baseline = estimated[inside]
    for correction in (final, baseline):
        repaired = pixels[t:b,l:r]
        repaired[footprint] = correction[footprint]
        signal = _red_strokes(repaired).astype(np.float32)
        if cv2.matchTemplate(signal,ink,cv2.TM_CCOEFF_NORMED)[0,0] > .22:
            continue
        try:
            _residual_read(tile,repaired,ink/95,baseline)
        except ValueError:
            continue
        return mask,pixels
    raise ValueError('RED_SUPPLIER_STROKES_REMAIN')
