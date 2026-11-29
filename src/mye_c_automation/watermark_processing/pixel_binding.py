"""Localize a horizontal chromatic text line inside a bounded model search area."""
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256

import cv2
import numpy as np
from PIL import Image

from mye_c_automation.ai_judge.image_action_decision import mark_disposition, region


@dataclass
class TextBinding:
    watermark_id: str
    box: tuple
    channel: int
    strokes: np.ndarray
    relocates: bool

    def receipt(self):
        return dict(watermark_id=self.watermark_id, bbox_pixels=list(self.box),
                    channel=self.channel, stroke_pixels=int(np.count_nonzero(self.strokes)),
                    relocated=self.relocates)


def pixel_digest(path):
    with Image.open(path) as image:
        rgba = image.convert('RGBA')
        return sha256(str(rgba.size).encode() + rgba.tobytes()).hexdigest()


def _chroma(pixels, channel):
    red, green, blue = np.moveaxis(pixels[:, :, :3], -1, 0).astype(np.int16)
    channels = (red, green, blue)
    return channels[channel] - np.maximum(channels[(channel+1)%3], channels[(channel+2)%3])


def _protected_text(observation, shape):
    h, w = shape
    blocked = np.zeros(shape,np.uint8)
    marks = [m for m in observation['watermarks'] if mark_disposition(m) == 'PROTECTED']
    marks.extend(m for m in observation.get('preserve_regions',[])
                 if m.get('kind') != 'PRODUCT_FOREGROUND')
    for mark in marks:
        vertices = np.rint(np.array(region(mark))*[w-1,h-1]).astype(np.int32)
        cv2.fillPoly(blocked,[vertices],1)
    return blocked


def _lines(pixels, blocked, bbox, *, broad_hint=False, extended=False):
    h,w = pixels.shape[:2]
    x0,y0,x1,y1 = bbox
    width,height = x1-x0,y1-y0
    if width < max(24,2.5*height) or height < 5:
        return []
    mx = min(round(.65*width if extended else .45*width),round((.19 if extended else .12)*w))
    my = min(round((6 if extended else 2.5)*height),round((.24 if extended else .12)*h))
    left,top,right,bottom = max(0,x0-mx),max(0,y0-my),min(w,x1+mx),min(h,y1+my)
    window = np.s_[top:bottom,left:right]
    candidates = []
    for channel in range(3):
        response = _chroma(pixels[window],channel)
        chroma = np.clip(response,0,255).astype(np.uint8)
        size = max(3,min(9,round(height*.19)|1))
        thin = cv2.morphologyEx(chroma,cv2.MORPH_TOPHAT,np.ones((size,size),np.uint8))
        ink = ((thin >= 12) & (chroma >= 22) & (blocked[window] == 0)).astype(np.uint8)
        # Split dense horizontal rows before joining glyphs so adjacent
        # product edges cannot pull a line into a tall connected component.
        row_counts = ink.sum(axis=1)
        threshold = max(.34*width,.60*int(row_counts.max())) if extended else (
            max(.31*width,.70*int(row_counts.max())) if broad_hint else .48*width)
        dense = (row_counts >= max(6,threshold)).astype(np.uint8)
        band = cv2.dilate(dense[:,None],np.ones((max(3,round(height*.23)|1),1),np.uint8))
        ink *= band
        _,components,stats,_ = cv2.connectedComponentsWithStats(ink,8)
        valid = ((stats[:,cv2.CC_STAT_AREA] >= 3) &
                 (stats[:,cv2.CC_STAT_WIDTH] <= max(18,2*height)))
        valid[0] = False
        strokes = valid[components].astype(np.uint8)
        join_width = max(7,round(height*(3.3 if extended else 1.6)))
        joined = cv2.dilate(strokes,np.ones((max(3,round(height*.28)),join_width),np.uint8))
        groups,indices = cv2.connectedComponents(joined,8)
        for group in range(1,groups):
            selected = (indices == group) & (strokes > 0)
            ys,xs = np.where(selected)
            if len(xs) < 45 or len(np.unique(components[selected])) < 8:
                continue
            a,b,c,d = map(int,(xs.min(),ys.min(),xs.max()+1,ys.max()+1))
            span,line_height = c-a,d-b
            overlap = max(0,min(c+left,x1)-max(a+left,x0))
            if (span < (.73 if extended else .54 if broad_hint else .68)*width
                    or span > 1.8*width or overlap < .60*min(span,width)
                    or line_height > min(.065*h,(1.20 if extended else .85)*height) or span < 4*line_height
                    or np.count_nonzero(np.any(selected[b:d,a:c],axis=0)) < .42*span):
                continue
            # Look for a long, sparse row with distributed, consistently colored strokes.
            strength = float(np.median(response[selected]))
            score = min(1.,span/width)*min(strength,105)*min(1.,len(xs)/(1.6*span))
            candidates.append((score,(a+left,b+top,c+left,d+top),channel,selected[b:d,a:c]))
    return sorted(candidates,key=lambda row:row[0],reverse=True)


def bind_text(pixels, observation):
    """The original model decision remains sealed. Bind only supported geometry."""
    if observation.get('schema_version') != 'image-review.staged-v1':
        return observation,[]
    executed = deepcopy(observation)
    h,w = pixels.shape[:2]
    blocked = _protected_text(observation,(h,w))
    bindings = []
    for mark in executed['watermarks']:
        if (mark_disposition(mark) != 'REMOVABLE' or mark.get('content_type') != 'TEXT'
                or 'bbox' not in mark or mark.get('repair_mode') not in (None,'REGION')):
            continue
        x0,y0,x1,y1 = box = tuple(round(v*n) for v,n in zip(mark['bbox'],(w,h,w,h)))
        lines = _lines(pixels,blocked,box)
        if not lines and x1-x0 >= max(.40*w, 12*(y1-y0)):
            lines = _lines(pixels,blocked,box,broad_hint=True)
        height = y1-y0
        # A frame-edge overlay can be far above a dense row of product
        # labels. Allow lateral completion there, but anchor the search to
        # the original edge instead of switching to an interior row.
        near_edge = min(y0,h-y1) < 3*height
        extended = [] if near_edge else _lines(pixels,blocked,box,extended=True)
        if not lines or lines[0][0] < 32:
            lines = extended
        elif extended:
            strength,(a,b,c,d),channel,_ = extended[0]
            score,(x,y,u,v),local_channel,_ = lines[0]
            same_row = min(d,v)-max(b,y) >= .50*min(d-b,v-y)
            if (same_row and channel==local_channel and strength>=.82*score
                    and c-a>=1.15*(u-x) and min(c,u)-max(a,x)>=.75*(u-x)):
                lines = extended
        if not lines or lines[0][0] < 32:
            continue
        score,(left,top,right,bottom),channel,strokes = lines[0]
        if any(other >= .80*score and (b >= bottom or d <= top or c <= left or a >= right)
               for other,(a,b,c,d),_,_ in lines[1:]):
            continue
        intersection = strokes[max(0,y0-top):max(0,y1-top),max(0,x0-left):max(0,x1-left)]
        coverage = np.count_nonzero(intersection)/np.count_nonzero(strokes)
        outside_end = max(x0-left,right-x1) >= max(4,.32*(bottom-top))
        relocates = bool(coverage < .82 or outside_end)
        if relocates:
            pad = max(2,round((bottom-top)*.13))
            keep_height = near_edge and min(y1,bottom)-max(y0,top) >= .50*(bottom-top)
            upper,lower = ((min(y0,top-pad),max(y1,bottom+pad)) if keep_height else (top-pad,bottom+pad))
            proposed = (max(0,min(x0,left-pad)),max(0,upper),
                        min(w,max(x1,right+pad)),min(h,lower))
            a,b,c,d = proposed
            added = blocked[b:d,a:c].copy()
            added[max(0,y0-b):max(0,y1-b),max(0,x0-a):max(0,x1-a)] = 0
            if added.any():
                # A protection conflict blocks the edit, not the independent
                # check for known source strokes left in a trial candidate.
                relocates = False
            else:
                mark['bbox'] = [a/w,b/h,c/w,d/h]
        bindings.append(TextBinding(mark['watermark_id'],(left,top,right,bottom),channel,strokes,relocates))
    return executed,bindings


def mask_coverage(mask, binding):
    left,top,right,bottom = binding.box
    return float(np.mean(mask[top:bottom,left:right][binding.strokes] > 0))


def retained_strokes(candidate, bindings, *, source):
    """Find substantially unchanged text shapes. Leave altered traces to visual review."""
    retained = []
    for binding in bindings:
        left,top,right,bottom = binding.box
        patch = candidate[top:bottom,left:right]
        same_pixels = np.all(source[top:bottom,left:right] == patch,axis=2)
        unchanged = binding.strokes & same_pixels
        # Check the neighboring pixels too: a flat fill in the original ink
        # color can match the stroke interiors even after the shape is gone.
        nearby = cv2.dilate(binding.strokes.astype(np.uint8),np.ones((3,3),dtype=np.uint8)).astype(bool)
        surroundings = nearby & ~binding.strokes
        unchanged_surroundings = surroundings & same_pixels
        fraction = float(np.mean(same_pixels[binding.strokes]))
        if (fraction >= .80 and surroundings.any()
                and np.mean(same_pixels[surroundings]) >= .80):
            retained.append(dict(binding.receipt(),retained_fraction=round(fraction,5)))
            continue
        # Whole-line averages can hide a short legible fragment at either end.
        width = max(12,round(.06*(right-left)))
        if width > right-left or unchanged.sum() < .045*binding.strokes.sum():
            continue
        kernel = np.ones(width,dtype=np.int32)
        stroke_counts = np.convolve(binding.strokes.sum(axis=0),kernel,mode='valid')
        retained_counts = np.convolve(unchanged.sum(axis=0),kernel,mode='valid')
        neighbor_counts = np.convolve(surroundings.sum(axis=0),kernel,mode='valid')
        retained_neighbors = np.convolve(unchanged_surroundings.sum(axis=0),kernel,mode='valid')
        strong = ((stroke_counts >= max(36,3*width)) & (retained_counts >= .70*stroke_counts)
                  & (neighbor_counts >= width) & (retained_neighbors >= .70*neighbor_counts))
        if strong.any():
            start = int(np.argmax(np.where(strong,retained_counts,0)))
            retained.append(dict(binding.receipt(),retained_fraction=round(fraction,5),
                                 unchanged_segment=[left+start,top,left+start+width,bottom]))
    return retained


def load_mask(path):
    with Image.open(path) as image:
        return np.array(image.convert('L'))


def telea_from_verified_mask(source, repair, bindings, destination, policy):
    """Try Telea on the same proven narrow mask, including small subject overlaps."""
    from mye_c_automation.candidate_quality import sha256 as file_sha256
    from .contracts import policy_options

    mask_path = repair['mask_path']
    if file_sha256(source) != repair['input_sha256'] or file_sha256(mask_path) != repair['mask_sha256']:
        raise ValueError('VERIFIED_TELEA_INPUT_CHANGED')
    mask = load_mask(mask_path)
    roi = cv2.boundingRect(mask)
    limits = policy_options(policy)
    ratio = np.count_nonzero(mask)/mask.size
    if (not bindings or any(mask_coverage(mask,b) < .82 for b in bindings)
            or not 0 < ratio <= limits['opencv_max_mask_area']
            or roi[2]*roi[3]/mask.size > limits['opencv_max_roi_area']):
        raise ValueError('VERIFIED_TELEA_MASK_UNSUITABLE')
    with Image.open(source) as image:
        rgba = np.array(image.convert('RGBA'))
    if rgba.shape[:2] != mask.shape:
        raise ValueError('VERIFIED_TELEA_MASK_UNSUITABLE')
    result = cv2.inpaint(rgba[:,:,:3].copy(),mask,limits['radius'],cv2.INPAINT_TELEA)
    selected = mask > 0
    rgba[selected,:3] = result[selected]
    out = destination/'repaired.png'
    Image.fromarray(rgba).save(out)
    return dict(algorithm='OPENCV_TELEA',input_path=str(source),input_sha256=repair['input_sha256'],
                output_path=str(out),output_sha256=file_sha256(out),mask_path=mask_path,
                mask_sha256=repair['mask_sha256'],mask_ratio=ratio,
                execution_observation=repair['execution_observation'])
