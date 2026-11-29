"""Recover a dense approved inscription when its enclosing strip proves a continuous field."""
import cv2
import numpy as np


def restore(rgb, mark):
    H,W = rgb.shape[:2]
    l,t,r,b = [round(v*n) for v,n in zip(mark['bbox'],(W,H,W,H))]
    w,h = r-l,b-t
    if mark.get('content_type')!='TEXT' or not (4*h<=w and 9<=h<=160 and w*h<.12*W*H):
        raise ValueError('NARROW_CAPTION_REQUIRED')
    # The match can cut a shadow or the tops of capitals. Seek an enclosing
    # border of clean colour on all four sides, within a bounded distance.
    pad = min(18,max(5,round(.42*h)))
    sample = min(18,max(6,h//4))
    x0,x1 = l-pad,r+pad
    y0,y1 = max(0,t-pad),min(H,b+pad+1)
    if x0<sample or x1+sample>W or y1-y0<11:
        raise ValueError('CAPTION_SIDE_WITNESSES_MISSING')
    image=rgb[y0:y1].astype(np.float32)
    left=image[:,x0-sample:x0]
    right=image[:,x1:x1+sample]
    start,end=np.median(left,axis=1),np.median(right,axis=1)
    absmax=lambda a:np.max(np.abs(a),axis=-1)
    scatter=np.maximum(np.quantile(absmax(left-start[:,None]),.92,axis=1),
                       np.quantile(absmax(right-end[:,None]),.92,axis=1))
    stable=(scatter<=12)&(absmax(start-end)<=26)
    frac=(np.arange(x1-x0,dtype=np.float32)+.5)/(x1-x0)
    field=start[:,None,:]*(1-frac[None,:,None])+end[:,None,:]*frac[None,:,None]
    tile=image[:,x0:x1]
    deviation=absmax(tile-field)
    # Require an uninterrupted background rim. A thin crossing wire or a
    # package outline can occupy too few pixels to affect a percentile.
    rim=stable & ((deviation>52).sum(axis=1)<=1) & (np.quantile(deviation,.98,axis=1)<=36) & (np.quantile(deviation,.85,axis=1)<=20)
    centre=(t+b)//2-y0
    top=np.flatnonzero(rim & (np.arange(len(rim))<centre))
    bottom=np.flatnonzero(rim & (np.arange(len(rim))>centre))
    if not top.size or not bottom.size:
        raise ValueError('CAPTION_CONTINUOUS_BORDER_MISSING')
    a,z=top[-1],bottom[0]
    if z-a<.44*h or not stable[a:z+1].all():
        raise ValueError('CAPTION_SIDES_DIFFER')
    base=(start[a:z+1]+end[a:z+1])*.5
    if absmax(base-np.median(base,axis=0)).max()>24:
        raise ValueError('CAPTION_CROSSES_COLOUR_BOUNDARY')
    delta=deviation[a:z+1]
    ink=delta>22
    if not .035<ink.mean()<.86 or ink[:,:2].any() or ink[:,-2:].any():
        raise ValueError('CAPTION_INK_NOT_ENCLOSED')
    # Bind the edited components to the word's matched footprint. Separate
    # nearby captions that happen to share the field cannot be added.
    n,labels,stats,_=cv2.connectedComponentsWithStats(np.uint8(ink))
    keep=np.zeros(n,bool)
    for i,(x,y,ww,hh,area) in enumerate(stats[1:],1):
        xmid=x0+x+ww/2
        ymid=y0+a+y+hh/2
        if l<=xmid<r and t-.12*h<=ymid<b+.12*h and area>=2:
            keep[i]=True
    seed=keep[labels]
    span=np.flatnonzero(seed.any(axis=0))
    if span.size<.37*w or span[-1]-span[0]<.65*w or seed.sum()<.89*ink.sum():
        raise ValueError('CAPTION_STROKES_NOT_BOUND')
    near=cv2.dilate(np.uint8(seed),np.ones((5,5),np.uint8))>0
    selected=near & (delta>2)
    yslice=slice(y0+a,y0+z+1)
    mask=np.zeros((H,W),np.uint8)
    mask[yslice,x0:x1]=selected.astype(np.uint8)*255
    result=rgb.copy()
    result[yslice,x0:x1][selected]=np.rint(field[a:z+1][selected]).astype(np.uint8)
    return mask,result
