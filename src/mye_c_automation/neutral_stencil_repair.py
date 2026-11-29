"""Restore narrow translucent letters from a registered, approved light-ink sample."""

import cv2
import numpy as np


def _register(tile, alpha):
    def highpass(field):
        return field-cv2.GaussianBlur(field,(0,0),1.5)

    image=highpass(tile.min(2).astype(np.float32))
    best_score=-1
    for sx in (.94,.97,1.,1.03,1.06):
        for sy in (.88,.94,1.,1.06,1.12):
            sample=cv2.resize(alpha,None,fx=sx,fy=sy)
            if any(a>b for a,b in zip(sample.shape,image.shape)):
                continue
            template=highpass(sample)
            scores=cv2.matchTemplate(image,template,cv2.TM_CCORR_NORMED)
            _,score,_,point=cv2.minMaxLoc(scores)
            if score>best_score:
                best_score=score
                fit=sample
                x,y=point
    if best_score<.71:
        raise ValueError('LIGHT_STENCIL_ALIGNMENT_UNPROVEN')
    observed=image[y:y+fit.shape[0],x:x+fit.shape[1]]
    tx=highpass(fit)
    # Test separate sections so two matching letters cannot authorize a different word.
    for indexes in np.array_split(np.arange(tx.shape[1]),4):
        a=tx[:,indexes].flatten();b=observed[:,indexes].flatten()
        if np.linalg.norm(a)<.08*np.linalg.norm(tx):
            continue
        if a@b < .52*np.linalg.norm(a)*np.linalg.norm(b):
            raise ValueError('LIGHT_STENCIL_PARTIAL_WORD')
    aligned=np.zeros(tile.shape[:2],np.float32)
    aligned[y:y+fit.shape[0],x:x+fit.shape[1]]=fit
    return aligned,best_score


def _supported_background(tile, alpha, footprint):
    # Select actual clean neighbours by their underlying colour. Matching on
    # raw brightness here would pick the light side of a dark product edge.
    ycc=cv2.cvtColor(tile,cv2.COLOR_RGB2YCrCb).astype(np.float32)
    chroma=ycc[:,:,1:]-128
    blurred=cv2.GaussianBlur(alpha,(0,0),1.)
    expected_chroma=chroma/np.maximum(.60,1-.95*blurred[:,:,None])
    expected_luma=(ycc[:,:,0]-alpha*255)/np.maximum(.15,1-alpha)
    yp,xp=np.where(footprint)
    oy,ox=np.mgrid[-9:10,-10:11]
    oy,ox=oy.ravel(),ox.ravel()
    output=tile.copy()
    ambiguous=0
    height,width=footprint.shape
    for start in range(0,len(xp),96):
        x,y=xp[start:start+96],yp[start:start+96]
        sx,sy=x[:,None]+ox,y[:,None]+oy
        valid=(sx>=0)&(sx<width)&(sy>=0)&(sy<height)
        sx,sy=sx.clip(0,width-1),sy.clip(0,height-1)
        valid &= ~footprint[sy,sx]
        dc=((chroma[sy,sx]-expected_chroma[y,x,None])**2).sum(2)
        dl=np.minimum(38,np.abs(ycc[sy,sx,0]-expected_luma[y,x,None]))
        weight=np.exp(-(ox**2+oy**2)/44-dc/(2*7.5**2)-dl**2/(2*23**2))*valid
        peak=weight.max(axis=1)
        weight*=weight>peak[:,None]*.07
        if np.any(peak<.0001) or np.any(np.sum(weight>0,axis=1)<3):
            raise ValueError('LIGHT_STENCIL_NO_CLEAN_COLOUR_NEIGHBOURS')
        colours=tile[sy,sx].astype(float)
        design=np.column_stack((np.ones_like(ox),ox,oy))
        trans=weight[:,None,:]*design.T
        gram=trans@design+np.diag([.00001,1.5,1.5])
        background=np.linalg.solve(gram,trans@colours)[:,0,:]
        low=np.where(weight[:,:,None]>0,colours,256).min(1)-2
        high=np.where(weight[:,:,None]>0,colours,-1).max(1)+2
        background=np.clip(background,low,high)
        variation=(weight*np.abs(background[:,None]-colours).mean(2)).sum(1)/weight.sum(1)
        ambiguous+=int(np.sum((variation>15)|(peak<.002)))
        output[y,x]=np.rint(background.clip(0,255)).astype(np.uint8)
    fraction=ambiguous/len(xp)
    if fraction>.085:
        raise ValueError('LIGHT_STENCIL_BACKGROUND_AMBIGUOUS')
    return output,fraction


def restore(rgb,box,alpha):
    from .local_stroke_repair import _residual_read

    l,t,r,b=box
    h,w=alpha.shape
    if not (8<=h<=48 and w>=2.6*h and w<=320 and w==r-l and h==b-t):
        raise ValueError('LIGHT_STENCIL_GEOMETRY_UNSUPPORTED')
    pad=4
    left,top=max(0,l-pad),max(0,t-pad)
    tile=rgb[top:min(rgb.shape[0],b+pad),left:min(rgb.shape[1],r+pad)]
    registered,score=_register(tile,alpha)
    footprint=cv2.dilate((registered>.028).astype(np.uint8),
                          cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(5,5)))>0
    authorized=np.zeros_like(footprint)
    authorized[t-top:b-top,l-left:r-left]=True
    if np.any((registered>.09)&~authorized):
        raise ValueError('LIGHT_STENCIL_EXTENDS_BEYOND_MATCH')
    footprint &= authorized
    if footprint.sum()<30:
        raise ValueError('LIGHT_STENCIL_EMPTY')
    clean,uncertainty=_supported_background(tile,registered,footprint)
    normalized=registered/max(.10,float(registered.max()))
    read=_residual_read(tile,clean,normalized,clean)
    output=rgb.copy()
    mask=np.zeros(rgb.shape[:2],np.uint8)
    output[top:top+tile.shape[0],left:left+tile.shape[1]]=clean
    mask[top:top+tile.shape[0],left:left+tile.shape[1]]=footprint.astype(np.uint8)*255
    return mask,output,dict(method='APPROVED_STENCIL_INTERPOLATION',
                            variant='REGISTERED_LIGHT_INK',registration_score=round(score,4),
                            ambiguous_background_fraction=round(uncertainty,4),**read)

