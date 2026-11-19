"""Same-job glyph consensus from independently reviewed source repairs."""
from dataclasses import dataclass
import json
from pathlib import Path
from tempfile import mkdtemp

import cv2
import numpy as np
from PIL import Image

from mye_c_automation.ai_judge.image_action_decision import mark_disposition, mark_owner, region
from mye_c_automation.image_repairs_v2 import (
    deterministic_quality, mask_for, pixels, protected_region_comparison, remove_text, sha,
)
from mye_c_automation.job_manager import atomic_json
from mye_c_automation.template_glyphs import _match_scores
from mye_c_automation.watermark_processing.contracts import policy_options


@dataclass(frozen=True)
class GlyphSample:
    digest: str
    owner: str
    polarity: int
    size: tuple
    box: tuple
    ink: np.ndarray


def _mark_box(mark):
    xy = np.asarray(region(mark))
    return (*xy.min(axis=0), *xy.max(axis=0))


def _eligible(mark):
    return (
        mark_disposition(mark) == 'REMOVABLE' and mark.get('content_type') == 'TEXT'
        and mark.get('kind') in {'STORE_WATERMARK', 'TEXT_WATERMARK'}
        and mark_owner(mark) in {'OWN_STORE', 'THIRD_PARTY_STORE'}
    )


def _response(rgb):
    grey = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
    return cv2.GaussianBlur(grey, (0, 0), 1.4) - grey


def samples_for_repair(digest, source, observation, repair, checked):
    """Extract ink present before but absent after, inside approved masks."""
    if not checked.get('ok') or not repair.get('mask_path'):
        return []
    if sha(source) != digest or sha(repair['output_path']) != repair['output_sha256'] or sha(repair['mask_path']) != repair['mask_sha256']:
        raise ValueError('CROSS_IMAGE_SAMPLE_CHANGED')
    if not deterministic_quality(source, repair['output_path'], repair['mask_path'])['ok']:
        return []
    before = _response(pixels(source))
    after = _response(pixels(repair['output_path']))
    with Image.open(repair['mask_path']) as photo:
        mask = np.array(photo.convert('L')) > 0
    height, width = before.shape
    samples = []
    for mark in observation['watermarks']:
        if not _eligible(mark):
            continue
        area = np.zeros_like(before, dtype=np.uint8)
        points = np.round(np.asarray(region(mark)) * [width-1,height-1]).astype(np.int32)
        cv2.fillPoly(area, [points], 1)
        allowed = (area > 0) & mask
        for polarity in (1, -1):
            observed = before * polarity
            ink = np.where(allowed & (observed >= 4),
                           np.minimum(observed, (before - after) * polarity), 0)
            ink[ink < 5] = 0
            ys, xs = np.where(ink > 0)
            if len(xs) < 40:
                continue
            left, top, right, bottom = xs.min(), ys.min(), xs.max()+1, ys.max()+1
            crop = ink[top:bottom,left:right]
            if crop.shape[1] < 2 * crop.shape[0] or crop.shape[0] < 5 or np.count_nonzero(crop) > .65 * crop.size:
                continue
            samples.append(GlyphSample(digest, mark_owner(mark), polarity, (width, height),
                                       (left/width,top/height,right/width,bottom/height), crop))
    return samples


def _hits(search, template, scales):
    """The runner-up must be spatially distinct from the best across all scales."""
    hits = []
    for scale_x, scale_y in scales:
        width = max(1, round(template.shape[1]*scale_x))
        height = max(1, round(template.shape[0]*scale_y))
        if width > search.shape[1] or height > search.shape[0] or width < 5 or height < 5:
            continue
        resized = cv2.resize(template, (width,height), interpolation=cv2.INTER_LINEAR)
        scores = _match_scores(search,resized)
        _, best, _, (x,y) = cv2.minMaxLoc(scores)
        if best < .60:
            continue
        hits.append((float(best),x,y,resized,scores))
    if not hits:
        return None
    best,x,y,ink,_ = max(hits, key=lambda h:h[0])
    cx,cy = x+ink.shape[1]/2,y+ink.shape[0]/2
    second = -1.0
    for _,_,_,template,scores in hits:
        off_x,off_y = round(cx-template.shape[1]/2),round(cy-template.shape[0]/2)
        residual = scores.copy()
        dx,dy = max(4,ink.shape[1]//12),max(4,ink.shape[0]//4)
        residual[max(0,off_y-dy):max(0,off_y+dy+1),max(0,off_x-dx):max(0,off_x+dx+1)] = -1
        second = max(second,float(residual.max()))
    if best-second < .09:
        return None
    return best,second,x,y,ink


def consensus_templates(samples):
    templates = []
    for index, first in enumerate(samples):
        for other in samples[index+1:]:
            if first.digest == other.digest or first.owner != other.owner or first.polarity != other.polarity:
                continue
            if abs(sum(first.box[1::2])-sum(other.box[1::2])) > .25:
                continue
            sx,sy = other.size[0]/first.size[0],other.size[1]/first.size[1]
            pad_y = max(10, int(max(first.ink.shape[0]*sy, other.ink.shape[0])*.55))
            pad_x = max(12, int(max(first.ink.shape[1]*sx, other.ink.shape[1])*.34))
            padded = np.pad(other.ink, ((pad_y,)*2,(pad_x,)*2))
            hit = _hits(padded,first.ink,[(sx*s,sy*s) for s in (.88,.94,1,1.06,1.12)])
            if hit is None:
                continue
            _,_,x,y,ink = hit
            aligned = padded[y:y+ink.shape[0],x:x+ink.shape[1]]
            shared = np.minimum(ink,aligned)
            shared[shared<5] = 0
            if np.count_nonzero(shared) < max(40,.45*np.count_nonzero(ink>5)):
                continue
            template = cv2.resize(shared,(first.ink.shape[1],first.ink.shape[0]))
            # Keep the shared strokes, without blank margins inherited from
            # one image's larger AI box or from unrelated changed pixels.
            ys,xs = np.where(template >= 5)
            template = template[max(0,ys.min()-2):ys.max()+3,max(0,xs.min()-2):xs.max()+3]
            templates.append((first,other.digest,template))
            if len(templates) == 24:
                return templates
    return templates


def match_mark(responses, mark, templates):
    if not _eligible(mark):
        return None
    height,width = next(iter(responses.values())).shape
    left,top,right,bottom = _mark_box(mark)
    x0,y0 = max(0,round((left-.07)*width)),max(0,round((top-.05)*height))
    x1,y1 = min(width,round((right+.07)*width)),min(height,round((bottom+.05)*height))
    best = None
    for sample,other,ink in templates:
        if sample.owner != mark_owner(mark) or sample.polarity not in responses:
            continue
        sx,sy = width/sample.size[0],height/sample.size[1]
        response = responses[sample.polarity][y0:y1,x0:x1]
        hit = _hits(response,ink,[(sx*s,sy*s) for s in (.88,.94,1,1.06,1.12)])
        if hit is None:
            continue
        score,second,x,y,ink = hit
        matched_box = [x0+x,y0+y,x0+x+ink.shape[1],y0+y+ink.shape[0]]
        if best is None or score > best[0]['score']:
            info = dict(references=[sample.digest,other],watermark_id=mark.get('watermark_id'),
                        bbox_pixels=matched_box,score=score,runner_up=second)
            best = info,ink
    if best is None:
        return None
    info,ink = best
    x0,y0,x1,y1 = info['bbox_pixels']
    mask = np.zeros((height,width),dtype=np.uint8)
    mask[y0:y1,x0:x1] = np.where(ink >= 5,255,0)
    return mask,info


def build_masks(image, observation, templates, digest):
    """Locate a supported instance. Leave any unmatched semantics with the caller."""
    data = _response(image)
    responses = {1:np.maximum(data,0),-1:np.maximum(-data,0)}
    eligible_templates = [row for row in templates if digest not in (row[0].digest,row[1])]
    mask = np.zeros(image.shape[:2],np.uint8)
    matches,unmatched = [],[]
    for mark in observation['watermarks']:
        match = match_mark(responses,mark,eligible_templates)
        if match is None:
            unmatched.append(mark)
            continue
        part,proof = match
        if np.any((mask > 0) & (part > 0)):
            raise ValueError('CROSS_IMAGE_CONFLICTING_MATCHES')
        mask |= part
        matches.append(proof)
    if not matches:
        raise ValueError('CROSS_IMAGE_NO_RELIABLE_MATCH')
    return mask,matches,unmatched


def try_repair(source, digest, observation, directory, templates, *, options, lama):
    if options['rights'] != 'OWNED_OR_LICENSED':
        raise ValueError('RIGHTS_NOT_AUTHORIZED')
    if sha(source) != digest:
        raise ValueError('ORIGINAL_CHANGED')
    if lama is None:
        raise ValueError('LAMA_UNAVAILABLE')
    directory = Path(directory)
    directory.mkdir(parents=True,exist_ok=True)
    image = pixels(source)
    height,width = image.shape[:2]
    mask,matches,unmatched = build_masks(image,observation,templates,digest)
    policy = policy_options(options.get('watermark_processing'))
    processing = options.get('watermark_processing') or {}
    overlap = processing.get('protection_overlap_trial',True)
    maximum = min(options['max_mask_area'],policy['max_mask_area'])
    d = policy['dilation']
    mask = cv2.dilate(mask,np.ones((2*d+1,2*d+1),np.uint8))
    protected = dict(observation,watermarks=[m for m in observation['watermarks'] if mark_disposition(m)!='REMOVABLE'])
    mask_for((width,height),protected,max_area=maximum,dilation=0,image=image,inherited_mask=mask,
             allow_protected_overlap=overlap)
    output = image.copy()
    combined = mask.copy()
    if any(mark_disposition(m)=='REMOVABLE' for m in unmatched):
        other_directory = Path(mkdtemp(prefix='other-overlays-',dir=directory))
        other = remove_text(source,dict(observation,watermarks=unmatched),other_directory,
                            rights=options['rights'],lama=lama,max_area=maximum,
                            processing_policy=options.get('watermark_processing'))
        with Image.open(other['mask_path']) as photo:
            other_mask = np.array(photo.convert('L')) > 0
        if np.any(other_mask & (mask>0)):
            raise ValueError('CROSS_IMAGE_OTHER_MASK_OVERLAP')
        combined[other_mask] = 255
        output[other_mask] = pixels(other['output_path'])[other_mask]
    _,ratio = mask_for((width,height),protected,max_area=maximum,dilation=0,image=image,
                       inherited_mask=combined,allow_protected_overlap=overlap)
    for hit in matches:
        left,top,right,bottom = hit['bbox_pixels']
        margin = max(policy['context_pixels'],d+1)
        x0,y0,x1,y1 = max(0,left-margin),max(0,top-margin),min(width,right+margin),min(height,bottom+margin)
        if (x1-x0)*(y1-y0) > policy['max_roi_area']*width*height:
            raise ValueError('ROI_AREA')
        selected = mask[y0:y1,x0:x1].copy()
        repaired = lama(image[y0:y1,x0:x1].copy(),selected.copy())
        if not isinstance(repaired,np.ndarray) or repaired.dtype!=np.uint8 or repaired.shape!=image[y0:y1,x0:x1].shape:
            raise ValueError('INVALID_INPAINT_OUTPUT')
        output[y0:y1,x0:x1][selected>0] = repaired[selected>0]
    path,mask_path = directory/'cross-image.png',directory/'cross-image-mask.png'
    with Image.open(source) as original:
        alpha = np.array(original.convert('RGBA').getchannel('A'))
    Image.fromarray(np.dstack((output,alpha))).save(path)
    Image.fromarray(combined).save(mask_path)
    if sha(source)!=digest:
        raise ValueError('ORIGINAL_CHANGED')
    proof_path = directory/'cross-image-proof.json'
    atomic_json(proof_path,dict(target_sha256=digest,matches=matches,mask_sha256=sha(mask_path)))
    return dict(algorithm='CROSS_IMAGE_LAMA',input_path=str(source),input_sha256=digest,
                output_path=str(path),output_sha256=sha(path),mask_path=str(mask_path),mask_sha256=sha(mask_path),
                execution_observation=observation,mask_ratio=ratio,protection_overlap_trial=overlap,
                protected_region_comparison=protected_region_comparison(source,path,observation,mask_path),
                cross_image_proof=dict(path=str(proof_path),sha256=sha(proof_path)))


def verify_proof(root, repair, observation, inventory, quality):
    root = Path(root).resolve()
    proof_ref = repair['cross_image_proof']
    pointer = Path(proof_ref['path']).resolve()
    if not pointer.is_relative_to(root) or sha(pointer) != proof_ref['sha256']:
        raise ValueError('CROSS_IMAGE_PROOF_CHANGED')
    proof = json.loads(pointer.read_text(encoding='utf-8'))
    target = repair['input_sha256']
    valid_marks = {mark['watermark_id'] for mark in observation['watermarks'] if _eligible(mark)}
    if (proof['target_sha256'] != target or proof['mask_sha256'] != repair['mask_sha256']
            or repair['execution_observation'] != observation or not proof['matches']):
        raise ValueError('CROSS_IMAGE_PROOF_UNBOUND')
    for match in proof['matches']:
        references = set(match['references'])
        if (len(references) != 2 or target in references or match['watermark_id'] not in valid_marks
                or not .60 <= match['score'] <= 1 or match['score']-match['runner_up'] < .09):
            raise ValueError('CROSS_IMAGE_PROOF_UNBOUND')
        for digest in references:
            source = Path(inventory['contents'][digest]['file']).resolve()
            approved = next((row for row in quality if row['source_sha256'] == digest and row.get('ok')
                             and row.get('route') in {'translucent','local'}),None)
            if not source.is_relative_to(root) or sha(source) != digest or approved is None:
                raise ValueError('CROSS_IMAGE_SAMPLE_CHANGED')
            evidence = approved['repair']
            for file_key,hash_key in (('output_path','output_sha256'),('mask_path','mask_sha256')):
                file = Path(evidence[file_key]).resolve()
                if not file.is_relative_to(root) or sha(file) != evidence[hash_key]:
                    raise ValueError('CROSS_IMAGE_SAMPLE_CHANGED')
