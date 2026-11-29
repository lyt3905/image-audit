"""Remove narrow coloured shop lettering corroborated by a second photograph."""
from hashlib import sha256
from pathlib import Path

import cv2
import numpy as np
from PIL import Image


def _pigment(tile, channel, kernel):
    colour = tile.astype(np.float32)
    others = [i for i in range(3) if i != channel]
    excess = colour[:,:,channel] - colour[:,:,others].max(axis=2)
    smooth = cv2.medianBlur(excess,5)
    contrast = excess - cv2.morphologyEx(smooth,cv2.MORPH_OPEN,kernel)
    return (excess > 23) & (contrast > 12)


def _broken_edges(candidate, mask, bounds):
    """Require high-contrast seams visible above and below a word to continue through it."""
    l,t,r,b = bounds
    height,width = mask.shape
    if t<5 or b+5>height:
        return False
    ys = np.arange(t-5,b+5)
    gray = cv2.cvtColor(candidate,cv2.COLOR_RGB2GRAY)
    gradient = cv2.Sobel(gray,cv2.CV_32F,1,0,ksize=3)/4
    lines = {}
    for slope in np.linspace(-1.2,1.2,25):
        offsets = np.rint(slope*(ys-(t+b)*.5)).astype(int)
        xx = np.clip(np.arange(l,r)[None,:]+offsets[:,None],0,width-1)
        response = gradient[ys[:,None],xx]
        top,bottom = np.median(response[:6],axis=0),np.median(response[-6:],axis=0)
        common = np.minimum(abs(top),abs(bottom)) * (top*bottom>0)
        for x in np.flatnonzero(common>24):
            edited = mask[ys,xx[:,x]]>0
            if edited.sum()<max(5,(b-t)//5):
                continue
            along = response[edited,x] * np.sign(top[x])
            anchor = int(xx[2,x])
            key = (anchor//5, int(np.sign(top[x])))
            survival = float((along>=max(6,.40*common[x])).mean())
            lines.setdefault(key,[]).append((common[x],survival))
    # A diagonal can connect two unrelated edges. Prefer a supported
    # continuation of the same upper edge over a competing broken hypothesis.
    failed = 0
    for hypotheses in lines.values():
        strength = max(value for value,_ in hypotheses)
        if max(survival for value,survival in hypotheses if value>=.72*strength) < .5:
            failed += 1
    return failed >= 3


def restore(rgb, mark):
    ref = mark.get('reference') or {}
    if mark.get('content_type') != 'TEXT' or not ref.get('path') or not ref.get('bbox') or ref.get('manual_strokes'):
        raise ValueError('LETTERING_REFERENCE_REQUIRED')
    height,width = rgb.shape[:2]
    l,t,r,b = [round(v*n) for v,n in zip(mark['bbox'],(width,height,width,height))]
    w,h = r-l,b-t
    if min(l,t)<0 or r>width or b>height or not (8<=h<=120 and 3.5*h<=w<=1200):
        raise ValueError('NARROW_COLOUR_LETTERING_REQUIRED')
    path = Path(ref['path'])
    if sha256(path.read_bytes()).hexdigest() != ref.get('source'):
        raise ValueError('STYLE_REFERENCE_CHANGED')
    with Image.open(path) as original:
        box = tuple(round(v*n) for v,n in zip(ref['bbox'],original.size*2))
        reference = np.asarray(original.convert('RGB').crop(box).resize((w,h),Image.Resampling.BILINEAR))
    tile = rgb[t:b,l:r]
    # If both crops share the same background, common colour is insufficient
    # to distinguish lettering from the manufacturer's artwork.
    difference = np.abs(tile.astype(np.int16)-reference).max(axis=2)
    if (difference > 28).mean() < .24:
        raise ValueError('INDEPENDENT_LETTERING_BACKGROUND_REQUIRED')
    k = min(19,max(7,(h//2)|1))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(k,k))
    best = None
    margin = min(6,max(2,h//5))
    for channel in range(3):
        a = _pigment(reference,channel,kernel).astype(np.uint8)
        g = _pigment(tile,channel,kernel).astype(np.uint8)
        if not (.04 < a.mean() < .57 and .04 < g.mean() < .57):
            continue
        pad = np.pad(g,margin)
        scores = cv2.matchTemplate(pad,a,cv2.TM_CCORR_NORMED)
        _,score,_,(tx,ty) = cv2.minMaxLoc(scores)
        if score < .53:
            continue
        aligned = cv2.warpAffine(a,np.float32([[1,0,tx-margin],[0,1,ty-margin]]),(w,h))
        small = np.ones((3,3),np.uint8)
        close = cv2.dilate(aligned,small)>0
        # Demand independent agreement in all sections of the word, not just
        # a single logo or an unrelated red product part on one side.
        agreement = (g>0) & close
        bands = np.array_split(np.arange(w),6)
        if any(agreement[:,xs].sum() < max(3,.40*aligned[:,xs].sum()) for xs in bands):
            continue
        if (close & (g>0)).sum()/max(1,g.sum()) < .53:
            continue
        # Limit the editable footprint to the approved geometry. A saturated
        # product edge sharing the colour cannot grow the mask beyond it.
        shared = cv2.dilate(g,small).astype(bool) & close
        stencil = cv2.dilate(shared.astype(np.uint8), np.ones((5,5),np.uint8))
        if stencil.mean() > .68 or any(stencil[:,xs].mean() < .08 for xs in bands):
            continue
        if best is None or score>best[0]:
            best = score,stencil,channel
    if best is None:
        raise ValueError('COLOURED_LETTERS_NOT_CORROBORATED')
    score,stencil,channel = best
    mask = np.zeros((height,width),np.uint8)
    mask[t:b,l:r] = stencil*255
    candidate = cv2.inpaint(rgb,mask,3,cv2.INPAINT_TELEA)
    if _broken_edges(candidate,mask,(l,t,r,b)):
        from .local_stroke_repair import _directional_fill
        # A thin opaque stroke can have similar clean samples on opposite
        # sides along a product edge. Retry those supported pixels only.
        margin = 20
        window = np.s_[max(0,t-margin):min(height,b+margin),max(0,l-margin):min(width,r+margin)]
        filled,valid = _directional_fill(rgb[window],mask[window]>0,candidate[window].astype(np.float32))
        candidate[window][valid] = np.rint(filled[valid]).clip(0,255).astype(np.uint8)
        if _broken_edges(candidate,mask,(l,t,r,b)):
            raise ValueError('PRODUCT_EDGE_DISCONTINUITY')
    residue = _pigment(candidate[t:b,l:r],channel,kernel)
    if (residue & (stencil>0)).sum()> .22*max(1,(_pigment(tile,channel,kernel) & (stencil>0)).sum()):
        raise ValueError('COLOURED_EDGE_STILL_VISIBLE')
    return mask,candidate
