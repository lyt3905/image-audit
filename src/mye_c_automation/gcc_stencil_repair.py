"""Recover the background under a registered GCC diagonal wordmark."""
import cv2
import numpy as np
from PIL import Image

from .global_styles import _GCC_REFERENCE, _GCC_STAMP, _GCC_STROKES, digest
from .local_stroke_repair import _directional_fill


def supports(mark):
    name = mark.get('watermark_id', '')
    if (mark.get('reference') or {}).get('manual_strokes'):
        return False
    return name.startswith('LIBRARY_GS_gcc-diagonal_') or (
        name.startswith('LIBRARY_GS_') and mark.get('source_store') == 'gcc-model-store'
        and mark.get('content_type') == 'TEXT' and mark.get('reading_target') == 'diagonal_down')


def _ink_contrast(rgb, sigma):
    # Absolute pinkness fails over blue wheels and bright metal. Subtract the
    # local background so the letter geometry is visible on either surface.
    color = rgb[:, :, 0].astype(np.float32) - rgb[:, :, 1].astype(np.float32)
    return np.clip(color - cv2.GaussianBlur(color, (0, 0), sigma), -20, 20)


def _bands(observed, pattern):
    return np.array([np.sum(observed[:, cols] * pattern[:, cols])
                     / max(1., np.sum(pattern[:, cols] ** 2))
                     for cols in np.array_split(np.arange(pattern.shape[1]), 4)])


def _register(rgb, mark, reference):
    height, width = rgb.shape[:2]
    l, t, r, b = [round(v*n) for v,n in zip(mark['bbox'], (width,height,width,height))]
    ref_h, ref_w = reference.shape[:2]
    if not (0 <= l < r <= width and 0 <= t < b <= height):
        raise ValueError('GCC_POSITION_OUTSIDE_IMAGE')
    if mark['watermark_id'].startswith('LIBRARY_GS_gcc-diagonal_'):
        sizes = [(r-l, b-t)]
    else:
        # A second approved sample may enclose the same print with wider
        # margins. Recover the precise stencil position within that match.
        scale = min(width, height) / 800
        sizes = [(round(ref_w*scale), round(ref_h*scale)), (ref_w,ref_h)]
    best = None
    for w,h in dict.fromkeys(sizes):
        if min(w,h) < 12 or not (.65 <= w*h / ((r-l)*(b-t)) <= 1.12):
            continue
        radius = max(2, round(w*.015))
        x, y = max(0,l-radius), max(0,t-radius)
        window = rgb[y:min(height,b+radius), x:min(width,r+radius)]
        if window.shape[1] < w or window.shape[0] < h:
            continue
        sigma = max(.8, 3*w/ref_w)
        pattern = np.clip(_ink_contrast(cv2.resize(reference,(w,h)),sigma), -12,16)
        scene = _ink_contrast(window,sigma)
        # Colour variation elsewhere in the rectangle is unrelated to the
        # letters (e.g. a blue model-name banner under the last word).
        support = (np.abs(pattern)>2).astype(np.uint8)
        scores = cv2.matchTemplate(scene, pattern, cv2.TM_CCORR_NORMED, mask=support)
        scores[~np.isfinite(scores)] = -1
        _, confidence, _, (dx,dy) = cv2.minMaxLoc(scores)
        strengths = _bands(scene[dy:dy+h,dx:dx+w],pattern)
        if confidence >= .28 and strengths.min() > .24 and strengths.mean() > .4:
            if best is None or confidence > best[0]:
                best = confidence, (x+dx,y+dy,w,h), pattern, sigma
    if best is None:
        raise ValueError('GCC_LETTER_GEOMETRY_UNPROVEN')
    return best[1:]


def _restore_edges(tile, base, stamp, glyph, mask):
    """Use structure transmitted through the ink where interpolation softens a seam."""
    stamp = stamp.astype(np.float32)
    background = base.astype(np.float32)
    intensity = stamp.mean(axis=2)
    letters = glyph > 0
    profile = intensity / max(1., np.percentile(intensity[letters],92))
    smooth_window = np.ones((7,7),np.uint8)
    spread = cv2.dilate(background,smooth_window)-cv2.erode(background,smooth_window)
    flat_ink = (profile > .5) & (spread.max(axis=2) < 20)
    dark = flat_ink & (background.max(axis=2) < 24)
    gain = 1.
    if dark.sum() >= 40:
        gain = np.clip(np.median((tile-background)[dark].mean(axis=1)/intensity[dark]),.65,1.25)
    # The packaged print was measured on black. Its strongest RGB component
    # bounds opacity from below. Flat, light areas allow a direct estimate.
    opacity = gain*np.percentile(stamp[:,:,0][letters],94)/255
    light = flat_ink & (background.mean(axis=2) > 72)
    if light.sum() >= 28:
        absorbed = (background+gain*stamp-tile).mean(axis=2)
        opacity = np.clip(np.median(absorbed[light]/(background.mean(axis=2)[light]*profile[light])),.05,.7)
    transmitted = (tile-gain*stamp)/np.maximum(.25,1-opacity*profile[:,:,None])
    guide = tile.copy()
    guide[mask] = np.rint(transmitted[mask]).clip(0,255).astype(np.uint8)
    # Letter-edge ringing from a compressed source is high frequency. Only
    # use the smoothed inverse to recover the structure of edges underneath.
    guide = cv2.GaussianBlur(guide,(0,0),max(.8,1.35*stamp.shape[1]/171))
    edge_window = np.ones((13,13),np.uint8)
    span = cv2.dilate(background,edge_window)-cv2.erode(background,edge_window)
    weight = .85*np.clip((span.max(axis=2)-20)/45,0,1)[:,:,None]
    return np.rint(background+weight*(guide-background)).clip(0,255).astype(np.uint8)


def restore(rgb, mark):
    if not supports(mark):
        raise ValueError('GCC_APPROVED_POSITION_REQUIRED')
    if (digest(_GCC_REFERENCE) != _GCC_STAMP or
            digest(_GCC_STROKES) != '6f52d8f2af7fe416e45112e69aa507280b9791ae5b0b148a92fde816919c7d5c'):
        raise ValueError('STYLE_REFERENCE_CHANGED')
    with Image.open(_GCC_REFERENCE) as im:
        reference = np.asarray(im.convert('RGB'))
        (x,y,w,h), pattern, sigma = _register(rgb,mark,reference)
    with Image.open(_GCC_STROKES) as im:
        glyph = cv2.resize(np.asarray(im.convert('L')), (w,h), interpolation=cv2.INTER_NEAREST)
    radius = max(1,round(3*w/171))
    margin = 2*radius + 12
    left,top = max(0,x-margin),max(0,y-margin)
    window = np.s_[top:y+h+margin,left:x+w+margin]
    tile = rgb[window]
    box = np.s_[y-top:y-top+h,x-left:x-left+w]
    mask = np.zeros(tile.shape[:2],np.uint8)
    mask[box] = glyph
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*radius+1,2*radius+1))
    mask = cv2.dilate(mask,kernel)
    base = cv2.inpaint(tile,mask,radius,cv2.INPAINT_NS)
    # Continue an edge when opposite unprinted pixels support it. Otherwise
    # interpolate locally; both branches cover the antialiased outline.
    directional, valid = _directional_fill(tile,mask>0,base.astype(np.float32))
    base[valid] = np.rint(.8*directional[valid]+.2*base[valid]).clip(0,255).astype(np.uint8)
    refined = _restore_edges(tile[box],base[box],cv2.resize(reference,(w,h)),glyph,mask[box]>0)
    if np.abs(_bands(_ink_contrast(refined,sigma),pattern)).max() <= .25:
        base[box] = refined
    if np.abs(_bands(_ink_contrast(base[box],sigma),pattern)).max() > .25:
        raise ValueError('GCC_STROKE_RESIDUAL')
    result = rgb.copy()
    result[window][mask>0] = base[mask>0]
    full = np.zeros(rgb.shape[:2],np.uint8)
    full[window] = mask
    return full,result
