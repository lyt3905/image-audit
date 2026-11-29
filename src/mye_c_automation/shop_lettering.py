"""Locate complete, approved seller names independently of the image behind the letters."""
from collections import OrderedDict
from functools import lru_cache
import html
import re
import hashlib
from pathlib import Path
from threading import Lock

import cv2
import numpy as np


LOCATOR = 'shop-lettering/v1'
DIAGONAL = '222-diagonal-stencil/v1'
CT_RED_FOOTER = 'ct-red-footer/v1'


def isolated_color_overlay(rgb, mark):
    """Repair a proven red outline or saturated badge on a flat light panel."""
    if not (mark.get('reference') or {}).get('path'):
        return None
    height,width=rgb.shape[:2]
    left,top,right,bottom=[round(v*n) for v,n in zip(mark['bbox'],(width,height,width,height))]
    tile=rgb[top:bottom,left:right]
    if min(tile.shape[:2])<8:
        return None
    red,green,blue=tile.astype(np.int16).transpose(2,0,1)
    mask=np.zeros((height,width),np.uint8)
    if mark.get('content_type')=='TEXT':
        if tile.shape[1] < 4*tile.shape[0]:
            return None
        ink=(red>145)&(red-green>65)&(red-blue>55)
        if not .04<ink.mean()<.65 or any(part.mean()<.01 for part in np.array_split(ink,5,axis=1)):
            return None
        # A confirmed box can end through the letters. Do not publish a patch
        # that leaves a connected colored strip outside the reviewed boundary.
        for inside,outside in ((ink[0],rgb[max(0,top-4):top,left:right]),
                               (ink[-1],rgb[bottom:bottom+4,left:right])):
            if outside.size:
                rr,gg,bb=outside.astype(np.int16).transpose(2,0,1)
                flowing=(rr>145)&(rr-gg>65)&(rr-bb>55)
                adjacent=cv2.dilate(inside.astype(np.uint8)[None,:],np.ones((1,5),np.uint8))[0]>0
                if np.count_nonzero(adjacent & flowing.any(axis=0))>=max(5,.045*tile.shape[1]):
                    return None
        radius=max(2,round(tile.shape[0]*.14))
        halo=cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*radius+1,2*radius+1))
        nearby=cv2.dilate(ink.astype(np.uint8),halo)>0
        neutral=np.ptp(tile,axis=2)<45
        clean=(neutral & (tile.max(axis=2)<221) & ~nearby).astype(np.float32)
        density=cv2.GaussianBlur(clean,(0,0),radius*4.)
        if np.any(ink & (density<.04)):
            return None
        selected=nearby & (density>=.04)
        values=cv2.GaussianBlur(tile.astype(np.float32)*clean[:,:,None],(0,0),radius*4.)
        result=rgb.copy()
        result[top:bottom,left:right][selected]=np.rint(values[selected]/density[selected,None]).astype(np.uint8)
        mask[top:bottom,left:right]=selected.astype(np.uint8)*255
        return mask,result
    if mark.get('content_type') not in ('TEXT_AND_GRAPHIC','GRAPHIC','LOGO'):
        return None
    orange=((red>205)&(red-green>32)&(green-blue>28)&(green>65)).astype(np.uint8)
    count,labels,stats,_=cv2.connectedComponentsWithStats(orange)
    if count<2:
        return None
    which=1+np.argmax(stats[1:,cv2.CC_STAT_AREA])
    x,y,w,h,n=stats[which]
    if not (.20< n/orange.size < .72 and .77<w/h<1.30 and min(w,h)>=20):
        return None
    component=(labels==which).astype(np.uint8)
    contours,_=cv2.findContours(component,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    hull=cv2.convexHull(max(contours,key=cv2.contourArea))
    fill=cv2.drawContours(np.zeros_like(component),[hull],0,1,cv2.FILLED)>0
    halo=max(2,round(min(w,h)*.09))
    kernel=cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*halo+1,2*halo+1))
    nearby=cv2.dilate(fill.astype(np.uint8),kernel)>0
    outer=cv2.dilate(nearby.astype(np.uint8),kernel)>0
    ground=tile[outer & ~nearby]
    white=ground[(ground.min(axis=1)>225)&(np.ptp(ground,axis=1)<14)]
    if len(white)<40 or len(white)<.72*len(ground):
        return None
    # Include pale yellow sticker edging. Leave any darker adjacent product pixels intact.
    rim=(red>225)&(green>200)&(red-blue>14)&(green-blue>8)
    selected=fill | (nearby & rim)
    mask[top:bottom,left:right]=selected.astype(np.uint8)*255
    proposal=rgb.copy()
    proposal[top:bottom,left:right][selected]=np.median(white,axis=0).round().astype(np.uint8)
    return mask,proposal
DIAGONAL_SHA = '42a70321c8bd8fd5bc1b133f45733bf36e9eb3ca64ff99b047f3ad488a317074'
OWNERS = {'mr-pink': "mr. li's studio store", 'mr-tan': "mr. li's studio store",
          'dp-white': 'aliexpress dp robot store', 'dp-red': 'aliexpress dp robot store',
          'dp-red-outline': 'aliexpress dp robot store',
          '222-purple': '222toy', 'tomeka-store': 'tomeka tide office mall store'}
_lock = Lock()
_readings = OrderedDict()


@lru_cache(maxsize=1)
def _reader():
    from .ocr_runtime import create_ocr
    return create_ocr(intra_op_num_threads=2, inter_op_num_threads=1)


def _red_letters(rgb, height):
    r,g,b=rgb.astype(np.int16).transpose(2,0,1)
    ink=((r-g>63)&(r-b>75)&(r>145)).astype(np.uint8)
    _,labels,stats,_=cv2.connectedComponentsWithStats(ink)
    valid=(stats[:,4]>=2)&(stats[:,2]<rgb.shape[1]*.12)&(stats[:,3]<height*.05)
    valid[0]=False
    return valid[labels].astype(np.uint8)*255


def _band(rgb, digest, top, red_only=False, *, magenta=False):
    key = (digest, top, red_only, magenta)
    with _lock:
        if key in _readings:
            _readings.move_to_end(key)
            return _readings[key]
        height, width = rgb.shape[:2]
        extent = min(height, max(80, round(height*.16)))
        start = 0 if top else height-extent
        strip = rgb[start:start+extent]
        if red_only:
            strip=cv2.cvtColor(255-_red_letters(strip,height),cv2.COLOR_GRAY2RGB)
        if magenta:
            red,green,blue=strip.astype(np.int16).transpose(2,0,1)
            ink=(red-green>5)&(blue-green>85)&(blue-red>32)
            strip=cv2.cvtColor(np.where(ink,0,255).astype(np.uint8),cv2.COLOR_GRAY2RGB)
        scale = min(1., 1600/width)
        strip = cv2.resize(strip, (max(1, round(width*scale)), max(1, round(extent*scale))))
        # Real footers can touch the last pixel. Give the detector a border.
        strip = cv2.copyMakeBorder(strip, 8, 8, 8, 8, cv2.BORDER_REPLICATE)
        rows, _ = _reader()(cv2.cvtColor(strip, cv2.COLOR_RGB2BGR), use_cls=False)
        result = []
        for points, name, score in rows or []:
            points = (np.asarray(points)-8)/scale
            x, y = points.min(axis=0)
            right, bottom = points.max(axis=0)
            box = [max(0.,x/width), max(0.,(start+y)/height),
                   min(1.,right/width), min(1.,(start+bottom)/height)]
            if box[0]<box[2] and box[1]<box[3]:
                result.append((name, float(score), [float(value) for value in box]))
        _readings[key] = result
        if len(_readings)>256:
            _readings.popitem(last=False)
        return result


def classify(rgb, text, score, box):
    text = re.sub('[^a-z0-9]', '', html.unescape(text).casefold())
    if score<.78 or not text:
        return None
    l,t,r,b = box
    if not .012<=b-t<=.13 or not .12<=r-l<=.91:
        return None
    h,w = rgb.shape[:2]
    crop = rgb[round(t*h):round(b*h),round(l*w):round(r*w)].astype(np.int16)
    if not crop.size:
        return None
    red,green,blue = crop.transpose(2,0,1)
    red_ink = (red-green>37)&(red-blue>22)
    if b<=.145 and text=='mrlisstudiostore' and .12<l and r<.91:
        ground=np.median(crop,axis=(0,1))
        return 'mr-pink' if ground[2]-ground[1]>35 and red_ink.mean()>.045 else 'mr-tan'
    if t<.84:
        return None
    if text=='aliexpressdprobotstore' and .04<l and r<.96:
        white=(crop.min(axis=2)>227)&(np.ptp(crop,axis=2)<32)
        if red_ink.mean()>.53 and white.mean()>.012:
            return 'dp-red-outline'
        return 'dp-red' if red_ink.mean()>.035 else 'dp-white'
    if text=='tomekatideofficemallstore' and r>.75:
        return 'tomeka-store'
    purple=(blue-red>65)&(blue-green>65)
    if text in ('222toy','222t0y') and l>.45 and purple.mean()>.18:
        return '222-purple'
    return None


def _line_candidates(rows):
    """A detector can split one name at spaces or produce overlapping word boxes."""
    import itertools
    for name,score,first in rows:
        prefix = re.sub('[^a-z0-9]','',name.casefold())
        if not prefix.startswith(('tomeka','aliexpress','222','mrli')):
            continue
        l,t,r,b=first
        rest=sorted((v for v in rows if v[2][0]>l and abs((v[2][1]+v[2][3]-t-b)/2)<.40*(b-t)),
                    key=lambda v:v[2][0])
        for next_name,next_score,box in itertools.islice(rest,4):
            if box[0]-r>1.1*(b-t) or box[0]<r-.32*(box[2]-box[0]):
                break
            r=max(r,box[2]);t=min(t,box[1]);b=max(b,box[3])
            name+=' '+next_name
            score=min(score,next_score)
            yield name,score,[l,t,r,b]


def _read_line(rgb,box):
    h,w=rgb.shape[:2]
    l,t,r,b=[round(v*n) for v,n in zip(box,(w,h,w,h))]
    crop=rgb[t:b,l:r]
    if min(crop.shape[:2])<5:
        return []
    results=[]
    with _lock:
        rows,_=_reader()(cv2.cvtColor(crop,cv2.COLOR_RGB2BGR),use_det=False,use_cls=False)
        results.extend(rows or [])
    return results


def locate(rgb, digest, styles):
    results=[]
    def extract(rows):
        for name, score, box in rows:
            style = classify(rgb, name, score, box)
            if style in styles:
                results.append((style, box))
        for joined,confidence,box in _line_candidates(rows):
            if any(max(abs(a-b) for a,b in zip(found,box))<.04 for _,found in results):
                continue
            style=classify(rgb,joined,confidence,box)
            if style in styles:
                results.append((style,box))
                continue
            for name,score in _read_line(rgb,box):
                style=classify(rgb,name,score,box)
                if style in styles:
                    results.append((style,box))
    if styles & {'mr-pink','mr-tan'}:
        rows=_band(rgb,digest,True)
        extract(rows)
        if not any(style.startswith('mr-') for style,_ in results) and any(
                'studio' in name.casefold().replace(' ','') for name,_,_ in rows):
            extract(_band(rgb,digest,True,magenta=True))
    if styles - {'mr-pink','mr-tan'}:
        rows=_band(rgb,digest,False)
        extract(rows)
        if (styles & {'dp-red','dp-red-outline'} and not any(s.startswith('dp-') for s,_ in results)
                and any('aliexpress' in text.casefold().replace(' ','') for text,_,_ in rows)):
            extract(_band(rgb,digest,False,red_only=True))
    return results


def dp_outline_box(rgb, box):
    """Expand an OCR-bound DP outline to its adjacent red stroke envelope."""
    h,w=rgb.shape[:2]
    l,t,r,b=[round(v*n) for v,n in zip(box,(w,h,w,h))]
    pad=max(3,round((b-t)*.34))
    l,t,r,b=max(0,l-pad),max(0,t-pad),min(w,r+pad),min(h,b+pad)
    tile=rgb[t:b,l:r].astype(np.int16)
    red,green,blue=tile.transpose(2,0,1)
    rows,cols=np.where((red>145)&(red-green>65)&(red-blue>55))
    if not len(cols) or np.ptp(cols)<.75*(r-l):
        return None
    rim=max(2,round((b-t)*.09))
    return [max(0,l+int(cols.min())-rim)/w,max(0,t+int(rows.min())-rim)/h,
            min(w,l+int(cols.max())+rim+1)/w,min(h,t+int(rows.max())+rim+1)/h]


def dp_outline_on_texture(rgb,mark):
    """Use the white letter cores to separate the red outline from red artwork."""
    if not mark.get('watermark_id','').startswith('LIBRARY_GS_dp-red-outline_'):
        return None
    h,w=rgb.shape[:2]
    l,t,r,b=[round(v*n) for v,n in zip(mark['bbox'],(w,h,w,h))]
    tile=rgb[t:b,l:r]
    if min(tile.shape[:2])<8 or r-l<4*(b-t):
        return None
    red,green,blue=tile.astype(np.int16).transpose(2,0,1)
    border=(red>145)&(red-green>65)&(red-blue>55)
    cores=(tile.min(axis=2)>209)&(np.ptp(tile,axis=2)<49)
    if not .18<border.mean()<.8 or any(part.mean()<.012 for part in np.array_split(cores,5,axis=1)):
        return None
    radius=max(2,round(tile.shape[0]*.26))
    halo=cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*radius+1,2*radius+1))
    nearby=cv2.dilate(cores.astype(np.uint8),halo)>0
    outlined=border & nearby
    if outlined.sum()<.85*border.sum():
        return None
    selected=nearby & ((cv2.dilate(outlined.astype(np.uint8),np.ones((3,3),np.uint8))>0) | cores)
    ground=((np.ptp(tile,axis=2)<45)&(tile.max(axis=2)<221)&~(nearby|border)).astype(np.float32)
    density=cv2.GaussianBlur(ground,(0,0),radius*4.)
    if np.any(selected & (density<.035)):
        return None
    values=cv2.GaussianBlur(tile.astype(np.float32)*ground[:,:,None],(0,0),radius*4.)
    output=rgb.copy()
    output[t:b,l:r][selected]=np.rint(values[selected]/density[selected,None]).astype(np.uint8)
    mask=np.zeros((h,w),np.uint8)
    mask[t:b,l:r]=selected.astype(np.uint8)*255
    return mask,output


def dp_white_letters(rgb, mark):
    if not mark.get('watermark_id','').startswith('LIBRARY_GS_dp-white_'):
        return None
    h,w=rgb.shape[:2]
    l,t,r,b=[round(v*n) for v,n in zip(mark['bbox'],(w,h,w,h))]
    tile=rgb[t:b,l:r]
    if min(tile.shape[:2])<8 or r-l<4*(b-t):
        return None
    bright=(tile.min(axis=2)>231)&(np.ptp(tile,axis=2)<25)
    count,labels,stats,_=cv2.connectedComponentsWithStats(bright.astype(np.uint8))
    height=tile.shape[0]
    valid=(stats[:,cv2.CC_STAT_HEIGHT]>=max(2,.11*height)) & (stats[:,cv2.CC_STAT_WIDTH]<1.7*height)
    valid &= (stats[:,cv2.CC_STAT_AREA]>=max(3,.006*height*height))
    valid[0]=False
    ink=valid[labels]
    if valid.sum()<7 or not .04<ink.mean()<.42 or any(part.mean()<.015 for part in np.array_split(ink,5,axis=1)):
        return None
    dot_distance=max(2,round(height*.18))
    near_letters=cv2.dilate(ink.astype(np.uint8),np.ones((2*dot_distance+1,2*dot_distance+1),np.uint8))>0
    dots=(stats[:,cv2.CC_STAT_AREA]>=max(3,.0015*height*height)) & (stats[:,cv2.CC_STAT_AREA]<.006*height*height)
    dots[0]=False
    ink|=dots[labels] & near_letters
    radius=max(1,min(6,round(height*.045)))
    halo=cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*radius+1,2*radius+1))
    mask=np.zeros((h,w),np.uint8)
    mask[t:b,l:r]=cv2.dilate(ink.astype(np.uint8)*255,halo)
    return mask,cv2.inpaint(rgb,mask,max(3,radius+1),cv2.INPAINT_TELEA)


def soda_badge(rgb,mark):
    if not mark.get('watermark_id','').startswith('LIBRARY_GS_soda-small-badge_'):
        return None
    h,w=rgb.shape[:2]
    l,t,r,b=[round(v*n) for v,n in zip(mark['bbox'],(w,h,w,h))]
    if l<.60*w or t<.65*h:
        return None
    tile=rgb[t:b,l:r]
    if min(tile.shape[:2])<18:
        return None
    red,green,blue=tile.astype(np.int16).transpose(2,0,1)
    cyan=(red<100)&(green>165)&(blue>155)
    pink=(red>155)&(green<105)&(blue>145)
    yellow=(red>175)&(green>125)&(blue<120)
    if min(cyan.mean(),pink.mean(),yellow.mean())<.006:
        return None
    purple_frame=(blue>175)&(blue-red>35)&(blue-green>65)&(red<155)
    if purple_frame.mean()>.025:
        return None
    white=(tile.min(axis=2)>241)&(np.ptp(tile,axis=2)<12)
    if white.mean()<.16:
        return None
    contours,_=cv2.findContours((~white).astype(np.uint8),cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    ink=np.zeros(tile.shape[:2],np.uint8)
    for contour in contours:
        if cv2.contourArea(contour)>=max(4,.002*ink.size):
            cv2.drawContours(ink,[contour],0,1,cv2.FILLED)
    if not .17<ink.mean()<.81 or np.any(ink.astype(bool)&purple_frame):
        return None
    rim=cv2.dilate(ink,np.ones((5,5),np.uint8)).astype(bool)
    ink=(ink.astype(bool) | (rim & ~white)) & ~purple_frame
    mask=np.zeros((h,w),np.uint8)
    mask[t:b,l:r]=ink*255
    output=rgb.copy()
    output[t:b,l:r][ink>0]=np.median(tile[white],axis=0).round().astype(np.uint8)
    return mask,output


def mr_blue_header(rgb,mark):
    """Separate the magenta lettering from the blue printed seller banner."""
    from .ai_judge.image_action_decision import region
    if not mark['watermark_id'].startswith('LIBRARY_GS_mr-tan_'):
        return None
    h,w=rgb.shape[:2]
    points=np.array(region(mark))*[w,h]
    left,top=np.floor(points.min(axis=0)).astype(int)
    right,bottom=np.ceil(points.max(axis=0)).astype(int)
    if top<0 or bottom>.15*h or right-left<.12*w:
        return None
    left,top=max(0,left-2),max(0,top-2)
    right,bottom=min(w,right+2),min(h,bottom+2)
    tile=rgb[top:bottom,left:right]
    red,green,blue=tile.astype(np.int16).transpose(2,0,1)
    ground=(blue-red>120)&(blue-green>65)&(green-red>38)
    core=(red-green>32)&(blue-green>85)&(blue-red>32)
    if ground.mean()<.20 or not .025<core.mean()<.50:
        return None
    # Require ink along the full OCR-confirmed name and blue background around it.
    if any(v.mean()<.008 for v in np.array_split(core,5,axis=1)):
        return None
    nearby=cv2.dilate(core.astype(np.uint8),np.ones((5,5),np.uint8)).astype(bool)
    foreground=nearby & (blue-green>65)&(blue-red>28)&(red-green>-45)
    selected=cv2.dilate(foreground.astype(np.uint8),np.ones((3,3),np.uint8))
    mask=np.zeros((h,w),np.uint8)
    repaired=tile.copy()
    for y,line in enumerate(tile):
        clean=ground[y] & ~nearby[y]
        if clean.sum()<max(10,.10*len(line)):
            continue
        samples=line[clean].astype(np.int16)
        colour=np.median(samples,axis=0)
        if np.quantile(np.abs(samples-colour).max(axis=1),.9)>22:
            continue
        tint=(red[y]-green[y])-(colour[0]-colour[1])
        on_band=(blue[y]>165)&(blue[y]-red[y]>20)&(blue[y]-green[y]>48)
        # Weak JPEG fringes can stay visible after the strong magenta strokes have gone.
        selected[y]|=(on_band & (tint>11) & nearby[y]).astype(np.uint8)
        chosen=selected[y].astype(bool) & on_band
        selected[y]=chosen
        if chosen.any():
            columns=np.flatnonzero(clean)
            for channel in range(3):
                repaired[y,chosen,channel]=np.interp(np.flatnonzero(chosen),columns,line[clean,channel])
    mask[top:bottom,left:right]=selected*255
    result=cv2.inpaint(rgb,mask,3,cv2.INPAINT_TELEA)
    restored=np.any(repaired!=tile,axis=2)
    result[top:bottom,left:right][restored]=repaired[restored]
    return mask,result


def _purple_ink(rgb):
    red,green,blue=rgb.astype(np.int16).transpose(2,0,1)
    purple=((blue-red>60)&(blue-green>65)).astype(np.uint8)
    white=(np.min(rgb,axis=2)>166)&(np.ptp(rgb,axis=2)<65)
    ink=white & (cv2.dilate(purple,np.ones((5,5),np.uint8))>0)
    return purple,ink.astype(np.uint8)


def purple_positions(rgb,tile,expected):
    """Find visible letter strokes on the purple corner tag, including partial occlusions."""
    h,w=rgb.shape[:2]
    tw,th=expected
    l,t=round(.44*w),round(.79*h)
    purple,ink=_purple_ink(rgb[t:,l:])
    if np.count_nonzero(purple)<32:
        return

    _,ref=_purple_ink(tile)
    for factor in (1.,.85,1.15):
        size=round(tw*factor),round(th*factor)
        if min(size)<8 or size[0]>ink.shape[1] or size[1]>ink.shape[0]:
            continue
        stencil=cv2.resize(ref,size,interpolation=cv2.INTER_NEAREST)
        count=np.count_nonzero(stencil)
        if count<40:
            continue
        tolerant=cv2.dilate(ink,np.ones((3,3),np.uint8))
        scores=cv2.matchTemplate(tolerant,stencil,cv2.TM_CCORR)
        _,overlap,_,(x,y)=cv2.minMaxLoc(scores)
        local=ink[y:y+size[1],x:x+size[0]]
        visible=purple[y:y+size[1],x:x+size[0]]
        if overlap<count*.28 or visible.mean()<.17:
            continue
        expected_ink=cv2.dilate(stencil,np.ones((3,3),np.uint8))
        if np.count_nonzero(local & expected_ink)<.82*max(1,np.count_nonzero(local)):
            continue
        yield [(x+l)/w,(y+t)/h,(x+l+size[0])/w,(y+t+size[1])/h]
        return


def purple_repair(rgb,mark):
    from PIL import Image
    from .global_styles import digest
    ref=mark.get('reference') or {}
    if ref.get('locator')!=LOCATOR or not mark['watermark_id'].startswith('LIBRARY_GS_222-purple_'):
        return None
    if digest(ref['path'])!=ref['source']:
        raise ValueError('STYLE_REFERENCE_CHANGED')
    with Image.open(ref['path']) as im:
        bounds=[round(v*n) for v,n in zip(ref['bbox'],im.size*2)]
        _,stencil=_purple_ink(np.asarray(im.convert('RGB').crop(bounds)))
    h,w=rgb.shape[:2]
    l,t,r,b=[round(v*n) for v,n in zip(mark['bbox'],(w,h,w,h))]
    local=rgb[t:b,l:r]
    _,letters=_purple_ink(local)
    stencil=cv2.resize(stencil,(r-l,b-t),interpolation=cv2.INTER_NEAREST)
    kernel=np.ones((3,3),np.uint8)
    strokes=letters & cv2.dilate(stencil,kernel)
    if np.count_nonzero(strokes)<.23*max(1,np.count_nonzero(stencil)):
        return None
    # JPEG fringes around white letters remain legible when only white pixels are filled.
    # Sample background from purple pixels away from ink, excluding the foreground product.
    purple,_ = _purple_ink(local)
    radius = max(2, min(6, round((b-t)*.075)))
    halo = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (radius*2+1, radius*2+1))
    near_ink = cv2.dilate(strokes, halo)>0
    white = (local.min(axis=2)>166) & (np.ptp(local,axis=2)<65)
    red,green,blue = local.astype(np.int16).transpose(2,0,1)
    antialias = (blue-green>28) & (blue-red>18)
    supported_edge = (white | antialias) & (cv2.dilate(stencil,kernel)>0)
    selected = near_ink & ((purple>0) | supported_edge)
    ground = ((purple>0) & ~near_ink).astype(np.float32)
    sigma = max(3., radius*2.)
    density = cv2.GaussianBlur(ground,(0,0),sigma)
    if np.any(selected & (density<.025)):
        mask=np.zeros((h,w),np.uint8)
        mask[t:b,l:r]=cv2.dilate(strokes,kernel)*255
        return mask,cv2.inpaint(rgb,mask,3,cv2.INPAINT_TELEA)
    values = cv2.GaussianBlur(local.astype(np.float32)*ground[:,:,None],(0,0),sigma)
    fill = np.clip(np.rint(values / np.maximum(density[:,:,None],.001)),0,255).astype(np.uint8)
    mask=np.zeros((h,w),np.uint8)
    mask[t:b,l:r]=selected.astype(np.uint8)*255
    output=rgb.copy()
    output[t:b,l:r][selected]=fill[selected]
    return mask,output


def ct_red_footer(rgb, mark):
    """Recover yellow seller lettering over a red footer that varies in brightness."""
    if (mark.get('reference') or {}).get('locator') != CT_RED_FOOTER:
        return None
    height, width = rgb.shape[:2]
    left, top, right, bottom = [round(v * n) for v, n in zip(mark['bbox'], (width, height, width, height))]
    tile = rgb[top:bottom, left:right]
    if top < .84 * height or min(tile.shape[:2]) < 8:
        return None
    red, green, blue = tile.astype(np.int16).transpose(2, 0, 1)
    ink = (red > 175) & (green > 131) & (green - blue > 29) & (red - green < 108)
    ground = (red > 145) & (red - green > 110) & (red - blue > 110) & (green < 85)
    if ground.mean() < .48 or not .06 < ink.mean() < .42:
        return None
    if any(part.mean() < .015 for part in np.array_split(ink, 5, axis=1)):
        return None
    radius = max(2, min(7, round(tile.shape[0] * .12)))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
    nearby = cv2.dilate(ink.astype(np.uint8), kernel) > 0
    clean = (ground & ~nearby).astype(np.float32)
    density = cv2.GaussianBlur(clean, (0, 0), radius * 2.)
    supported = nearby & (red > 135) & (red - blue > 45)
    if np.any(ink & (density < .035)):
        return None
    selected = supported & (density >= .035)
    values = cv2.GaussianBlur(tile.astype(np.float32) * clean[:, :, None], (0, 0), radius * 2.)
    result = rgb.copy()
    result[top:bottom, left:right][selected] = np.rint(values[selected] / density[selected, None]).astype(np.uint8)
    mask = np.zeros((height, width), np.uint8)
    mask[top:bottom, left:right] = selected.astype(np.uint8) * 255
    return mask, result


def tomeka_repair(rgb, mark):
    """Isolate raised pale lettering from a darker footer with a local brightness baseline."""
    if (mark.get('reference') or {}).get('locator') != LOCATOR:
        return None
    if not mark['watermark_id'].startswith('LIBRARY_GS_tomeka-store_'):
        return None
    height,width = rgb.shape[:2]
    l,t,r,b = [round(v*n) for v,n in zip(mark['bbox'], (width,height,width,height))]
    crop = rgb[t:b,l:r]
    if min(crop.shape[:2])<8:
        return None
    gray = cv2.cvtColor(crop,cv2.COLOR_RGB2GRAY)
    size = max(5, 2*round((b-t)*.20)+1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(size,size))
    baseline = cv2.morphologyEx(gray,cv2.MORPH_OPEN,kernel)
    red,green,blue = crop.astype(np.int16).transpose(2,0,1)
    contrast = gray.astype(np.int16)-baseline
    ink = (contrast>24) & (red>125) & (red>=blue-8) & (green>=blue-14)
    if not .08<ink.mean()<.63 or any(part.mean()<.025 for part in np.array_split(ink,6,axis=1)):
        return None
    # Include the relief shadow immediately around the text, without filling its rectangle.
    pad = max(2,min(5,round((b-t)*.095)))
    halo = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*pad+1,2*pad+1))
    mask = np.zeros((height,width),np.uint8)
    mask[t:b,l:r] = cv2.dilate(ink.astype(np.uint8)*255,halo)
    return mask,cv2.inpaint(rgb,mask,4,cv2.INPAINT_TELEA)


@lru_cache(maxsize=1)
def diagonal_stencil():
    from PIL import Image
    path=Path(__file__).parent/'assets/global-222-glyphs.png'
    if hashlib.sha256(path.read_bytes()).hexdigest()!=DIAGONAL_SHA:
        raise ValueError('STYLE_REFERENCE_CHANGED')
    with Image.open(path) as image:
        return (np.asarray(image.convert('L'))>0).astype(np.uint8)


def diagonal_positions(rgb):
    from .diagonal_colour import relative_positions
    red,green,blue=rgb.astype(np.int16).transpose(2,0,1)
    cyan=((rgb.min(axis=2)>211)&(green-red>5)&(blue-red>5)).astype(np.uint8)
    ref=diagonal_stencil()
    relative=relative_positions(rgb,ref)
    if cyan.sum()<200:
        return sorted(relative)
    h,w=cyan.shape
    positions=[]
    for scale in dict.fromkeys((round(w/800,2),1.)):
        tw,th=round(ref.shape[1]*scale),round(ref.shape[0]*scale)
        if min(tw,th)<12 or tw>w or th>h:
            continue
        shape=cv2.resize(ref,(tw,th),interpolation=cv2.INTER_NEAREST)
        support=cv2.dilate(shape,np.ones((3,3),np.uint8))
        scores=cv2.matchTemplate(cyan,shape,cv2.TM_CCORR)
        for _ in range(32):
            _,mass,_,(x,y)=cv2.minMaxLoc(scores)
            if mass<.39*shape.sum():
                break
            patch=cyan[y:y+th,x:x+tw]
            if (patch & support).sum()>=.80*patch.sum():
                box=[x/w,y/h,(x+tw)/w,(y+th)/h]
                if not any(max(abs(a-b) for a,b in zip(old,box))<.035 for old in positions):
                    positions.append(box)
            scores[max(0,y-th//2):y+th//2+1,max(0,x-tw//2):x+tw//2+1]=-1
    for box in relative:
        if not any(max(abs(a-b) for a,b in zip(old,box))<.035 for old in positions):
            positions.append(box)
    return sorted(positions)
