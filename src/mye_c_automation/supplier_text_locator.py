"""Locate a complete, previously approved supplier wordmark using local OCR and its glyphs."""
from collections import OrderedDict
from threading import Lock
from unicodedata import normalize

import cv2
import numpy as np

from .shop_lettering import _lock, _reader


_recent=OrderedDict()
_recent_lock=Lock()


def _key(text):
    return ''.join(ch for ch in normalize('NFKC',text).casefold() if ch.isalnum())


def readings(image,*,name_length=None):
    """Detect lines once, then recognize only plausible standalone supplier lines."""
    height,width=image.shape[:2]
    scale=min(4, max(1,54/height), 960/max(width,height))
    resized=cv2.resize(image,None,fx=scale,fy=scale,interpolation=cv2.INTER_CUBIC)
    with _lock:
        engine=_reader()
        if name_length is None:
            result,_=engine(cv2.cvtColor(resized,cv2.COLOR_RGB2BGR),use_det=False,use_cls=False)
            return [(text,float(score),(0,0,width,height)) for text,score in result or ()]
        polygons,_=engine(cv2.cvtColor(resized,cv2.COLOR_RGB2BGR),use_rec=False,use_cls=False)
    lines=[]
    detected=[]
    for polygon in polygons or ():
        points=np.asarray(polygon)/scale
        if abs(points[1,1]-points[0,1])>.15*max(1,points[1,0]-points[0,0]):
            continue
        left,top=np.floor(points.min(axis=0)).astype(int)
        right,bottom=np.ceil(points.max(axis=0)).astype(int)
        box=max(0,left),max(0,top),min(width,right),min(height,bottom)
        detected.append(box)
        aspect=(box[2]-box[0])/max(1,box[3]-box[1])
        if box[3]-box[1]>=6 and max(1.65,.19*name_length)<=aspect<=1.4*name_length:
            lines.append((box,points.astype(np.float32)))
    # Busy packaging can contain dozens of text blocks. Leave it to the main
    # matcher if a standalone seller line cannot be isolated cheaply.
    if len(lines)>10:
        return []
    results=[]
    with _lock:
        frame=cv2.cvtColor(image,cv2.COLOR_RGB2BGR)
        for (x,y,r,b),polygon in lines:
            if _near_copy((x,y,r,b),detected):
                continue
            crop,=engine.get_crop_img_list(frame,[polygon])
            raw,_=engine(crop,use_det=False,use_cls=False)
            for text,confidence in raw or ():
                results.append((text,float(confidence),(x,y,r,b)))
    return results


def _near_copy(box,others):
    left,top,right,bottom=box
    height=bottom-top
    for x,y,r,b in others:
        if (x,y,r,b)==box or not .52*height<b-y<1.7*height:
            continue
        # In-line prefixes/suffixes or a neighbouring, aligned body-text line.
        inline=min(b,bottom)-max(y,top)>.65*min(height,b-y)
        if inline and -height*.15<=max(left-r,x-right)<height*.62:
            return True
        if (abs(left-x)<height*.7 and r-x>(right-left)*.48
                and -height*.15<=max(top-b,y-bottom)<height*.70):
            return True
    return False


def _signatures(tile):
    # Coloured ink has the same hue when its luminance switches polarity across
    # a dark product and a white background.
    channels=tile.astype(np.int16)
    for channel in range(3):
        dominance=channels[:,:,channel]-np.maximum(channels[:,:,(channel+1)%3],channels[:,:,(channel+2)%3])
        mask=dominance>max(18,float(np.percentile(dominance,90))*.38)
        if not .055<mask.mean()<.57:
            continue
        _,labels,stats,_=cv2.connectedComponentsWithStats(mask.astype(np.uint8))
        keep=(stats[:,4]>=2)&(stats[:,2]<tile.shape[1]*.29)&(stats[:,3]>=2)
        keep[0]=False
        ink=keep[labels]
        y,x=np.nonzero(ink)
        if len(y)<24 or np.ptp(x)<.78*tile.shape[1] or np.ptp(y)<4:
            continue
        shape=cv2.resize(ink[y.min():y.max()+1,x.min():x.max()+1].astype(np.uint8),(192,28),interpolation=cv2.INTER_NEAREST)
        hue=np.median(channels[ink],axis=0)
        yield channel+2,(np.ptp(x)+1)/(np.ptp(y)+1),shape,hue
    gray=cv2.cvtColor(tile,cv2.COLOR_RGB2GRAY)
    # Signed local contrast retains ink polarity across different backdrops.
    gray=gray.astype(np.float32)
    contrast=gray-cv2.GaussianBlur(gray,(0,0),max(1,gray.shape[0]*.13))
    for sign in (1,-1):
        magnitude=contrast*sign
        ink=magnitude>max(5,float(np.percentile(magnitude,87))*.52)
        if not .04<ink.mean()<.52:
            continue
        y,x=np.nonzero(ink)
        left,right=np.percentile(x,[.5,99.5]).astype(int)
        top,bottom=np.percentile(y,[.5,99.5]).astype(int)
        if bottom-top<3 or right-left<16:
            continue
        signature=cv2.resize(ink[top:bottom+1,left:right+1].astype(np.uint8),(192,28),interpolation=cv2.INTER_NEAREST)
        # Colour comes from peak-contrast ink, not from the photographic background.
        color=np.median(tile[magnitude>=np.percentile(magnitude[ink],75)],axis=0)
        border=np.concatenate((tile[0],tile[-1],tile[:,0],tile[:,-1]))
        background=np.median(border,axis=0)
        if np.max(np.abs(color-background))<14:
            continue
        yield sign,(right-left)/(bottom-top),signature,color


def _glyph_features(tile):
    h,w=tile.shape[:2]; scale=min(3,48/max(1,h),1100/max(1,w))
    rgb=cv2.resize(tile,None,fx=scale,fy=scale,interpolation=cv2.INTER_CUBIC)
    gray=cv2.cvtColor(rgb,cv2.COLOR_RGB2GRAY)
    lab=cv2.cvtColor(rgb,cv2.COLOR_RGB2LAB)
    # Strongly chromatic foreground edges survive a change of luminance polarity.
    views=[gray,lab[:,:,1],lab[:,:,2]]
    output=[]
    for channel in views:
        if np.percentile(channel,95)-np.percentile(channel,5)<10:
            output.append(None);continue
        high=cv2.subtract(channel,cv2.GaussianBlur(channel,(0,0),5),dtype=cv2.CV_32F)
        contrast=np.percentile(np.abs(high),95)
        prepared=np.clip(127+70*high/max(7,contrast),0,255).astype('uint8')
        pts,desc=cv2.SIFT_create(nfeatures=180,contrastThreshold=.035).detectAndCompute(prepared,None)
        if desc is None or len(desc)<10:output.append(None);continue
        coords=np.array([p.pt for p in pts],np.float32)
        output.append((coords/np.array([rgb.shape[1],rgb.shape[0]],np.float32),desc))
    return output
def _verified_font(a,b):
    for aa,bb in zip(a,b):
        if aa is None or bb is None:continue
        p,d=aa;q,e=bb
        good=[m for m,n in cv2.BFMatcher().knnMatch(d,e,k=2) if m.distance<.72*n.distance]
        if len(good)<8:continue
        x=p[[m.queryIdx for m in good]]; y=q[[m.trainIdx for m in good]]
        # Canonical line width and height. Reprojection error counts in pixels on a 400px word.
        scaled=np.array([400,40],np.float32)
        m,inl=cv2.estimateAffine2D(x*scaled,y*scaled,method=cv2.RANSAC,ransacReprojThreshold=2)
        if m is None:continue
        a00,xy,dx=m[0];yx,a11,dy=m[1];keep=inl.ravel()>0; spans=np.ptp(x[keep],axis=0)
        if keep.sum()>=8 and keep.mean()>.64 and spans[0]>.59 and spans[1]>.17 and .77<a00<1.28 and .65<a11<1.6 and abs(yx)<.045 and abs(xy)<.42 and abs(dx)<37 and abs(dy)<11:
            return True
    return False


def _similar(reference,candidate):
    candidates=list(_signatures(candidate))
    kernel=np.ones((3,3),np.uint8)
    palette_compatible=False
    for sign,aspect,strokes,color in _signatures(reference):
        for other_sign,other_aspect,other,other_color in candidates:
            if sign!=other_sign or not .82<aspect/other_aspect<1.22:
                continue
            if np.abs((color-color.mean())-(other_color-other_color.mean())).max()>42 or abs(color.mean()-other_color.mean())>60:
                continue
            palette_compatible=True
            a=strokes.astype(bool)
            b=other.astype(bool)
            near_a=cv2.dilate(strokes,kernel)>0
            near_b=cv2.dilate(other,kernel)>0
            if np.mean(near_a[b])<.84 or np.mean(near_b[a])<.84:
                continue
            # Every part of the line must retain the approved layout.
            if all(np.count_nonzero(a[:,i:i+48]&near_b[:,i:i+48])>=.70*max(1,np.count_nonzero(a[:,i:i+48]))
                   for i in range(0,192,48)):
                return True
    return palette_compatible and _verified_font(_glyph_features(reference),_glyph_features(candidate))


def _complete_supplier_line(rgb,box,observed,name):
    """Reread a possible clipped end of a long supplier line before matching its artwork."""
    if len(name)<12 or observed not in (name[1:],name[:-1]):
        return None
    h,w = rgb.shape[:2]
    l,t,r,b = box
    pad = max(3,round((b-t)*.22))
    vertical = max(1,round((b-t)*.12))
    x0,x1=max(0,l-pad),min(w,r+pad)
    y0,y1=max(0,t-vertical),min(h,b+vertical)
    try:
        lines=readings(rgb[y0:y1,x0:x1])
    except (ImportError,OSError,ValueError,TypeError,RuntimeError,cv2.error):
        return None
    if len(lines)==1 and lines[0][1]>=.90 and _key(lines[0][0])==name:
        return (x0,t,r,b) if observed==name[1:] else (l,t,x1,b)
    return None


def _red_strokes(rgb):
    channels = rgb.astype(np.int16)
    excess = channels[:, :, 0] - channels[:, :, 1:].max(axis=2)
    red = np.maximum(excess, 0).astype(np.uint8)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
    # An opening removes narrow ink strokes while keeping broad red product parts.
    return np.minimum(cv2.morphologyEx(red, cv2.MORPH_TOPHAT, kernel), 95)


def _red_word_positions(scene, pattern):
    h, w = pattern.shape
    if h > scene.shape[0] or w > scene.shape[1]:
        return
    scores = cv2.matchTemplate(scene, pattern, cv2.TM_CCOEFF_NORMED)
    bands = np.array_split(np.arange(w), 8)
    for _ in range(12):
        _, score, _, (x, y) = cv2.minMaxLoc(scores)
        if score < .80:
            break
        scores[max(0, y-h//2):y+h//2+1, max(0, x-w//2):x+w//2+1] = -1
        candidate = scene[y:y+h, x:x+w]
        # A matching prefix, suffix or scattered product edges are insufficient.
        if all(cv2.matchTemplate(candidate[:, band], pattern[:, band],
                                 cv2.TM_CCOEFF_NORMED)[0, 0] >= .65 for band in bands):
            yield (x, y, x+w, y+h), score


def locate_red_supplier(rgb, digest, rules, store, templates, known_hits=()):
    """Search by chroma for a full-line wordmark corroborated by two approved photographs."""
    name = _key(store or '')
    if len(name) < 6:
        return []
    by_style = {}
    for row in rules:
        if (row.get('source_store') != store or _key(row.get('label') or '') != name
                or row.get('status', 'active') != 'active' or row.get('source_only', True)
                or not row.get('reusable_sample') or not row.get('approval_version')
                or row.get('content_type') != 'TEXT' or row.get('source') == digest
                or row.get('reading_target', 'text') not in ('text', 'red_text', 'horizontal')
                or not row.get('path')):
            continue
        by_style.setdefault(row['style'], {}).setdefault(row['source'], row)
    height, width = rgb.shape[:2]
    scene = None
    found = []
    for style, independent in by_style.items():
        if len(independent) < 2:
            continue
        evidence = []
        for row in list(independent.values())[:4]:
            a, b, c, d = row['bbox']
            tile = templates.crop(row['path'], row['source'], tuple(row['bbox']))
            h, w = tile.shape[:2]
            if not (8 <= h <= 110 and 4*h <= w <= 1200):
                continue
            pattern = _red_strokes(tile)
            strong = pattern > 32
            if not .035 < strong.mean() < .52 or any(
                    portion.mean() < .025 for portion in np.array_split(strong, 8, axis=1)):
                continue
            if scene is None:
                scene = _red_strokes(rgb)
            sizes = [(w, h), (round((c-a)*width), round((d-b)*height))]
            observations = []
            for tw, th in dict.fromkeys(sizes):
                if tw < 32 or th < 6 or tw > width or th > height:
                    continue
                template = pattern if (tw, th) == (w, h) else cv2.resize(pattern, (tw, th))
                for bounds, score in _red_word_positions(scene, template):
                    x, y, r, bot = bounds
                    box = [x/width, y/height, r/width, bot/height]
                    if any(hit.get('style') == style and _overlap(box, hit['bbox']) > .65
                           for hit in known_hits):
                        continue
                    previous = [prior for prior in evidence if _overlap(prior[1], box) > .68]
                    if previous and not any(prior['style'] == style and _overlap(region, box) > .68
                                            for prior, region in found):
                        best = max([*previous, (row, box, score)], key=lambda item: item[2])
                        # Retain independent approved samples for calibration on differently
                        # coloured scenes. The verifier reopens each by its bound digest.
                        support = list(independent.values())
                        indices = np.linspace(0, len(support)-1, min(12, len(support)), dtype=int)
                        snapshots = [{k: support[i][k] for k in ('source', 'bbox', 'path')}
                                     for i in indices]
                        found.append((dict(best[0], red_supplier_support=snapshots), best[1]))
                    observations.append((row, box, score))
            evidence.extend(observations)
    return found


def locate(rgb,digest,rules,store,templates,known_hits=()):
    name=_key(store or '')
    if len(name)<3 or (name.isascii() and len(name)<6):
        return []
    candidates=[rule for rule in rules if rule.get('source_store')==store and rule.get('status','active')=='active'
                and rule.get('content_type')=='TEXT' and rule.get('reading_target','text') in ('text','red_text','horizontal')
                and rule.get('reusable_sample') and rule.get('approval_version') and not rule.get('source_only',True)
                and rule.get('path') and rule.get('source')!=digest]
    if not candidates:
        return []
    identity=(digest,len(name))
    with _recent_lock:
        lines=_recent.get(identity)
    if lines is None:
        try:
            lines=readings(rgb,name_length=len(name))
        except (ImportError,OSError,ValueError,TypeError,RuntimeError,cv2.error):
            return []
        with _recent_lock:
            _recent[identity]=lines
            _recent.move_to_end(identity)
            if len(_recent)>192:
                _recent.popitem(last=False)
    height,width=rgb.shape[:2]
    pending=[]
    for text,confidence,(left,top,right,bottom) in lines:
        if confidence<.9:
            continue
        if _key(text)!=name:
            complete=_complete_supplier_line(rgb,(left,top,right,bottom),_key(text),name)
            if complete is None:
                continue
            left,top,right,bottom=complete
        box=[left/width,top/height,right/width,bottom/height]
        if any(_overlap(box,hit['bbox'])>.80 for hit in known_hits if hit.get('source_store')==store):
            continue
        pending.append((box,rgb[top:bottom,left:right]))
    if not pending:
        return []
    if not hasattr(templates,'supplier_readings'):
        templates.supplier_readings=OrderedDict()
    cache=templates.supplier_readings
    candidates.sort(key=lambda r:_key(r.get('label',''))!=name)
    attempts={}
    examined=0
    found=[]
    for rule in candidates:
        style=rule['style']
        if attempts.get(style,0)>=3:
            continue
        attempts[style]=attempts.get(style,0)+1
        key=(rule['path'],rule['source'],tuple(rule['bbox']))
        tile=templates.crop(*key)
        if min(tile.shape[:2])<5 or tile.shape[1]<2*tile.shape[0]:
            continue
        compatible=[i for i,(_,crop) in enumerate(pending) if _similar(tile,crop)]
        if not compatible:
            continue
        if key not in cache:
            if examined>=4:
                break
            examined+=1
            try:
                cache[key]=readings(tile)
            except (ImportError,OSError,ValueError,TypeError,RuntimeError,cv2.error):
                continue
            if len(cache)>256:
                cache.popitem(last=False)
        # A shop name embedded in a slogan or on a multiline printed panel is
        # insufficient. Demand one standalone full name in the approved crop.
        if len(cache[key])!=1:
            continue
        text,confidence,(x,y,r,b)=cache[key][0]
        if confidence<.9 or _key(text)!=name:
            continue
        remaining=[]
        for index,(box,crop) in enumerate(pending):
            if index in compatible:
                found.append((rule,box))
            else:
                remaining.append((box,crop))
        pending=remaining
        if not pending:
            break
    return found


def _overlap(a,b):
    area=max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))
    return area/max((a[2]-a[0])*(a[3]-a[1]),(b[2]-b[0])*(b[3]-b[1]),1e-9)


def verify_removed_name(original,pixels,mask,mark):
    """Reject a local repair when the originally verified full name is still legible."""
    name=_key(mark.get('ocr_verified_supplier_name') or '')
    if not name:
        return
    height,width=original.shape[:2]
    x,y,r,b=(round(v*n) for v,n in zip(mark['bbox'],(width,height,width,height)))
    crop=original[y:b,x:r].copy()
    selected=mask[y:b,x:r]>0
    crop[selected]=pixels[y:b,x:r][selected]
    try:
        lines=readings(crop)
    except (ImportError,OSError,ValueError,TypeError,RuntimeError,cv2.error) as error:
        raise ValueError('SUPPLIER_NAME_READBACK_UNAVAILABLE') from error
    if any(confidence>=.75 and name in _key(text) for text,confidence,_ in lines):
        raise ValueError('VISIBLE_APPROVED_SUPPLIER_NAME_REMAINS')
