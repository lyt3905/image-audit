"""Local repairs for an already matched supplier mark on a flat field or across several images."""
from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import cv2
import numpy as np
from PIL import Image


def _box(mark,width,height):
    return [round(v*n) for v,n in zip(mark['bbox'],(width,height,width,height))]


def solid_logo(rgb,mark):
    """Interpolate an isolated coloured graphic from the background along each row."""
    kind = mark.get('content_type')
    if kind not in ('TEXT_AND_GRAPHIC','GRAPHIC','LOGO','TEXT'):
        raise ValueError('SOLID_COLOUR_LOGO_REQUIRED')
    height,width=rgb.shape[:2]
    bounds = _box(mark,width,height)
    l,t,r,b = bounds
    if kind == 'TEXT':
        # A tight box can end at the last coloured pixel. Use context to
        # establish the field while keeping writes inside the approved word.
        extra = max(3,min(9,round(.10*min(r-l,b-t))))
        l,t,r,b = max(0,l-extra),max(0,t-extra),min(width,r+extra),min(height,b+extra)
    w,h=r-l,b-t
    if min(w,h)<8:
        raise ValueError('SOLID_COLOUR_REGION_TOO_SMALL')
    pad=max(3,min(8,round(.10*min(w,h))))
    # Sample outside the approved crop on each available side. This also
    # reconstructs a horizontal photo frame when the approved box crosses it.
    bands=[v for v in (rgb[t:b,max(0,l-pad):l],rgb[t:b,r:min(width,r+pad)]) if v.shape[1]>=2]
    if not bands:
        raise ValueError('SOLID_FIELD_UNPROVEN')
    samples=np.concatenate(bands,axis=1).astype(np.int16)
    bg=np.rint(np.median(samples,axis=1)).astype(np.int16)
    stable=np.max(np.abs(samples-bg[:,None,:]),axis=2)
    if (np.quantile(stable,.88)>9 or (np.max(np.abs(bg-np.median(bg,axis=0)),axis=1)<=10).mean()<.82):
        raise ValueError('SOLID_FIELD_UNPROVEN')
    tile=rgb[t:b,l:r].astype(np.int16)
    delta=np.max(np.abs(tile-bg[:,None,:]),axis=2)
    ink=delta>20
    # A coloured mark must have an isolated shape on the field. A box through
    # packaging or the edge of a product is left to the other repair methods.
    chromatic=np.ptp(tile,axis=2)>45
    if (not .012<ink.mean()<.68 or (ink&chromatic).sum()<max(12,.009*ink.size)
            or ink[:,0].mean()>.08 or ink[:,-1].mean()>.08 or ink[0].mean()>.08 or ink[-1].mean()>.08):
        raise ValueError('SOLID_LOGO_NOT_ISOLATED')
    count,labels,stats,_=cv2.connectedComponentsWithStats(ink.astype(np.uint8))
    keep=stats[:,cv2.CC_STAT_AREA]>=max(2, round(.0001*ink.size))
    keep[0]=False
    seed=keep[labels].astype(np.uint8)
    if not seed.any():
        raise ValueError('SOLID_LOGO_MASK_EMPTY')
    nearby=cv2.dilate(seed,cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(7,7)))
    selected=(nearby>0)&(delta>0)
    if np.any(stable.max(axis=1)[selected.any(axis=1)]>22):
        raise ValueError('SOLID_FIELD_EDGE_CHANGED')
    if kind == 'TEXT':
        left,top,right,bottom = bounds
        inside = np.zeros_like(selected)
        inside[top-t:bottom-t,left-l:right-l] = True
        if (ink & ~inside).sum() > max(4,.009*ink.sum()):
            raise ValueError('TEXT_CONTINUES_OUTSIDE_APPROVAL')
        selected &= inside
    mask=np.zeros((height,width),np.uint8)
    mask[t:b,l:r]=selected.astype(np.uint8)*255
    result=rgb.copy()
    result[t:b,l:r][selected]=np.broadcast_to(bg[:,None,:],tile.shape)[selected].astype(np.uint8)
    return mask,result


def _signal(tile, sign):
    gray=cv2.cvtColor(tile,cv2.COLOR_RGB2GRAY)
    if sign<0:
        gray=255-gray
    blur=cv2.medianBlur(gray,7).astype(np.float32)
    # Evidence on bright, smoothly varying backgrounds is far less confounded
    # than a product outline. Do not give re-encodings additional votes.
    kernel=np.ones((5,5),np.uint8)
    spread=cv2.dilate(blur,kernel)-cv2.erode(blur,kernel)
    weight=np.exp(-spread/14)*(blur/255.)**2
    frac=np.clip(1-gray/np.maximum(blur,1),-.18,.30)
    return frac,weight


def _same_stroke_evidence(first,second):
    """A second plate can corroborate an approved shape but cannot authorize a new location."""
    for sign in (1,-1):
        a,wa=_signal(first,sign);b,wb=_signal(second,sign)
        free=(a>.027)&(wa>.045)&(wb>.05)
        if free.sum()<max(32,.007*free.size) or (b[free]>.015).mean()<.50:
            continue
        aw=np.clip(a[free],0,.12);sw=np.sqrt(wa[free]*wb[free])
        corr_b=np.clip(b,-.02,.12)
        def correlation(values):
            bs=values[free]
            norm=np.sqrt(np.sum(sw*aw*aw)*np.sum(sw*bs*bs))
            return float(np.sum(sw*aw*bs)/max(norm,1.e-9))
        signal=correlation(corr_b)
        # Different offsets are explicit controls for accidental product texture.
        offsets=[correlation(np.roll(corr_b,k,axis=ax)) for ax in (0,1) for k in (-5,5)]
        if signal>.68 and signal>max(offsets)+.19:
            return True
    return False


class RepeatedStrokes:
    def __init__(self,inventory,entries):
        self.contents=inventory['contents']
        self.groups=defaultdict(list)
        for key,entry in entries.items():
            for hit in entry.get('approved_matches',[]):
                self.groups[hit['style']].append((key,tuple(hit['bbox'])))
        self._template=lru_cache(maxsize=18)(self._template)
        self._scene=lru_cache(maxsize=48)(self._scene)
        self._photo=lru_cache(maxsize=8)(self._photo)

    def _photo(self,key):
        data=Path(self.contents[key]['file']).read_bytes()
        if sha256(data).hexdigest()!=key:
            raise ValueError('REPEATED_STROKE_SOURCE_CHANGED')
        with Image.open(BytesIO(data)) as im:
            return im.convert('RGB')

    def _scene(self,key):
        return np.asarray(self._photo(key).resize((24,24),Image.Resampling.BILINEAR)).astype(np.int16)

    def _template(self,style,w,h):
        tiles=[]; scenes=[]
        for key,box in self.groups[style]:
            scene=self._scene(key)
            if any(np.mean(np.abs(scene-other))<5 for other in scenes):
                continue
            v=self.contents[key]
            l,t,r,b=_box(dict(bbox=box),v['width'],v['height'])
            if min(r-l,b-t)<5 or abs((r-l)/(b-t)/(w/h)-1)>.09:
                continue
            crop=self._photo(key).crop((l,t,r,b))
            tile=np.array(crop.resize((w,h), Image.Resampling.BILINEAR))
            if any(np.mean(np.abs(tile.astype(np.int16)-other.astype(np.int16)))<7 for other in tiles):
                continue
            tiles.append(tile); scenes.append(scene)
            if len(tiles)>=16:
                break
        if tiles and len(tiles)<4:
            # A repeated overlay may only be recognized by the first pass on a
            # few pictures. Read the same normalized region in other views as
            # witnesses. These unapproved photos never become edit targets.
            anchors=tiles.copy()
            geometries=list(dict.fromkeys(box for _,box in self.groups[style]))[:3]
            keys=list(self.contents)
            if len(keys)>28:
                keys=[keys[i] for i in np.linspace(0,len(keys)-1,28,dtype=int)]
            for key in keys:
                v=self.contents[key]
                scene=self._scene(key)
                if any(np.mean(np.abs(scene-other))<5 for other in scenes):
                    continue
                for box in geometries:
                    l,t,r,b=_box(dict(bbox=box),v['width'],v['height'])
                    if min(r-l,b-t)<5:continue
                    crop=self._photo(key).crop((l,t,r,b))
                    tile=np.array(crop.resize((w,h),Image.Resampling.BILINEAR))
                    if (all(np.mean(np.abs(tile.astype(np.int16)-o.astype(np.int16)))>=7 for o in tiles)
                            and any(_same_stroke_evidence(a,tile) for a in anchors)):
                        tiles.append(tile); scenes.append(scene)
                        break
                if len(tiles)>=12:break
        if len(tiles)<3:
            raise ValueError('REPEATED_STROKES_NEED_DISTINCT_VIEWS')
        templates=[]
        for sign in (1,-1):
            residual,weights=map(np.stack,zip(*(_signal(tile,sign) for tile in tiles)))
            votes=(residual>.018)&(weights>.035)
            support=votes.sum(axis=0)>=max(2,int(np.ceil(.42*len(tiles))))
            # Limit large outliers before averaging. Surface texture on any one
            # image cannot determine the alpha map.
            amplitude=(np.clip(residual,-.02,.22)*weights).sum(0)/np.maximum(.02,weights.sum(0))
            mask=support&(amplitude>.014)
            n,lab,stat,_=cv2.connectedComponentsWithStats(mask.astype(np.uint8))
            keep=stat[:,cv2.CC_STAT_AREA]>=3;keep[0]=False
            mask=keep[lab]
            fraction=mask.mean()
            if not .009<fraction<.44 or mask.sum()<12:
                continue
            score=float(np.sum(amplitude[mask]*votes.sum(0)[mask]))
            spread=cv2.dilate(mask.astype(np.uint8),np.ones((3,3),np.uint8))>0
            alpha=np.where(spread,np.clip(amplitude,0,.22),0)
            templates.append((score,sign,alpha,len(tiles)))
        if not templates:
            raise ValueError('REPEATED_STROKE_GEOMETRY_UNPROVEN')
        return max(templates,key=lambda tpl:tpl[0])[1:]

    def propose(self,rgb,mark,source_sha):
        height,width=rgb.shape[:2]
        l,t,r,b=_box(mark,width,height);w,h=r-l,b-t
        if min(w,h)<7 or w*h>.25*width*height or max(w,h)>1200:
            raise ValueError('REPEATED_STROKE_GEOMETRY_UNSUPPORTED')
        sign,alpha,count=self._template(mark['style'],w,h)
        tile=rgb[t:b,l:r]
        residual,weight=_signal(tile,sign)
        selected=alpha>.015
        supported=selected&(weight>.025)
        threshold=np.maximum(.012,.33*alpha)
        if (supported.sum()<12 or (residual[supported]>threshold[supported]).mean()<.56):
            raise ValueError('REPEATED_STROKES_ABSENT_ON_TARGET')
        # Invert only the estimated ink opacity. This preserves covered edges
        # and text. Use subpixel interpolation on near-flat areas to smooth JPEG
        # halos that a multiplicative correction alone may leave visible.
        ink=0 if sign==1 else 255
        recovered=np.clip((tile.astype(np.float32)-ink*alpha[:,:,None])/(1-alpha[:,:,None]),0,255)
        local=(alpha>.007).astype(np.uint8)*255
        inpaint=cv2.inpaint(tile,local,2,cv2.INPAINT_TELEA)
        gray=cv2.medianBlur(cv2.cvtColor(tile,cv2.COLOR_RGB2GRAY),7)
        kernel=np.ones((7,7),np.uint8)
        span=(cv2.dilate(gray,kernel)-cv2.erode(gray,kernel)).astype(np.float32)
        blend=(.65*np.clip(1-span/16,0,1))[:,:,None]
        proposal=np.rint(inpaint*blend+recovered*(1-blend)).astype(np.uint8)
        result=rgb.copy()
        result[t:b,l:r][local>0]=proposal[local>0]
        mask=np.zeros(rgb.shape[:2],np.uint8);mask[t:b,l:r]=local
        return mask,result,dict(independent_views=count,ink_polarity='dark' if sign==1 else 'light',
                                covered_pixels=int(selected.sum()))



@lru_cache(maxsize=40)
def _reference_stamp(content,box,w,h):
    with Image.open(BytesIO(content)) as image:
        patch=image.convert('RGB').crop([round(n*v) for n,v in zip(image.size*2,box)])
        ref=np.asarray(patch.resize((w,h),Image.Resampling.BILINEAR)).astype(np.float32)
    edges=np.concatenate((ref[0],ref[-1],ref[:,0],ref[:,-1]))
    bg=np.median(edges,axis=0)
    if np.quantile(np.abs(edges-bg).max(1),.90)>8:
        raise ValueError('REFERENCE_FIELD_NOT_UNIFORM')
    delta=ref-bg
    magnitude=np.abs(delta).max(2)
    ink=magnitude>5
    if not .012<ink.mean()<.72 or np.percentile(magnitude[ink],88)<14 or ink.sum()<12:
        raise ValueError('REFERENCE_STENCIL_UNPROVEN')
    # Group anti-aliased samples by their ink direction from the same background.
    # This handles both multi-colour graphics and pale monochrome marks.
    direction=np.rint(delta/np.maximum(magnitude[:,:,None],1)*4).astype(np.int16)+4
    group=direction[:,:,0]*81+direction[:,:,1]*9+direction[:,:,2]
    density=np.zeros_like(magnitude)
    for ink_colour in np.unique(group[ink]):
        select=(group==ink_colour)&ink
        density[select]=np.minimum(1,magnitude[select]/max(12,np.percentile(magnitude[select],95)))
    return bg,delta,density,ink


def _directional_fill(tile, ink, smoothed):
    """Interpolate along a continuous colour surface across a thin opaque stroke.
    
    An interpolation across opposite sides of a black/yellow edge creates a
    third colour. Prefer opposed clean samples on the same surface; no such
    samples means there is no locally supported direction.
    """
    y,x=np.where(ink)
    out=smoothed.copy()
    reliable=np.zeros(ink.shape,bool)
    if not len(y):
        return out,reliable
    h,w=ink.shape
    selected=np.full(len(y),np.inf,np.float32)
    for dx,dy in ((1,0),(0,1),(1,1),(1,-1),(2,1),(1,2),(2,-1),(1,-2)):
        pair=[]
        for side in (-1,1):
            step=np.zeros(len(y),np.int16)
            position=np.zeros((len(y),3),np.float32)
            for k in range(1, min(16,max(w,h))+1):
                sx=x+side*k*dx;sy=y+side*k*dy
                valid=(sx>=0)&(sx<w)&(sy>=0)&(sy<h)&(step==0)
                ids=np.flatnonzero(valid)
                ids=ids[~ink[sy[ids],sx[ids]]]
                step[ids]=k;position[ids]=tile[sy[ids],sx[ids]]
                if np.all(step):
                    break
            pair.append((step,position))
        (sl,pl),(sr,pr)=pair
        delta=np.max(np.abs(pl-pr),axis=1)
        span=(sl+sr)*np.hypot(dx,dy)
        cost=delta+1.1*span
        take=(sl>0)&(sr>0)&(span<=18)&(delta<34)&(cost<selected)
        den=np.maximum(sl+sr,1)
        interpolated=(pl*sr[:,None]+pr*sl[:,None])/den[:,None]
        out[y[take],x[take]]=interpolated[take]
        reliable[y[take],x[take]]=True
        selected[take]=cost[take]
    return out,reliable


def _residual_read(tile,candidate,stencil,estimate):
    """Read the original stroke geometry with both signs after the proposed repair."""
    size=min(tile.shape[:2]);k=min(11,max(3,size//2))|1
    template=stencil-cv2.medianBlur(np.rint(stencil*255).astype(np.uint8),k)/255.
    # Use an RGB matched filter: a dark ghost of originally white lettering
    # reverses polarity but retains the same stroke geometry.
    source=tile.astype(np.float32)-cv2.medianBlur(tile,k).astype(np.float32)
    final=candidate.astype(np.float32)-cv2.medianBlur(candidate,k).astype(np.float32)
    base=np.rint(np.clip(estimate,0,255)).astype(np.uint8)
    scene=np.max(np.abs(base.astype(np.int16)-cv2.medianBlur(base,k).astype(np.int16)),axis=2)
    support=np.abs(template)>.15
    if support.sum()<12:
        raise ValueError('REFERENCE_STROKE_CLEARANCE_UNPROVEN')
    w=template/(1+scene/14)
    windows=np.array_split(np.arange(tile.shape[1]),min(4,max(1,tile.shape[1]//18)))
    ratios=[];suspect=0
    for xs in [np.arange(tile.shape[1]),*windows]:
        choose=support[:,xs]
        if choose.sum()<8:
            continue
        signal=w[:,xs][choose]
        power=float(np.sum(template[:,xs][choose]*signal))
        if power<2:continue
        before=np.sum(source[:,xs][choose]*signal[:,None],axis=0)/power
        after=np.sum(final[:,xs][choose]*signal[:,None],axis=0)/power
        peak=float(np.max(np.abs(after)));baseline=float(np.max(np.abs(before)))
        ratio=peak/max(baseline,1)
        ratios.append(ratio)
        if peak>max(7.,.27*baseline):
            suspect+=1
            if len(ratios)==1 and peak>max(9.,.36*baseline):
                raise ValueError('VISIBLE_POSITIVE_OR_NEGATIVE_STROKE_RESIDUAL')
    if suspect>=2:
        raise ValueError('VISIBLE_POSITIVE_OR_NEGATIVE_STROKE_RESIDUAL')
    # Removing bright cores while leaving dark outlines can cancel in a signed
    # correlation. Compare absolute high-frequency energy at the glyph edges
    # against the neighbouring flat background as a second, polarity-free read.
    envelope=cv2.dilate((stencil>.15).astype(np.uint8),np.ones((3,3),np.uint8))>0
    far=cv2.dilate((stencil>.10).astype(np.uint8),np.ones((7,7),np.uint8))==0
    if far.sum()>=24 and envelope.sum()>=20:
        def ripple(photo):
            gray=cv2.cvtColor(photo,cv2.COLOR_RGB2GRAY).astype(np.float32)
            return np.abs(gray-cv2.medianBlur(gray,5))
        old=ripple(tile); new=ripple(candidate)
        floor=float(np.percentile(new[far],90))
        if floor<6 and new[envelope].mean()>max(6,floor+4,.40*old[envelope].mean()):
            raise ValueError('VISIBLE_STROKE_OUTLINE_ON_FLAT_BACKGROUND')
    return dict(stroke_response_remaining=round(ratios[0],4) if ratios else None)


def reference_strokes(rgb,mark):
    """Use the regular approved template first; realign narrow light lettering if needed."""
    try:
        return _reference_strokes(rgb,mark)
    except ValueError as exc:
        reason=str(exc)
        if mark.get('content_type')!='TEXT' or reason not in {
                'OPAQUE_TEXT_ON_COMPLEX_SURFACE_UNPROVEN','REFERENCE_STROKES_NOT_PRESENT',
                'VISIBLE_POSITIVE_OR_NEGATIVE_STROKE_RESIDUAL','REFERENCE_STROKES_ONLY_PARTIALLY_CLEARED',
                'VISIBLE_STROKE_OUTLINE_ON_FLAT_BACKGROUND'}:
            raise
    source=mark['reference']
    data=Path(source['path']).read_bytes()
    if sha256(data).hexdigest()!=source['source']:
        raise ValueError('STYLE_REFERENCE_CHANGED')
    l,t,r,b=_box(mark,rgb.shape[1],rgb.shape[0])
    bg,delta,_,ink=_reference_stamp(data,tuple(source['bbox']),r-l,b-t)
    transmission=delta/np.maximum(255.-bg,1.)
    alpha=np.median(transmission,axis=2)
    core=ink&(alpha>.12)
    if core.sum()<20 or not .15<np.percentile(alpha[core],94)<.85:
        raise ValueError(reason)
    if np.median(np.ptp(transmission[core],axis=1))>.20 or np.percentile(alpha[ink],20)<-.04:
        raise ValueError(reason)
    from .neutral_stencil_repair import restore
    try:
        return restore(rgb,(l,t,r,b),np.clip(alpha,0,.85).astype(np.float32))
    except ValueError as exc:
        raise ValueError(f'{reason}; registered_light_ink={exc}') from exc


def _reference_strokes(rgb,mark):
    """Invert pixel compositing when a flat approved sample identifies the ink geometry."""
    source=mark.get('reference') or {}
    if not source.get('path') or not source.get('source') or source.get('manual_strokes'):
        raise ValueError('REFERENCE_STENCIL_UNAVAILABLE')
    data=Path(source['path']).read_bytes()
    if sha256(data).hexdigest()!=source['source']:
        raise ValueError('STYLE_REFERENCE_CHANGED')
    height,width=rgb.shape[:2]
    l,t,r,b=_box(mark,width,height);w,h=r-l,b-t
    if min(w,h)<5 or max(w,h)>1600 or w*h>240000:
        raise ValueError('REFERENCE_GEOMETRY_UNSUPPORTED')
    bg,delta,density,ink=_reference_stamp(data,tuple(source['bbox']),w,h)
    # Extend around the crop so stroke interpolation sees the actual image borders.
    pad=12
    x0,y0,x1,y1=max(0,l-pad),max(0,t-pad),min(width,r+pad),min(height,b+pad)
    cut=rgb[y0:y1,x0:x1]
    region=np.s_[t-y0:b-y0,l-x0:r-x0]
    binary=np.zeros(cut.shape[:2],np.uint8)
    binary[region]=ink.astype(np.uint8)*255
    telea=cv2.inpaint(cut,binary,2,cv2.INPAINT_TELEA).astype(np.float32)[region]
    ns=cv2.inpaint(cut,binary,2,cv2.INPAINT_NS).astype(np.float32)[region]
    estimate=.35*telea+.65*ns
    local,continuous=_directional_fill(cut,binary>0,cut.astype(np.float32))
    local,continuous=local[region],continuous[region]
    estimate[continuous]=.88*local[continuous]+.12*estimate[continuous]
    target=rgb[t:b,l:r].astype(np.float32)
    # I = (1-a*k)B + (R-Rbg) + a*k*Rbg. Fit one opacity to the interior
    # independently of the original background of the marked image.
    predictor=(bg-estimate)*density[:,:,None]
    observed=target-estimate-delta
    den=np.sum(predictor**2,axis=2)
    usable=ink&(den>185)&(density>.28)
    opacity_spread=1.0
    if usable.sum()>=12:
        coeff=np.sum(observed*predictor,axis=2)/np.maximum(den,1)
        weights=np.minimum(den,12000)/(1+np.max(np.abs(telea-ns),axis=2))
        which=np.argsort(coeff[usable]);ordered=coeff[usable][which];weight=weights[usable][which]
        cum=np.cumsum(weight)/weight.sum()
        opacity=float(np.clip(ordered[np.searchsorted(cum,.5)],.04,1))
        opacity_spread=float(ordered[np.searchsorted(cum,.8)]-ordered[np.searchsorted(cum,.2)])
    else:
        opacity=1.0
    a=opacity*density
    mode=estimate*(1-a[:,:,None])+delta+a[:,:,None]*bg
    error=np.max(np.abs(mode-target),axis=2)
    # An approved source crop may include ordinary product print. Interpolation
    # is evidence for the stamp only when its prediction fits the observed pixels.
    core=ink&(density>.5)
    if core.sum()<8 or np.median(error[core])>24 or np.mean(error[core]<38)<.63:
        raise ValueError('REFERENCE_STROKES_NOT_PRESENT')
    # Texture running through lettering makes an opaque interpolated stamp
    # especially prone to leaving an inverted, still readable word. A fitted
    # translucent composite with a consistent opacity has a physical inverse;
    # otherwise require the foreground field to be smooth across the strokes.
    if mark.get('content_type')=='TEXT':
        neighbourhood=np.ones((7,7),np.uint8)
        surface=cv2.dilate(estimate,neighbourhood)-cv2.erode(estimate,neighbourhood)
        spans=np.max(surface,axis=2)[core]
        contrast=np.percentile(estimate[core],90,axis=0)-np.percentile(estimate[core],10,axis=0)
        textured=(np.mean(spans>38)>.16 or np.max(contrast)>75)
        credible_inverse=usable.sum()>=20 and opacity<.82 and opacity_spread<.12
        if textured and not credible_inverse:
            raise ValueError('OPAQUE_TEXT_ON_COMPLEX_SURFACE_UNPROVEN')
    inverse=(target-delta-a[:,:,None]*bg)/np.maximum(1-a[:,:,None],.055)
    # At opaque pixels no inverse exists, so use bounded interpolation.
    inverse_weight=np.clip((.93-a)/.24,0,1)
    # Near clipped black/white the compositing equation is poorly conditioned.
    proposal=np.clip(inverse,0,255)*inverse_weight[:,:,None]+estimate*(1-inverse_weight[:,:,None])
    apply=ink&(error<np.maximum(38,2*np.max(np.abs(telea-ns),axis=2)+18))
    # When opaque pigment hides the original, avoid extending a steep product
    # edge through a wide gap without matching colours on opposing sides.
    uncertain=(a>.82)&~continuous&(np.max(np.abs(telea-ns),axis=2)>18)
    apply &= ~uncertain
    result=rgb.copy()
    result[t:b,l:r][apply]=np.rint(proposal[apply]).astype(np.uint8)
    mask=np.zeros((height,width),np.uint8);mask[t:b,l:r]=apply.astype(np.uint8)*255
    if not mask.any() or (apply&core).sum()<.80*core.sum():
        raise ValueError('REFERENCE_STROKES_ONLY_PARTIALLY_CLEARED')
    review=_residual_read(tile=target.astype(np.uint8),candidate=result[t:b,l:r],
                          stencil=density,estimate=estimate)
    return mask,result,dict(method='APPROVED_STENCIL_INTERPOLATION',opacity=round(opacity,4),**review)



def framed_logo(rgb,mark):
    """Restore a near-corner graphic on a flat image with a verified two-sided frame."""
    if mark.get('content_type') not in ('GRAPHIC','LOGO','TEXT_AND_GRAPHIC'):
        raise ValueError('FRAMED_GRAPHIC_REQUIRED')
    H,W=rgb.shape[:2]
    l,t,r,b=_box(mark,W,H)
    flipx=l<W-r;flipy=t<H-b
    image=rgb[::-1 if flipy else 1, ::-1 if flipx else 1]
    if flipx:l,r=W-r,W-l
    if flipy:t,b=H-b,H-t
    w,h=r-l,b-t
    if min(w,h)<10 or W-r>.32*w or H-b>.35*h or max(w/W,h/H)>.40:
        raise ValueError('FRAME_NOT_ADJACENT')
    # Produce one canonical corner through reflection. Independent samples
    # offset along each of the two adjoining frame runs bind their colours.
    r=min(W,r+max(3,round(.12*w)));b=min(H,b+max(3,round(.19*h)))
    l=max(0,l-max(2,round(.04*w)));t=max(0,t-max(2,round(.04*h)))
    hx=max(8,min(35,w//4));vy=max(8,min(24,h//4))
    if l<3*hx or t<3*vy:
        raise ValueError('FRAME_SUPPORT_UNAVAILABLE')
    def agree(samples,axis):
        left,right=samples
        a,bg=np.median(left,axis=axis),np.median(right,axis=axis)
        if (np.percentile(np.abs(a-bg),98)>10 or np.percentile(np.abs(left-np.expand_dims(a,axis)),98)>12
                or np.percentile(np.abs(right-np.expand_dims(bg,axis)),98)>12):
            raise ValueError('FRAME_COLOUR_NOT_CONTINUOUS')
        return np.rint((a+bg)/2)
    vertical=agree((image[t-3*vy:t-2*vy,l:W],image[t-vy:t,l:W]),0)
    horizontal=agree((image[t:H,l-3*hx:l-2*hx],image[t:H,l-hx:l]),1)
    field=np.median(horizontal[:max(5,h//2)],axis=0)
    dx=np.max(np.abs(vertical-field),axis=1)
    dy=np.max(np.abs(horizontal-field),axis=1)
    if (dx[-min(4,len(dx)):].mean()<25 or dy[-min(4,len(dy)):].mean()<25 or
            (dx<9).mean()<.66 or (dy<9).mean()<.62):
        raise ValueError('FRAME_COLOUR_NOT_PROVEN')
    area=image[t:b,l:r].astype(np.int16)
    rows=horizontal[:b-t,None,:]
    cols=vertical[None,:r-l,:]
    expected=np.where((dx[None,:r-l]>dy[:b-t,None])[:,:,None],cols,rows)
    diff=np.abs(area-expected).max(2)
    seed=(diff>24)
    # The corner intersection may differ from either one-dimensional frame
    # estimate. Keep all vertical border pixels. The logo must be separate.
    seed[:,dx[:r-l]>13]=False
    core=(area.max(2)-area.min(2)>40)&seed
    if core.sum()<max(16,.012*seed.size) or not .02<seed.mean()<.68:
        raise ValueError('FRAME_INK_UNPROVEN')
    n,lab,stats,_=cv2.connectedComponentsWithStats(seed.astype(np.uint8))
    kept=stats[:,cv2.CC_STAT_AREA]>=max(3,.0002*seed.size);kept[0]=False
    shapes=kept[lab]
    if shapes[:,0].mean()>.04 or shapes[0].mean()>.04:
        raise ValueError('FRAME_INK_NOT_ISOLATED')
    nearby=cv2.dilate(shapes.astype(np.uint8),cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(7,7)))>0
    chosen=nearby&(diff>2)&(dx[None,:r-l]<13)
    output=image.copy();mask=np.zeros(image.shape[:2],np.uint8)
    mask[t:b,l:r]=chosen.astype(np.uint8)*255
    output[t:b,l:r][chosen]=expected[chosen].astype(np.uint8)
    return mask[::-1 if flipy else 1,::-1 if flipx else 1].copy(),output[::-1 if flipy else 1,::-1 if flipx else 1].copy()


def approved_diagonal(rgb,mark,*,requested_method=None):
    """Recover only tinted strokes supported by the two hash-bound diagonal locators."""
    from .global_styles import stroke_mask,_GCC_STROKES
    from .shop_lettering import DIAGONAL,diagonal_stencil
    name=mark.get('watermark_id','')
    cyan=name.startswith('LIBRARY_GS_222-diagonal_') and (mark.get('reference') or {}).get('locator')==DIAGONAL
    gcc=name.startswith('LIBRARY_GS_gcc-diagonal_')
    if not (cyan or gcc):
        raise ValueError('VERSIONED_DIAGONAL_LOCATOR_REQUIRED')
    height,width=rgb.shape[:2]
    l,t,r,b=_box(mark,width,height)
    if min(r-l,b-t)<12:
        raise ValueError('DIAGONAL_GEOMETRY_UNSUPPORTED')
    if requested_method not in (None,'APPROVED_DIAGONAL_STROKES','CALIBRATED_CYAN_OVERPRINT'):
        raise ValueError('UNKNOWN_DIAGONAL_METHOD')
    if cyan and requested_method != 'APPROVED_DIAGONAL_STROKES':
        from .diagonal_colour import invert_cyan
        recovered = invert_cyan(rgb,(l,t,r,b),diagonal_stencil())
        if recovered is not None:
            return recovered
    if requested_method == 'CALIBRATED_CYAN_OVERPRINT':
        raise ValueError('CALIBRATED_CYAN_OVERPRINT_UNAVAILABLE')
    # The existing locator validates its packaged stencil hash and the projected geometry.
    local=stroke_mask(rgb,mark)[t:b,l:r]>0
    if cyan:
        template=diagonal_stencil()
    else:
        with Image.open(_GCC_STROKES) as im:
            template=np.asarray(im.convert('L'))
    glyph=cv2.resize(template,(r-l,b-t),interpolation=cv2.INTER_NEAREST)>0
    src=rgb[t:b,l:r]
    delta=src.astype(np.int16)
    if cyan:
        tint=np.minimum(delta[:,:,1]-delta[:,:,0],delta[:,:,2]-delta[:,:,0])
        evidence=(src.min(2)>211)&(tint>5)
        if np.count_nonzero(evidence&glyph)<.38*glyph.sum():
            raise ValueError('DIAGONAL_TINT_UNPROVEN')
    else:
        tint=delta[:,:,0]-(delta[:,:,1]+delta[:,:,2])/2
        evidence=tint>6
        if np.count_nonzero(evidence&glyph)<.35*glyph.sum():
            raise ValueError('DIAGONAL_TINT_UNPROVEN')
    # A colourful product can have the same hue by coincidence. Require that
    # the exact letter geometry concentrates more ink than offset geometries.
    observed=float(evidence[glyph].mean())
    controls=[float(evidence[np.roll(glyph,n,axis=ax)].mean()) for ax in (0,1) for n in (-5,5)]
    if observed < max(controls)+.16:
        raise ValueError('DIAGONAL_TINT_NOT_ALIGNED')
    x,y,xx,yy=max(0,l-12),max(0,t-12),min(width,r+12),min(height,b+12)
    cut=rgb[y:yy,x:xx]
    part=np.s_[t-y:b-y,l-x:r-x]
    full=np.zeros(cut.shape[:2],bool);full[part]=local
    base,agree=_directional_fill(cut,full,cut.astype(np.float32))
    reference=base[part]; reliable=agree[part]
    # A clean direction alone can traverse a toy boundary. A local clean
    # neighbourhood on at least two thirds of the ring must support the same colour.
    support=(~full).astype(np.float32)
    support_sum=cv2.boxFilter(support,-1,(9,9),normalize=False)
    mean=cv2.boxFilter(cut.astype(np.float32)*support[:,:,None],-1,(9,9),normalize=False)/np.maximum(1,support_sum[:,:,None])
    second=cv2.boxFilter(cut.astype(np.float32)**2*support[:,:,None],-1,(9,9),normalize=False)/np.maximum(1,support_sum[:,:,None])
    spread=np.sqrt(np.maximum(0,second-mean**2)).max(2)[part]
    flat=(spread<13)&(np.max(np.abs(reference-mean[part]),axis=2)<15)
    if cyan:
        recovery=local&reliable&flat&(reference.min(2)>232)&(np.ptp(reference,axis=2)<15)
        recovery &= (src.min(2)>206)&(np.abs(delta-reference).max(2)<55)
    else:
        bg_tint=reference[:,:,0]-(reference[:,:,1]+reference[:,:,2])/2
        recovery=local&reliable&flat&(tint-bg_tint>=2)
        recovery &= np.abs(delta-reference).max(2)<124
        # JPEG halos around an opaque maroon stamp can themselves tint the
        # nearest clean sample. Use the larger field only when all quadrants
        # independently attest to the same uniform backing.
        envelope=cv2.dilate(glyph.astype(np.uint8),np.ones((7,7),np.uint8))>0
        field=~envelope
        if field.any():
            colour=np.median(src[field],axis=0)
            distance=np.abs(delta-colour).max(axis=2)
            quadrants=[(ys,xs) for ys in np.array_split(np.arange(b-t),2)
                                for xs in np.array_split(np.arange(r-l),2)]
            uniform=all((lambda values: len(values)>=12 and np.quantile(values,.97)<9)(
                distance[np.ix_(ys,xs)][field[np.ix_(ys,xs)]]) for ys,xs in quadrants)
            if uniform:
                observed_tint=tint-(colour[0]-(colour[1]+colour[2])/2)
                registered=(observed_tint>2)&glyph
                near_ink=cv2.dilate(registered.astype(np.uint8),np.ones((5,5),np.uint8))>0
                recovery=envelope&near_ink&(distance>0)&(distance<130)&((observed_tint>1)|(distance<7))
                reference=np.broadcast_to(colour,reference.shape)
    if np.count_nonzero(recovery&evidence&glyph)<.70*max(1,np.count_nonzero(evidence&glyph)):
        raise ValueError('DIAGONAL_BACKGROUND_STRUCTURE_UNPROVEN')
    fixed=rgb.copy()
    samples=np.clip(np.rint(reference),0,255).astype(np.uint8)
    fixed[t:b,l:r][recovery]=samples[recovery]
    mask=np.zeros((height,width),np.uint8)
    mask[t:b,l:r]=(recovery&np.any(src!=samples,axis=2)).astype(np.uint8)*255
    if np.count_nonzero(mask)<18:
        raise ValueError('DIAGONAL_STROKES_UNPROVEN')
    return mask,fixed,dict(method='APPROVED_DIAGONAL_STROKES',locator_support=round(observed,4),
                           residual_tinted_fraction=round(1-np.count_nonzero(recovery&evidence&glyph)/
                                                                        max(1,np.count_nonzero(evidence&glyph)),4))
