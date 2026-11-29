"""Foreground evidence for complete, human-approved reusable shop stamps."""
import cv2
import numpy as np
from PIL import Image


def foreground(tile):
    """Estimate a stencil only when all borders agree on the background."""
    if min(tile.shape[:2]) < 8:
        return None
    pixels = tile.astype(np.int16)
    edge = np.concatenate((pixels[0],pixels[-1],pixels[:,0],pixels[:,-1]))
    background = np.median(edge, axis=0)
    if np.quantile(abs(edge-background).max(axis=1),.95) > 14:
        return None
    ink = abs(pixels-background).max(axis=2) > 20
    if ink.sum() < 16 or not .012 <= ink.mean() <= .72:
        return None
    return ink.astype(np.uint8)*255


def locate(target, template, edges):
    ink = foreground(template)
    if ink is None:
        return
    outline = cv2.Canny(cv2.cvtColor(template,cv2.COLOR_RGB2GRAY),35,90)
    if np.count_nonzero(outline)<14:
        return
    height,width = outline.shape
    scores = cv2.matchTemplate(edges,outline,cv2.TM_CCORR_NORMED)
    for _ in range(64):
        _,score,_,(x,y) = cv2.minMaxLoc(scores)
        if score < .82:
            break
        region = target[y:y+height,x:x+width]
        color_error = abs(region.astype(np.int16)-template.astype(np.int16)).max(axis=2)[ink>0]
        if np.quantile(color_error,.70) <= 28:
            yield x,y
        scores[max(0,y-height//2):y+height//2+1,max(0,x-width//2):x+width//2+1] = -1


def strong_channels(rgb):
    """Find saturated pixels whose dominant colour is unambiguous."""
    ordered = np.sort(rgb, axis=2).astype(np.int16)
    dominant = rgb.argmax(axis=2)
    return np.where((ordered[:, :, 2] - ordered[:, :, 0] >= 85)
                    & (ordered[:, :, 2] - ordered[:, :, 1] >= 35), dominant, -1)


def locate_colour(target, template, target_channels):
    """Locate opaque two-colour marks independently of the surrounding artwork."""
    channels = strong_channels(template)
    kernel = np.ones((3, 3), dtype=np.uint8)
    masks = [cv2.erode((channels == channel).astype(np.uint8), kernel,
                       borderType=cv2.BORDER_CONSTANT, borderValue=0).astype(bool)
             for channel in range(3)]
    ranked = sorted(range(3), key=lambda channel: np.count_nonzero(masks[channel]), reverse=True)
    first, second = ranked[:2]
    primary, secondary = masks[first], masks[second]
    count = np.count_nonzero(primary) + np.count_nonzero(secondary)
    if min(np.count_nonzero(primary), np.count_nonzero(secondary)) < max(24, .12 * count):
        return
    pattern = (channels == first).astype(np.float32) - (channels == second).astype(np.float32)
    minimum_score = .84 * np.count_nonzero(pattern)
    colours = (target_channels == first).astype(np.float32) - (target_channels == second).astype(np.float32)
    scores = cv2.matchTemplate(colours, pattern, cv2.TM_CCORR)
    height, width = pattern.shape
    expected = [template[mask].astype(np.int16) for mask in (primary, secondary)]
    for _ in range(64):
        _, score, _, (x, y) = cv2.minMaxLoc(scores)
        if score < minimum_score:
            break
        crop = target[y:y+height, x:x+width]
        if all(np.quantile(np.abs(crop[mask].astype(np.int16) - pixels).max(axis=1), .90) <= 32
               for mask, pixels in zip((primary, secondary), expected)):
            yield x, y
        scores[max(0,y-height//2):y+height//2+1,max(0,x-width//2):x+width//2+1] = -1


def stencil(rgb, mark):
    from .global_styles import digest
    reference = mark['reference']
    if digest(reference['path']) != reference['source']:
        raise ValueError('STYLE_REFERENCE_CHANGED')
    with Image.open(reference['path']) as im:
        bounds = [round(v*n) for v,n in zip(reference['bbox'],im.size*2)]
        ink = foreground(np.asarray(im.convert('RGB').crop(bounds)))
    if ink is None:
        return None
    height,width = rgb.shape[:2]
    l,t,r,b = [round(v*n) for v,n in zip(mark['bbox'],(width,height,width,height))]
    resized = cv2.resize(ink,(r-l,b-t),interpolation=cv2.INTER_NEAREST)
    mask = np.zeros((height,width),np.uint8)
    mask[t:b,l:r] = cv2.dilate(resized,np.ones((3,3),np.uint8))
    return mask, cv2.inpaint(rgb,mask,3,cv2.INPAINT_TELEA)


def stroke_directions(gray):
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    magnitude = cv2.magnitude(gx, gy)
    scale = np.maximum(magnitude, 22)
    return np.dstack((gx / scale, gy / scale)), magnitude


def locate_strokes(template, target_directions):
    # Isolate a reusable design from a uniform reference field. Both sides of
    # its strokes should still outline that same design on a different field.
    ink = foreground(template)
    if ink is None:
        return
    gray = cv2.cvtColor(template, cv2.COLOR_RGB2GRAY)
    direction, strength = stroke_directions(gray)
    edges = (strength > max(28, float(strength.max()) * .23))
    edges[[0,-1],:] = False
    edges[:,[0,-1]] = False
    count = int(edges.sum())
    if count < 55:
        return
    # A single stripe, circle or rectangle offers too little identity evidence.
    corners = cv2.goodFeaturesToTrack(gray, 24, .06, 2)
    if corners is None or len(corners) < 10:
        return
    kernel = direction * edges[:,:,None]
    scores = cv2.matchTemplate(target_directions, kernel, cv2.TM_CCORR) / count
    height, width = edges.shape
    # A semitransparent neutral design can lose contrast over a subject.
    # Allow weaker whole-image evidence only if independent pieces register
    # to the same displacement on the new background.
    flat_ink = (np.ptp(template.astype(np.int16),axis=2)[ink>0] < 12).mean() > .95
    low_contrast = np.ptp(gray.astype(float)) <= 165
    translucent = flat_ink and low_contrast and width >= 50 and count >= 170
    for _ in range(64):
        _,score,_,(x,y) = cv2.minMaxLoc(scores)
        if score < (.42 if translucent else .77):
            break
        patch = target_directions[y:y+height,x:x+width]
        agreement = np.sum(direction*patch,axis=2)
        # Require the whole shape, including the last letters, not just the
        # high-contrast portion common to several neighbouring shop names.
        evidence = []
        for band in np.array_split(np.arange(width), 8):
            active = edges[:,band]
            if active.sum() >= 9:
                evidence.append(float(np.mean(agreement[:,band][active] > .64)))
        strong = score >= .77 and len(evidence) >= 2 and min(evidence) >= .78
        if strong or (translucent and score < .77 and _registered_parts(target_directions,kernel,edges,x,y)):
            yield x,y
        scores[max(0,y-height//2):y+height//2+1,max(0,x-width//2):x+width//2+1] = -1


def _registered_parts(target, kernel, edges, x, y):
    h,w=edges.shape
    margin=3
    left=max(0,x-margin);top=max(0,y-margin)
    right=min(target.shape[1],x+w+margin);bottom=min(target.shape[0],y+h+margin)
    pieces=0
    for band in np.array_split(np.arange(w),5):
        sample=edges[:,band]
        if sample.sum()<20:
            continue
        region=target[top:bottom,left+band[0]:right-w+band[-1]+1]
        pattern=np.ascontiguousarray(kernel[:,band])
        scores=cv2.matchTemplate(region,pattern,cv2.TM_CCORR)/sample.sum()
        _,best,_,offset=cv2.minMaxLoc(scores)
        actual=float(scores[y-top,x-left])
        if actual<.25 or actual<best-.065 or max(abs(x-left-offset[0]),abs(y-top-offset[1]))>1:
            return False
        pieces+=1
    return pieces>=4


def single_ink(template):
    # Infer a solid coloured ink only from an isolated approved template.
    if foreground(template) is None:
        return None
    rgb=template.astype(np.int16)
    chroma=rgb.max(axis=2)-rgb.min(axis=2)
    saturated=chroma[chroma>65]
    if not saturated.size:
        return None
    strong=chroma>=max(70, np.percentile(saturated,70))
    if strong.sum()<36:
        return None
    colour=np.median(rgb[strong],axis=0)
    distance=np.abs(rgb-colour).max(axis=2)
    core=distance<=20
    # The reference must describe one ink. A matching prefix in a multicolour
    # design cannot stand in for the untested remainder.
    ink=foreground(template)>0
    hue=rgb-rgb.min(axis=2,keepdims=True)
    hue=hue/np.maximum(1,chroma[:,:,None])
    reference_hue=(colour-colour.min())/max(1,colour.max()-colour.min())
    if np.count_nonzero(ink & (np.abs(hue-reference_hue).max(axis=2)>.2))>.1*ink.sum():
        return None
    if core.sum()<.8*strong.sum() or core.sum()<36:
        return None
    corners=cv2.goodFeaturesToTrack(core.astype(np.float32),24,.07,2)
    if corners is None or len(corners)<10:
        return None
    return colour.astype(int),core


def locate_single_ink(target, template, palette_masks):
    pattern=single_ink(template)
    if pattern is None:
        return
    colour,core=pattern
    key=tuple(colour)
    if key not in palette_masks:
        # A product can have many templates. Bound full-canvas mask storage.
        if len(palette_masks)>=6:
            palette_masks.clear()
        low=np.maximum(0,colour-32).tolist()
        high=np.minimum(255,colour+32).tolist()
        palette_masks[key]=(cv2.inRange(target,tuple(low),tuple(high))>0).astype(np.float32)
    observed=palette_masks[key]
    if observed.sum()<.88*core.sum():
        return
    h,w=core.shape
    strokes=core.astype(np.uint8)
    near=cv2.dilate(strokes,np.ones((5,5),np.uint8)).astype(bool)
    outside=near & ~cv2.dilate(strokes,np.ones((3,3),np.uint8)).astype(bool)
    if outside.sum()<16:
        return
    # Penalising the surrounding ink rejects a solid product surface as a match.
    kernel=core.astype(np.float32)/core.sum()-.35*outside.astype(np.float32)/outside.sum()
    scores=cv2.matchTemplate(observed,kernel.astype(np.float32),cv2.TM_CCORR)
    for _ in range(64):
        _,score,_,(x,y)=cv2.minMaxLoc(scores)
        if score<.82:
            break
        actual=observed[y:y+h,x:x+w]>0
        recall=(actual & core).sum()/core.sum()
        extra=np.count_nonzero(actual & ~near)
        # Each part of the design must retain its ink. Shared prefixes alone
        # cannot authorize replacing another seller's or a manufacturer's name.
        bands=[band for band in np.array_split(np.arange(w),8) if core[:,band].sum()>=4]
        if (recall>=.94 and extra<=.24*core.sum() and len(bands)>=2 and
                all(np.mean(actual[:,band][core[:,band]])>=.85 for band in bands)):
            yield x,y
        scores[max(0,y-h//2):y+h//2+1,max(0,x-w//2):x+w//2+1]=-1
