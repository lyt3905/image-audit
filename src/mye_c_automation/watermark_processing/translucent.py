"""Verify translucent lettering in source pixels and repair bounded strokes."""
import json
import os
import re
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from mye_c_automation.ai_judge.image_action_decision import mark_disposition, region
from mye_c_automation.candidate_quality import sha256
from mye_c_automation.job_manager import atomic_json

ALGORITHM = 'TRANSLUCENT_BACKGROUND_CORRECTION'


def select_target(observation):
    hint = observation.get('translucent_text')
    if hint is None:
        return None
    marks = [m for m in observation['watermarks'] if mark_disposition(m) == 'REMOVABLE']
    if (len(marks) != 1 or marks[0].get('watermark_id') != hint['watermark_id']
            or marks[0].get('content_type') != 'TEXT' or 'bbox' not in marks[0]):
        raise ValueError('TRANSLUCENT_TARGET_UNSUPPORTED')
    if not any(p['kind'] == 'PRODUCT_FOREGROUND' for p in observation['preserve_regions']):
        raise ValueError('TRANSLUCENT_FOREGROUND_UNBOUND')
    text = hint['text']
    if not re.fullmatch(r"[A-Za-z0-9 .&'_-]{3,64}", text) or len(text.strip()) < 3:
        raise ValueError('TRANSLUCENT_TEXT_UNSUPPORTED')
    return marks[0], text


def geometry(observation, shape, mark):
    h, w = shape
    protection = np.zeros(shape, np.uint8)
    foreground = np.zeros(shape, np.uint8)

    def fill(mask, annotation):
        points = np.array([(min(w-1, int(x*w)), min(h-1, int(y*h)))
                           for x,y in region(annotation)], np.int32)
        cv2.fillPoly(mask, [points], 1)

    for annotation in observation['preserve_regions']:
        fill(protection, annotation)
        if annotation['kind'] == 'PRODUCT_FOREGROUND':
            fill(foreground, annotation)
    for other in observation['watermarks']:
        if mark_disposition(other) != 'REMOVABLE':
            fill(protection, other)
    left, top, right, bottom = mark['bbox']
    bounds = (int(left*w), int(top*h), min(w, int(np.ceil(right*w))), min(h, int(np.ceil(bottom*h))))
    x0,y0,x1,y1 = bounds
    if not foreground[y0:y1,x0:x1].any():
        raise ValueError('TRANSLUCENT_FOREGROUND_DOES_NOT_INTERSECT')
    # Preserve additional pixels beside the marked silhouette.
    protection = cv2.dilate(protection, np.ones((5, 5), np.uint8))
    return bounds, protection.astype(bool)


def search_bounds(bounds, shape):
    """Limit pixel-confirmed extension to a fraction of the planned line height."""
    x0, y0, x1, y1 = bounds
    height, width = shape
    line_height = y1-y0
    horizontal = min(64, round(.65*line_height))
    vertical = min(20, round(.18*line_height))
    return (max(0,x0-horizontal), max(0,y0-vertical),
            min(width,x1+horizontal), min(height,y1+vertical))


def glyph_tiles(text):
    fonts = Path(os.environ.get('WINDIR', 'C:/Windows'))/'Fonts'
    names = ('calibriz.ttf', 'ariali.ttf', 'arialbi.ttf', 'calibrii.ttf', 'segoeuii.ttf',
             'segoeuiz.ttf', 'corbelz.ttf', 'trebucbi.ttf', 'verdanai.ttf')
    available = [(name, ImageFont.truetype(str(fonts/name), 144)) for name in names
                 if (fonts/name).is_file()]
    available.append(('Pillow-default', ImageFont.load_default(size=144)))
    for name, face in available:
        x0, y0, x1, y1 = face.getbbox(text)
        tile = Image.new('L', (x1-x0+4,y1-y0+4))
        ImageDraw.Draw(tile).text((2-x0,2-y0), text, font=face, fill=255)
        if tile.getbbox():
            yield name, np.asarray(tile.crop(tile.getbbox()), np.float32)/255


def fit_glyphs(text, difference, sampling, box):
    """Fit one line on visible background and test on withheld columns."""
    h,w = difference.shape
    x0,y0,x1,y1 = box
    width,height = x1-x0,y1-y0
    if not 80 <= width <= 1600 or not 14 <= height <= 180 or width < 3*height:
        raise ValueError('TRANSLUCENT_GEOMETRY_UNSUPPORTED')
    columns = np.arange(w)
    held = sampling & ((columns // max(8,width//19)) % 4 == 2)
    train = sampling & ~held
    if train.sum() < 300 or held.sum() < 100:
        raise ValueError('TRANSLUCENT_BACKGROUND_SAMPLES_INSUFFICIENT')

    def render(tile, params):
        x,y,tw,th = params
        mask = np.zeros((h,w),np.float32)
        mask[y:y+th,x:x+tw] = cv2.resize(tile,(tw,th),interpolation=cv2.INTER_AREA)
        return mask

    def evaluate(mask, area):
        glyph = mask[area]
        values = difference[area]
        power = float(glyph @ glyph)
        if power < 12:
            return -1., 0., 0.
        amplitude = float((glyph @ values)/power)
        residual = values - amplitude*glyph
        # Improvement against the hypothesis that there is no dark lettering.
        improvement = float(1-(residual @ residual)/max(1.,float(values @ values)))
        return improvement, amplitude, power

    best = None
    def test(name, tile, params):
        nonlocal best
        x,y,tw,th = params
        if x<0 or y<0 or tw<1 or th<1 or x+tw>w or y+th>h:
            return
        score, amplitude, _ = evaluate(render(tile,params),train)
        if best is None or score>best[0]:
            best = score, amplitude, name, tile, params

    for name,tile in glyph_tiles(text):
        for stretch in (.95,.98,1.,1.025,1.05,1.075):
            tw = round(width*stretch)
            for scale in (.72,.87,1.,1.12,1.2):
                th = round(height*scale)
                for x in {x0-round(.08*height),x0,x0+(width-tw)//2}:
                    for y in {y0-round(.08*height),y0,y0+(height-th)//2}:
                        test(name,tile,(x,y,tw,th))
    if best is None:
        raise ValueError('TRANSLUCENT_GLYPH_FIT_UNRELIABLE')
    for step in (5,3,2,1,1):
        _,_,name,tile,params = best
        for index in range(4):
            for sign in (-1,1):
                trial=list(params)
                trial[index]+=step*sign
                test(name,tile,trial)
    fit, amplitude, name, tile, params = best
    glyph = render(tile,params)
    validation, held_amplitude, _ = evaluate(glyph,held)
    if (fit<.32 or validation<.24 or not 5<=amplitude<=42
            or not .65<=held_amplitude/amplitude<=1.35):
        raise ValueError('TRANSLUCENT_GLYPH_FIT_UNRELIABLE')
    return glyph, amplitude, dict(font=name, glyph_bounds=list(params),
                                  fit=fit, held_out_fit=validation,
                                  darkening=amplitude, held_out_darkening=held_amplitude)


def pixel_geometry(original, observation, mark):
    """Resolve the text line and foreground from source pixels within bounded hints."""
    gray = original[:,:,:3].astype(np.float32).mean(axis=2)
    planned, _ = geometry(observation,gray.shape,mark)
    x0,y0,x1,y1 = planned
    height,width=gray.shape
    step=max(16,round(.08*height))
    center=round(((y0+y1)/2)/step)*step
    top,bottom=max(0,center-step),min(height,center+step)
    # Use an image-relative grid to avoid anchoring the search to box jitter.
    step_x=max(16,round(.08*width))
    left=max(0,(x0//step_x-1)*step_x)
    right=min(width,((x1+step_x-1)//step_x+1)*step_x)
    area=(left,top,right,bottom)
    band=gray[top:bottom,left:right]
    if not band.size:
        raise ValueError('TRANSLUCENT_BACKGROUND_SAMPLES_INSUFFICIENT')
    counts=np.bincount(np.rint(band).astype(np.uint8).ravel(),minlength=256)
    reference=float(np.argmax(np.convolve(counts,np.ones(7),mode='same')))
    near=abs(band-reference)<=6
    if near.mean()<.25:
        raise ValueError('TRANSLUCENT_BACKGROUND_NOT_STABLE')
    reference=float(np.median(band[near]))
    ink=reference-band
    screen=(ink>=5)&(ink<=42)
    if original.shape[2]==4:
        screen &= original[top:bottom,left:right,3]==255
    # Locate the reliable line ends on the quiet left/right portions. Interior
    # shadows must not determine the y-range if both ends supply evidence.
    strip=max(12,round((x1-x0)*.11))
    edge_screen=screen.copy()
    edge_screen[:,strip:-strip]=False
    if strip*2<screen.shape[1] and edge_screen.sum()>=200:
        screen=edge_screen
    yy,xx=np.where(screen)
    if len(xx)<200:
        raise ValueError('TRANSLUCENT_GLYPH_FIT_UNRELIABLE')
    x_low,x_high=int(xx.min()),int(xx.max())+1
    y_low,y_high=int(np.percentile(yy,.5)),int(np.percentile(yy,99.5))+1
    detected=(left+x_low,top+y_low,left+x_high,top+y_high)
    if detected[2]-detected[0] < .82*(x1-x0):
        raise ValueError('TRANSLUCENT_LINE_UNBOUND')
    if not (y0 < detected[3] and detected[1] < y1
            and x0 < detected[2] and detected[0] < x1):
        raise ValueError('TRANSLUCENT_LINE_UNBOUND')
    return detected,reference,area


def pixel_protection(cut,reference,model_protection,window,shape,observation):
    smooth = cv2.GaussianBlur(cut,(0,0),.8)
    gx=cv2.Sobel(smooth,cv2.CV_32F,1,0)
    gy=cv2.Sobel(smooth,cv2.CV_32F,0,1)
    edge=cv2.dilate((np.hypot(gx,gy)>110).astype(np.uint8),np.ones((3,3),np.uint8))>0
    structure = (cut>reference+13) | edge | (cut<reference-45)
    structure = cv2.morphologyEx(structure.astype(np.uint8),cv2.MORPH_CLOSE,np.ones((5,5),np.uint8))
    n,labels,stats,_ = cv2.connectedComponentsWithStats(structure,8)
    authoritative = model_protection[window]
    members = set(labels[authoritative & (labels>0)])
    components = [i for i in members if stats[i,cv2.CC_STAT_AREA]>=20]
    if not components:
        raise ValueError('TRANSLUCENT_FOREGROUND_PIXEL_UNVERIFIED')
    # Once the model hint is supported, conservatively exclude every sizable
    # textured component in the same band. This includes any omitted parts.
    structure = np.isin(labels,[i for i in range(1,n) if stats[i,cv2.CC_STAT_AREA]>=20])
    structure = cv2.dilate(structure.astype(np.uint8),np.ones((5,5),np.uint8))>0
    # Non-foreground protection remains exact. Shape validation cannot
    # weaken explicit print, logo, or retained text protections.
    hard = np.zeros(shape,np.uint8)
    H,W=shape
    explicit = [p for p in observation['preserve_regions'] if p['kind']!='PRODUCT_FOREGROUND']
    for p in explicit+[p for p in observation['watermarks'] if mark_disposition(p)!='REMOVABLE']:
        cv2.fillPoly(hard,[np.array([(min(W-1,int(x*W)),min(H-1,int(y*H))) for x,y in region(p)],np.int32)],1)
    hard=cv2.dilate(hard,np.ones((5,5),np.uint8))>0
    return structure,hard,np.hypot(gx,gy)


def try_repair(source, observation, destination, *, max_mask_area, lama=None):
    selected = select_target(observation)
    if selected is None:
        return None
    mark, text = selected
    source = Path(source)
    digest = sha256(source)
    if digest != observation['image_sha256']:
        raise ValueError('TRANSLUCENT_SOURCE_CHANGED')
    with Image.open(source) as image:
        alpha = 'A' in image.getbands() or 'transparency' in image.info
        original = np.array(image.convert('RGBA' if alpha else 'RGB'))
    gray = original[:,:,:3].astype(np.float32).mean(axis=2)
    bounds, model_protection = geometry(observation,gray.shape,mark)
    line,reference,area = pixel_geometry(original,observation,mark)
    x0,y0,x1,y1=line
    sx0,sy0,sx1,sy1=area
    # Anchor all resampling to the verified line, independent of model jitter.
    pad=max(12,(y1-y0)//2)
    left,top=max(0,x0-pad),max(0,y0-pad)
    right,bottom=min(gray.shape[1],x1+pad),min(gray.shape[0],y1+pad)
    window=np.s_[top:bottom,left:right]
    cut=gray[window]
    alpha_safe = original[window][:,:,3]==255 if alpha else np.ones(cut.shape,bool)
    target=np.zeros(cut.shape,bool)
    target[y0-top:y1-top,x0-left:x1-left]=True

    # Bright / strongly textured connected components are foreground. Require
    # evidence from the supplied foreground hint before growing an exclusion.
    structure,hard,gradient=pixel_protection(cut,reference,model_protection,window,gray.shape,observation)
    excluded = structure | hard[window] | ~alpha_safe
    scale=max(7,round((y1-y0)*.48)) | 1
    kernel=cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(scale,scale))
    estimated=cv2.GaussianBlur(cv2.morphologyEx(cut,cv2.MORPH_CLOSE,kernel),(0,0),max(1.,scale/8.))
    difference=np.clip(estimated-cut,0,45)
    free=(~excluded & target & (abs(estimated-reference)<=13)
          & (cut>=reference-48) & (cut<=reference+13))
    glyph, amplitude, fit = fit_glyphs(text,difference,free,(x0-left,y0-top,x1-left,y1-top))
    dilation = max(3,min(11,round((y1-y0)*.12))) | 1
    envelope = cv2.dilate((glyph>.025).astype(np.uint8),
                          cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(dilation,dilation)))>0
    distance = cv2.distanceTransform((~excluded).astype(np.uint8),cv2.DIST_L2,5)
    weight = np.clip((cv2.GaussianBlur(difference,(0,0),.45)-.9)/1.2,0,1)
    correction = np.minimum(difference,1.3*amplitude)*weight*np.clip((distance-.5)/4.,0,1)
    correction[~(envelope & free)] = 0
    repaired = original.copy()
    repaired[window][:,:,:3] = np.clip(np.rint(original[window][:,:,:3]+correction[:,:,None]),0,255)
    base = repaired.copy()
    # Touch only dark residual pixels aligned to the verified glyph. The
    # second stage keeps hard protection and measured strong edges exact.
    supplement = np.zeros(cut.shape,bool)
    if lama is not None:
        corrected = base[window][:,:,:3].astype(np.float32).mean(axis=2)
        residual = np.clip(estimated-corrected,0,45)
        low_gradient = ~cv2.dilate((gradient>100).astype(np.uint8),np.ones((3,3),np.uint8)).astype(bool)
        eligible = ((glyph>.45) & (residual>=5) & low_gradient & target
                    & ~structure & ~hard[window] & alpha_safe & (cut<240) & (cut>=reference-48))
        budget = min(int(.01*gray.size), int(max_mask_area*gray.size)-int(np.any(base!=original,axis=2).sum()))
        if budget>0 and eligible.any():
            indices = np.flatnonzero(eligible)
            score = (residual*(.55+.45*glyph)).ravel()[indices]
            order = np.argsort(-score,kind='stable')[:budget]
            supplement.ravel()[indices[order]]=True
            count,labels,stats,_ = cv2.connectedComponentsWithStats(supplement.astype(np.uint8),8)
            supplement=np.isin(labels,[i for i in range(1,count) if stats[i,cv2.CC_STAT_AREA]>=6])
        if supplement.any():
            patches=lama(base[window][:,:,:3].copy(),supplement.astype(np.uint8)*255)
            if patches.shape!=base[window][:,:,:3].shape or patches.dtype!=np.uint8:
                raise ValueError('TRANSLUCENT_INVALID_SUPPLEMENT')
            repaired[window][:,:,:3][supplement]=patches[supplement]
    mask = np.any(repaired!=original,axis=2)
    if not mask.any() or mask.mean()>max_mask_area or (mask & hard).any():
        raise ValueError('TRANSLUCENT_UNSAFE_MASK')
    directory = Path(destination)
    directory.mkdir(parents=True,exist_ok=True)
    output, mask_path = directory/'translucent-repaired.png',directory/'translucent-mask.png'
    if output.resolve()==source.resolve() or mask_path.resolve()==source.resolve():
        raise ValueError('ORIGINAL_OVERWRITE_FORBIDDEN')
    Image.fromarray(repaired).save(output)
    Image.fromarray(mask.astype(np.uint8)*255).save(mask_path)
    from mye_c_automation.image_repairs_v2 import protected_region_comparison
    comparison = protected_region_comparison(source,output,observation,mask_path)
    result = dict(algorithm=ALGORITHM,input_path=str(source),input_sha256=digest,
                  output_path=str(output),output_sha256=sha256(output),
                  mask_path=str(mask_path),mask_sha256=sha256(mask_path),
                  protection_overlap_trial=True,protected_region_comparison=comparison)
    # Receipts and all intermediate files are bound by the plan compiler.
    def save_pixels(filename, vals):
        path=directory/filename
        Image.fromarray(vals).save(path)
        return dict(path=str(path),sha256=sha256(path))
    if supplement.any():
        full=np.zeros(gray.shape,np.uint8)
        full[window]=supplement.astype(np.uint8)*255
        result['background_candidate']=save_pixels('translucent-background.png',base)
        result['lama_mask']=save_pixels('translucent-lama-mask.png',full)
    receipt = dict(**fit, source_sha256=digest, candidate_sha256=result['output_sha256'],
                   mask_sha256=result['mask_sha256'], changed_pixels=int(mask.sum()),
                   scope='BACKGROUND_AND_LAMA' if supplement.any() else 'BACKGROUND_ONLY',
                   lama_pixels=int(supplement.sum()), watermark_id=mark['watermark_id'],
                   geometry_version=2,
                   pixel_verified_bounds=list(line),
                   planned_bounds=list(bounds), search_bounds=[sx0,sy0,sx1,sy1],
                   crop_bounds=[left,top,right,bottom],
                   corrected_outside_planned_bounds=int(mask.sum()-mask[bounds[1]:bounds[3],bounds[0]:bounds[2]].sum()))
    atomic_json(directory/'translucent-route.json',receipt)
    result['pixel_geometry_receipt'] = dict(path=str(directory/'translucent-route.json'),
                                            sha256=sha256(directory/'translucent-route.json'))
    return result


def verify_protection(source, candidate, mask_path, observation, repair=None):
    mark, _ = select_target(observation)
    with Image.open(source) as original, Image.open(candidate) as repaired, Image.open(mask_path) as mask:
        before,after=np.asarray(original.convert('RGBA')),np.asarray(repaired.convert('RGBA'))
        changed=np.any(before!=after,axis=2)
        bounds, protected = geometry(observation,changed.shape,mark)
        x0,y0,x1,y1=search_bounds(bounds,changed.shape)
        if repair is None:
            receipt_path=Path(candidate).parent/'translucent-route.json'
            if receipt_path.is_file():
                receipt=json.loads(receipt_path.read_text(encoding='utf-8'))
                if 'pixel_verified_bounds' in receipt:
                    if receipt['lama_pixels']:
                        raise ValueError('TRANSLUCENT_SUPPLEMENT_UNBOUND')
                    repair={'pixel_geometry_receipt':{'path':str(receipt_path),'sha256':sha256(receipt_path)}}
        if repair and repair.get('pixel_geometry_receipt'):
            def bound(ref):
                path=Path(ref['path']).resolve()
                if path.parent!=Path(candidate).resolve().parent or sha256(path)!=ref['sha256']:
                    raise ValueError('TRANSLUCENT_PROOF_CHANGED')
                return path
            receipt=json.loads(bound(repair['pixel_geometry_receipt']).read_text(encoding='utf-8'))
            verified,reference,_=pixel_geometry(before,observation,mark)
            if (verified!=tuple(receipt['pixel_verified_bounds']) or receipt['source_sha256']!=sha256(source)
                    or receipt['candidate_sha256']!=sha256(candidate) or receipt['mask_sha256']!=sha256(mask_path)):
                raise ValueError('TRANSLUCENT_PROOF_UNBOUND')
            x0,y0,x1,y1=verified
            h,w=changed.shape
            pad=max(12,(y1-y0)//2)
            window=np.s_[max(0,y0-pad):min(h,y1+pad),max(0,x0-pad):min(w,x1+pad)]
            cut=before[window][:,:,:3].astype(np.float32).mean(axis=2)
            structure,protected,gradient=pixel_protection(cut,reference,protected,window,changed.shape,observation)
            bound_mask=repair.get('lama_mask')
            if receipt['lama_pixels'] and (not bound_mask or not repair.get('background_candidate')):
                raise ValueError('TRANSLUCENT_SUPPLEMENT_UNBOUND')
            if bound_mask:
                with Image.open(bound(bound_mask)) as local_mask, Image.open(bound(repair['background_candidate'])) as background:
                    local=np.asarray(local_mask)>0
                    stage=np.asarray(background.convert('RGBA'))
                    base_changed=np.any(before!=stage,axis=2)
                    local_edges=cv2.dilate((gradient>100).astype(np.uint8),np.ones((3,3),np.uint8))>0
                    if (local[y0:y1,x0:x1].sum()!=local.sum()
                            or base_changed[y0:y1,x0:x1].sum()!=base_changed.sum()
                            or not np.array_equal(before[:,:,3],stage[:,:,3])
                            or (local&protected).any()
                            or local.sum()!=receipt['lama_pixels'] or local.sum()>int(.01*changed.size)
                            or not np.array_equal(after[~local],stage[~local])
                            or (local[window]&local_edges).any()
                            or (receipt.get('geometry_version')==2 and (local[window]&structure).any())
                            or (base_changed[window]&structure).any() or (base_changed&protected).any()):
                        raise ValueError('TRANSLUCENT_SUPPLEMENT_SCOPE')
            elif (changed[window]&structure).any():
                raise ValueError('TRANSLUCENT_FOREGROUND_CHANGED')
        if (not np.array_equal(before[:,:,3],after[:,:,3])
                or not np.array_equal(changed,np.asarray(mask)>0) or (protected&changed).any()
                or changed[y0:y1,x0:x1].sum()!=changed.sum()):
            raise ValueError('TRANSLUCENT_PROTECTION_CHANGED')
