"""Reconstruct a narrow approved shop inscription between two similar background strips."""
import cv2
import numpy as np


def _surface(image, left, top, right, bottom, depth):
    if top < depth or bottom + depth > image.shape[0]:
        return None
    before=image[top-depth:top,left:right].astype(np.float32)
    after=image[bottom:bottom+depth,left:right].astype(np.float32)
    start=np.median(before,axis=0)
    end=np.median(after,axis=0)
    # Both sample strips must themselves be stable. Reject texture or a boundary
    # visible on one side only; otherwise interpolation can carry it across a toy.
    scatter=max(np.quantile(np.abs(before-start),.96),np.quantile(np.abs(after-end),.96))
    if scatter>8 or np.max(np.abs(start-end))>36:
        return None
    if np.max(np.abs(np.diff(start,axis=0)),initial=0)>28 or np.max(np.abs(np.diff(end,axis=0)),initial=0)>28:
        return None
    fraction=(np.arange(bottom-top,dtype=np.float32)+.5+depth/2)/(bottom-top+depth)
    return start[None,:,:]*(1-fraction[:,None,None])+end[None,:,:]*fraction[:,None,None]


def _banner_surface(image, left, top, right, bottom):
    """Estimate the colour of a caption band from parallel margins across the inscription."""
    h, w = bottom - top, right - left
    # A tight crop occasionally cuts the antialiasing. Also try the nearest
    # external margin, but require the same base colour on both sides.
    depth = max(2, min(5, h // 10))
    upper = [image[top:top + depth, left:right]]
    lower = [image[bottom - depth:bottom, left:right]]
    if top >= depth:
        upper.append(image[top-depth:top, left:right])
    if bottom + depth <= len(image):
        lower.append(image[bottom:bottom+depth, left:right])
    tile = image[top:bottom, left:right].astype(np.float32)
    for first in upper:
        for last in lower:
            a, b = np.median(first, axis=0), np.median(last, axis=0)
            base_a, base_b = np.median(a, axis=0), np.median(b, axis=0)
            if np.max(np.abs(base_a-base_b)) > 20:
                continue
            good = (np.max(np.abs(a-base_a), axis=1) <= 18) & (np.max(np.abs(b-base_b), axis=1) <= 18)
            if good.mean() < .83:
                continue
            # Gaps of one or two pixels can be ink fringe. A wider
            # discontinuity can instead be package trim and stays untouched.
            good = cv2.morphologyEx(good.astype(np.uint8)[None,:], cv2.MORPH_CLOSE,
                                    np.ones((1,3),np.uint8))[0].astype(bool)
            columns = np.flatnonzero(good)
            if np.diff(columns).max(initial=1) > max(3, round(.12*h)):
                # A gap inside the word leaves an obvious rectangular fragment.
                # A contrasting trim at the ends still stays outside the repair.
                continue
            frac = (np.arange(h, dtype=np.float32) + .5) / h
            bg = base_a + (base_b-base_a) * frac[:,None,None]
            delta = np.max(np.abs(tile-bg),axis=2)
            support = (delta < 18) & good
            if support.mean() < .27 or np.quantile(support.mean(axis=0)[good],.12) < .10:
                continue
            # Check that ink is spread along this line. A single foreground
            # object in an otherwise flat area is not a caption.
            ink = (delta > 20) & good
            if not .02 < ink.mean() < .7 or sum(x.mean() > .045 for x in np.array_split(ink, 8, axis=1)) < 5:
                continue
            predicted = np.where(good[None,:,None], bg, tile)
            return predicted, good
    return None


def restore(rgb, mark):
    if mark.get('content_type')!='TEXT':
        raise ValueError('NARROW_TEXT_REQUIRED')
    height,width=rgb.shape[:2]
    l,t,r,b=[round(n*v) for n,v in zip((width,height,width,height),mark['bbox'])]
    w,h=r-l,b-t
    if not (0<=l<r<=width and 0<=t<b<=height and 3<=h and 2.5*h<=w and w*h<=.21*height*width):
        raise ValueError('NARROW_TEXT_REQUIRED')
    depth=max(3,min(8,round(h*.26)))
    surfaces=[]
    vertical=_surface(rgb,l,t,r,b,depth)
    if vertical is not None:
        surfaces.append(vertical)
    horizontal=_surface(rgb.transpose(1,0,2),t,l,b,r,depth)
    if horizontal is not None:
        surfaces.append(horizontal.transpose(1,0,2))
    tile=rgb[t:b,l:r].astype(np.float32)
    best=None
    for background in surfaces:
        delta=np.abs(tile-background).max(axis=2)
        # The unlettered field must continue inside the approval and along its
        # perimeter. A single broad contrasting patch is not lettering.
        border=np.concatenate([delta[0],delta[-1],delta[:,0],delta[:,-1]])
        ink=delta>12
        if np.quantile(border,.91)>17 or np.mean(delta<7)<.47 or not .009<ink.mean()<.52:
            continue
        n,labels,stats,_=cv2.connectedComponentsWithStats(ink.astype(np.uint8))
        sizes=stats[1:,cv2.CC_STAT_AREA]
        if n<3 or (sizes>=max(2,h//6)).sum()<2 or sizes.max()>.25*ink.size:
            continue
        if (np.flatnonzero(ink.any(axis=0)).size < .26*w or
                any(c[cv2.CC_STAT_HEIGHT]>=.95*h and c[cv2.CC_STAT_AREA]>.08*ink.size for c in stats[1:])):
            continue
        score=float(np.quantile(delta,.42)+np.quantile(border,.85))
        if best is None or score<best[0]:
            best=(score,ink,background)
    if best is None:
        banner = _banner_surface(rgb,l,t,r,b)
        if banner is not None:
            field,valid_columns = banner
            ink = (np.max(np.abs(tile-field),axis=2)>9) & valid_columns
            best = (0,ink,field)
    if best is None:
        raise ValueError('SHOP_TEXT_BACKGROUND_UNPROVEN')
    _,ink,background=best
    footprint=cv2.dilate(ink.astype(np.uint8),np.ones((5,5),np.uint8))>0
    proposal=np.rint(background).clip(0,255).astype(np.uint8)
    changed=footprint & np.any(rgb[t:b,l:r]!=proposal,axis=2)
    if not changed.any():
        raise ValueError('NO_LOCAL_PIXEL_CHANGE')
    mask=np.zeros((height,width),np.uint8)
    mask[t:b,l:r][changed]=255
    result=rgb.copy()
    result[t:b,l:r][changed]=proposal[changed]
    return mask,result
