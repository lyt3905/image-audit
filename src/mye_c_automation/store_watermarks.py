"""Candidate-only reading and a bounded second pass for approved shop watermarks."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from time import perf_counter
import json

import cv2
import numpy as np
from PIL import Image

from .global_styles import BLIND_PROTOCOL, LEGACY_BLIND_PROTOCOL, _BACKGROUND_REPAIRS, digest, reading_target, stroke_mask
from .job_manager import atomic_json
from .shop_lettering import CT_RED_FOOTER


def initial_repair(rgb, mark):
    """Prefer a locally proven background; use stroke inpainting on textured photos."""
    if (mark.get('reference') or {}).get('manual_strokes'):
        from .manual_strokes import repair as repair_strokes
        return 'MANUAL_STROKES', *repair_strokes(rgb, mark)
    if (mark.get('reference') or {}).get('locator')=='shop-lettering/v1' and mark['watermark_id'].startswith('LIBRARY_GS_222-purple_'):
        methods=('PURPLE_TAG_STROKES',)
    elif (mark.get('reference') or {}).get('locator')=='shop-lettering/v1' and mark['watermark_id'].startswith('LIBRARY_GS_tomeka-store_'):
        methods=('TOMEKA_FOOTER_STROKES','OUTLINED_TEXT','LIGHT_EDGE_TEXT','GLYPHS')
    elif (mark.get('reference') or {}).get('locator')=='222-diagonal-stencil/v1' or mark['watermark_id'].startswith('LIBRARY_GS_gcc-diagonal_'):
        methods = ('GLYPHS',)
    else:
        methods = ('FLAT_BANNER', 'RED_ON_NEUTRAL', 'SAY_WHITE_BACKGROUND',
                   'FLAT_SAMPLE', 'TEMPLATE_STROKES', 'UNIFORM_LABEL', 'GLYPHS', 'OUTLINED_TEXT',
                   'LIGHT_EDGE_TEXT')
    if (mark.get('reference') or {}).get('locator')=='shop-lettering/v1' and mark['watermark_id'].startswith('LIBRARY_GS_mr-tan_'):
        methods=('MR_BLUE_HEADER',)+methods
    if (mark.get('reference') or {}).get('locator')==CT_RED_FOOTER:
        methods=('CT_RED_FOOTER',)+methods
    if mark['watermark_id'].startswith('LIBRARY_GS_found-') and (mark.get('reference') or {}).get('path'):
        methods=('ISOLATED_COLOR_OVERLAY',)+methods
    if mark['watermark_id'].startswith('LIBRARY_GS_dp-red-outline_') and (mark.get('reference') or {}).get('path'):
        methods=('ISOLATED_COLOR_OVERLAY','DP_OUTLINE_ON_TEXTURE')
    if mark['watermark_id'].startswith('LIBRARY_GS_dp-white_') and (mark.get('reference') or {}).get('path'):
        methods=('DP_WHITE_LETTERS',)+methods
    if mark['watermark_id'].startswith('LIBRARY_GS_soda-small-badge_'):
        methods=('SODA_BADGE',)
    for method in methods:
        if method == 'GLYPHS':
            try:
                mask = stroke_mask(rgb, mark)
            except ValueError:
                continue
            return method, mask, cv2.inpaint(rgb, mask, 3, cv2.INPAINT_TELEA)
        if method == 'TEMPLATE_STROKES':
            from .shop_template import stencil
            result = stencil(rgb, mark) if mark.get('reference') else None
        else:
            result = _BACKGROUND_REPAIRS[method](rgb, mark)
        if result is not None:
            return method, *result
    raise ValueError('WATERMARK_INK_UNPROVEN')


def residual_repair(rgb, mark):
    if (mark.get('reference') or {}).get('manual_strokes'):
        from .manual_strokes import repair as repair_strokes
        return repair_strokes(rgb, mark, retry=True)
    if mark['watermark_id'].startswith('LIBRARY_GS_gcc-diagonal_'):
        mask = stroke_mask(rgb, mark)
    else:
        _, mask, _ = initial_repair(rgb, mark)
    height, width = mask.shape
    l, t, r, b = [round(value * n) for value, n in zip(mark['bbox'], (width,height,width,height))]
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    mask[t:b, l:r] = cv2.dilate(mask[t:b, l:r], kernel)
    return mask, cv2.inpaint(rgb, mask, 5, cv2.INPAINT_NS)


def candidate_crop(photo, bbox):
    l,t,r,b = [round(n*v) for n,v in zip(photo.size*2, bbox)]
    margin = max(3, round((b-t)*.12))
    return photo.crop((max(0,l-margin),max(0,t-margin),min(photo.width,r+margin),
                       min(photo.height,b+margin))).convert('RGB')


def blind_read(candidate, marks, indices, folder, judge, pid):
    folder.mkdir(parents=True, exist_ok=True)
    readings = {}
    packets = []
    with Image.open(candidate) as photo:
        for start in range(0, len(indices), 4):
            batch = indices[start:start+4]
            crops = []
            for number, index in enumerate(batch, 1):
                path = folder/f'crop-{index}.png'
                candidate_crop(photo,marks[index]['bbox']).save(path)
                crops.append(dict(path=str(path),image_id=f'CROP_{number}',sha256=digest(path)))
            item = dict(id='BLIND_'+digest(candidate)[:16], local=str(candidate),
                        sha256=digest(candidate), extra_images=crops)
            item['reading_targets']=[marks[i].get('reading_target','diagonal_down') for i in batch]
            response = judge.request_vision_phase('blind_read',item,{'pid':pid})
            rows = response['result']['readings']
            if [row['position'] for row in rows] != list(range(1,len(batch)+1)):
                raise ValueError('BLIND_READ_POSITIONS_UNBOUND')
            readings.update(zip(batch,rows))
            packets.append(dict(indices=batch, crops=[v['sha256'] for v in crops],response=response))
    atomic_json(folder/'readings.json', dict(candidate_sha256=digest(candidate),packets=packets))
    return readings


def verify_readings(candidate, receipt):
    """Bind each approved position to the pixels read without the original image."""
    from .ai_judge.staged_vision import fingerprint, validate_phase
    folder = Path(candidate).parent
    records = receipt['positions']
    initial = [i for i,r in enumerate(records) if r.get('first_read') is not None]
    if any(r.get('ok') or r.get('retried') or r.get('final_read') for r in records if r.get('first_read') is None):
        raise ValueError('BLIND_RESULT_WITHOUT_READING')
    retry = [i for i in initial if records[i]['first_read']['status']=='READABLE']
    if receipt.get('protocol')==BLIND_PROTOCOL:
        if any(records[i].get('retried') and i not in retry for i in initial):
            raise ValueError('BLIND_RETRY_OUTSIDE_READABLE_POSITIONS')
        retry = [i for i in retry if records[i].get('retried')]
    with Image.open(candidate) as photo:
        final = np.asarray(photo.convert('RGB'))
    for phase, indices in [('initial', initial), ('residual-retry',retry)]:
        if not indices:
            continue
        directory = folder/phase
        evidence = json.loads((directory/'readings.json').read_bytes())
        snapshot = directory/'candidate.png'
        if digest(snapshot)!=evidence['candidate_sha256']:
            raise ValueError('GCC_BLIND_CANDIDATE_CHANGED')
        with Image.open(snapshot) as photo:
            pixels = np.asarray(photo.convert('RGB'))
        if pixels.shape!=final.shape:
            raise ValueError('GCC_BLIND_CANDIDATE_CHANGED')
        seen = []
        for packet in evidence['packets']:
            response = packet['response']
            if response['phase']!='blind_read' or response['source_sha256']!=evidence['candidate_sha256']:
                raise ValueError('GCC_BLIND_REVIEW_UNBOUND')
            if receipt.get('protocol')==BLIND_PROTOCOL:
                targets=[records[i]['reading_target'] for i in packet['indices']]
                payload=dict(context={},crop_count=len(targets),reading_targets=targets)
                if response.get('payload_sha256')!=fingerprint(payload):
                    raise ValueError('BLIND_TARGET_CONTEXT_CHANGED')
            rows = validate_phase('blind_read',response['result'])['readings']
            if [r['position'] for r in rows]!=list(range(1,len(packet['indices'])+1)):
                raise ValueError('BLIND_READ_POSITIONS_UNBOUND')
            for i, row, crop_sha in zip(packet['indices'],rows,packet['crops'],strict=True):
                seen.append(i)
                record = records[i]
                expected = record['first_read'] if phase=='initial' else record['final_read']
                if expected!=row or digest(directory/f'crop-{i}.png')!=crop_sha:
                    raise ValueError('GCC_BLIND_REVIEW_UNBOUND')
                if receipt.get('protocol')==BLIND_PROTOCOL:
                    with Image.open(directory/f'crop-{i}.png') as actual:
                        expected_crop=candidate_crop(Image.fromarray(pixels),record['bbox'])
                        if not np.array_equal(np.asarray(actual.convert('RGB')),np.asarray(expected_crop)):
                            raise ValueError('BLIND_CROP_GEOMETRY_CHANGED')
                if phase=='initial' and i in retry:
                    continue
                if record['final_read']!=row or record['ok']!=(row['status']=='UNREADABLE'):
                    raise ValueError('GCC_BLIND_RESULT_CHANGED')
                if record['ok']:
                    height,width=final.shape[:2]
                    l,t,r,b=[round(n*v) for n,v in zip((width,height,width,height),record['bbox'])]
                    if not np.array_equal(pixels[t:b,l:r],final[t:b,l:r]):
                        raise ValueError('GCC_BLIND_TARGET_CHANGED')
        if seen!=indices:
            raise ValueError('BLIND_READ_POSITIONS_UNBOUND')


def reuse_parent_pixels(record, directory, image, original, marks, edits):
    """Accept parent bytes only if the production algorithm independently reproduced every edit."""
    def checked(path, expected):
        location = Path(path).resolve()
        if not location.is_relative_to(directory.resolve()):
            raise ValueError('LOCAL_CANDIDATE_EVIDENCE_CHANGED')
        content = location.read_bytes()
        if sha256(content).hexdigest() != expected:
            raise ValueError('LOCAL_CANDIDATE_EVIDENCE_CHANGED')
        return content

    pixels = checked(record['candidate_path'], record['final_sha256'])
    with Image.open(BytesIO(pixels)) as photo:
        local = np.asarray(photo.convert('RGBA'))
    with Image.open(image) as photo:
        formal = np.asarray(photo.convert('RGBA'))
    with Image.open(BytesIO(checked(record['mask_path'],record['mask_sha256']))) as mask_image:
        union = np.asarray(mask_image)
    if local.shape != original.shape or union.shape != original.shape[:2]:
        raise ValueError('LOCAL_CANDIDATE_EVIDENCE_CHANGED')
    observed = np.zeros_like(union)
    local_positions = {}
    for position in record['positions']:
        if not position.get('applied'):
            continue
        hit = record['matches'][position['match_index']]
        if (position['id'] != 'LIBRARY_'+hit['sample_id'] or position['bbox'] != hit['bbox']
                or position['id'] in local_positions):
            raise ValueError('LOCAL_CANDIDATE_EVIDENCE_CHANGED')
        with Image.open(BytesIO(checked(position['mask_path'], position['mask_sha256']))) as mask_image:
            mask = np.array(mask_image)
        if mask.shape != observed.shape or np.any(mask & observed):
            raise ValueError('LOCAL_CANDIDATE_EVIDENCE_CHANGED')
        observed |= mask
        local_positions[position['id']] = position['bbox'],mask
    if (not np.array_equal(union,observed) or np.any(local[union==0] != original[union==0])
            or not np.array_equal(local[:,:,3], original[:,:,3])):
        raise ValueError('LOCAL_CANDIDATE_EVIDENCE_CHANGED')
    if len(edits) != len(local_positions) or not np.array_equal(formal,local):
        return False
    for index,(area,mask,_) in edits.items():
        pair = local_positions.get(marks[index]['watermark_id'])
        if not pair or pair[0] != marks[index]['bbox']:
            return False
        if not np.array_equal(mask, pair[1][area]) or np.count_nonzero(mask) != np.count_nonzero(pair[1]):
            return False
    Path(image).write_bytes(pixels)
    return True


def repair(source, marks, dest, inspector, product, observation, max_area, *, protocol=BLIND_PROTOCOL,
           aligned_logos=None, refine_residuals=True, parent_candidate=None, local_replay=None):
    marks = [dict(mark,reading_target=mark.get('reading_target') or
                  reading_target(mark['watermark_id'].removeprefix('LIBRARY_GS_').rsplit('_',1)[0],
                                 mark.get('content_type','TEXT'))) for mark in marks]
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    started = perf_counter()
    source_sha256 = digest(source)
    with Image.open(source) as photo:
        original = np.asarray(photo.convert('RGBA'))
    rgb = original[:,:,:3].copy()
    edits = {}
    sizes = {}
    residual_regions = {}
    records = [dict(id=m['watermark_id'],bbox=m['bbox'],ok=False,method='GLYPHS') for m in marks]
    audit = dict(product_id=product['id'],source_sha256=source_sha256,
                 image_size=[rgb.shape[1],rgb.shape[0]],positions=records,events=[])

    def log(stage, status, **fields):
        event = dict(stage=stage,status=status,elapsed_seconds=round(perf_counter()-started,3),**fields)
        audit['events'].append(event)
        audit.update(event)
        atomic_json(dest/'repair-log.json',audit)

    if protocol==BLIND_PROTOCOL:
        for mark,record in zip(marks,records):
            record['reading_target']=mark['reading_target']

    aliases={}
    verified_aliases=set()
    if parent_candidate is not None and local_replay is not None:
        for position in parent_candidate[1]['positions']:
            if position.get('reason')=='COVERED_BY_APPROVED_POSITION' and not position.get('applied'):
                aliases[position['id']]=position

    def store_edit(index, mask, pixels):
        x,y,w,h=cv2.boundingRect(mask)
        if not w or not h:
            raise ValueError('EMPTY_WATERMARK_MASK')
        area=np.s_[y:y+h,x:x+w]
        if protocol==BLIND_PROTOCOL:
            count = np.count_nonzero(mask[area])
            if sum(sizes.values())-sizes.get(index,0)+count > max_area*mask.size:
                raise ValueError('MASK_AREA')
            height,width = mask.shape
            for other,mark in enumerate(marks):
                if other==index:
                    continue
                alias=aliases.get(mark['watermark_id'])
                if alias and alias['covered_by']==marks[index]['watermark_id']: 
                    # Both approved boxes represent the same physical mark.
                    # Require both geometries to substantially describe it.
                    l,t,r,b=mark['bbox'];x,y,rx,by=marks[index]['bbox']
                    inter=max(0,min(r,rx)-max(l,x))*max(0,min(b,by)-max(t,y))
                    if inter>=.58*((r-l)*(b-t)+(rx-x)*(by-y)-inter):
                        try:
                            other_mask,_=local_replay.reproduce(rgb,source_sha256,mark,alias.get('proposed_method'))
                        except ValueError:
                            other_mask=None
                        if (other_mask is not None and sha256(other_mask.tobytes()).hexdigest()==alias.get('proposed_mask_sha256')
                                and np.count_nonzero(other_mask & mask)>=.80*max(1,np.count_nonzero(other_mask))):
                            verified_aliases.add(mark['watermark_id'])
                            continue
                l,t,r,b=[round(n*v) for n,v in zip((width,height,width,height),mark['bbox'])]
                if mask[t:b,l:r].any():
                    raise ValueError('OVERLAPPING_POSITIONS')
            sizes[index] = count
        edits[index]=area,mask[area].copy(),pixels[area].copy()

    def combine(indices, folder):
        folder.mkdir(parents=True, exist_ok=True)
        selected = original.copy()
        union = np.zeros(rgb.shape[:2],np.uint8)
        for i in indices:
            area, mask, pixels = edits[i]
            if np.any(union[area] & mask):
                raise ValueError('OVERLAPPING_POSITIONS')
            union[area] |= mask
            selected[area][:,:,:3][mask>0] = pixels[mask>0]
        if np.count_nonzero(union) > max_area * union.size:
            raise ValueError('MASK_AREA')
        image_path, mask_path = folder/'candidate.png', folder/'mask.png'
        Image.fromarray(selected).save(image_path)
        Image.fromarray(union).save(mask_path)
        return image_path, mask_path

    requested_local = {}
    if parent_candidate is not None and local_replay is not None:
        from .local_watermark_pass import REPLAYABLE
        requested_local = {p['id']:p for p in parent_candidate[1]['positions']
                           if p.get('applied') and p.get('method') in REPLAYABLE}

    for i, mark in enumerate(marks):
        refinement = dict(status='SKIPPED',reason='METHOD_NOT_ELIGIBLE')
        records[i]['residual_refinement'] = refinement
        try:
            if mark['watermark_id'] in verified_aliases:
                raise ValueError('COVERED_BY_APPROVED_POSITION')
            previous = requested_local.get(mark['watermark_id'])
            if previous:
                if previous['bbox'] != mark['bbox']:
                    raise ValueError('LOCAL_CANDIDATE_GEOMETRY_CHANGED')
                method=previous['method']
                if method=='COMPLEMENTARY_SAME_VIEW_REGIONS':
                    mask,pixels,contributing=local_replay.donor_proposal(rgb,source_sha256,mark)
                    records[i]['verified_local_reference_sha256']=contributing
                else:
                    mask,pixels=local_replay.reproduce(rgb,source_sha256,mark,method)
            elif aligned_logos is not None and aligned_logos.supports(mark):
                mask, pixels, reference_sha256 = aligned_logos.propose(rgb, mark, source_sha256)
                if reference_sha256:
                    records[i]['reference_source_sha256'] = reference_sha256
                method = aligned_logos.method
            else:
                method, mask, pixels = initial_repair(rgb, mark)
            store_edit(i, mask, pixels)
            records[i]['method'] = method
            records[i]['base_mask_pixels'] = int(np.count_nonzero(mask))
        except ValueError as exc:
            records[i]['reason'] = str(exc)
            refinement['reason'] = 'NO_BASE_CANDIDATE'
            continue
        if not refine_residuals:
            refinement['reason'] = 'DISABLED_FOR_FALLBACK'
        if refine_residuals and aligned_logos is not None and method == aligned_logos.method:
            refine_started = perf_counter()
            try:
                refined_mask, refined_pixels, count = aligned_logos.refine_residual(
                    rgb,pixels,mask,mark,source_sha256,observation.get('preserve_regions') or [],
                    diagnostics=refinement)
                if count:
                    store_edit(i,refined_mask,refined_pixels)
                    records[i]['refined_residual_pixels'] = count
                    added = ((refined_mask > 0) & (mask == 0)).astype(np.uint8)
                    x,y,w,h = cv2.boundingRect(added)
                    height,width = added.shape
                    residual_regions[i] = dict(bbox=[x/width,y/height,(x+w)/width,(y+h)/height])
                    refinement.update(status='PROPOSED',changed_pixels=count,**residual_regions[i])
            except (OSError,ValueError,cv2.error) as exc:
                refinement.update(reason='REFINEMENT_FAILED',error_type=type(exc).__name__)
            finally:
                refinement['elapsed_seconds'] = round(perf_counter()-refine_started,3)
    indices = list(edits)
    if not indices:
        atomic_json(dest/'positions.json', records)
        log('base_repair','FAILED',reason='NO_REPAIRABLE_WATERMARK_POSITIONS')
        raise ValueError('NO_REPAIRABLE_WATERMARK_POSITIONS')
    log('base_repair','READY',prepared_positions=len(indices))
    first = dest/'initial'
    image, mask_path = combine(indices,first)
    reused = False
    if parent_candidate is not None:
        parent, record = parent_candidate
        reused = reuse_parent_pixels(record,parent,image,original,marks,edits)
        log('local_candidate','REUSED' if reused else 'FORMAL_RESULT_DIFFERS',candidate_sha256=digest(image))
        if requested_local and not reused:
            raise ValueError('LOCAL_REPLAY_DID_NOT_REPRODUCE_CANDIDATE')
    log('blind_read','RUNNING',candidate_sha256=digest(image))
    try:
        reads = blind_read(image,marks,indices,first,inspector.judge,product['id'])
    except (OSError,RuntimeError,ValueError) as exc:
        log('blind_read','FAILED',error_type=type(exc).__name__)
        raise
    first_reads = reads.copy()
    retry = []
    for i in indices:
        if reused or reads[i]['status']!='READABLE':
            continue
        if aligned_logos is not None and records[i]['method'] == aligned_logos.method:
            continue
        try:
            uses_brush = (marks[i].get('reference') or {}).get('manual_strokes')
            alternate = _BACKGROUND_REPAIRS['GRADIENT_LABEL'](rgb,marks[i]) if protocol==BLIND_PROTOCOL and not uses_brush else None
            store_edit(i,*(alternate if alternate is not None else residual_repair(rgb,marks[i])))
        except ValueError as exc:
            if protocol==LEGACY_BLIND_PROTOCOL:
                raise
            records[i]['reason'] = str(exc)
            continue
        records[i]['method'] = ('GRADIENT_LABEL' if alternate is not None else
                                'GCC_RESIDUAL' if protocol==LEGACY_BLIND_PROTOCOL else 'STORE_RESIDUAL')
        retry.append(i)
    if retry:
        folder = dest/'residual-retry'
        image, mask_path = combine(indices,folder)
        log('blind_read_retry','RUNNING',candidate_sha256=digest(image))
        try:
            reads.update(blind_read(image,marks,retry,folder,inspector.judge,product['id']))
        except (OSError,RuntimeError,ValueError) as exc:
            log('blind_read_retry','FAILED',error_type=type(exc).__name__)
            raise
    accepted = [i for i in indices if reads[i]['status']=='UNREADABLE']
    for i, record in enumerate(records):
        record.update(first_read=first_reads.get(i),final_read=reads.get(i),retried=i in retry,ok=i in accepted)
    atomic_json(dest/'positions.json',records)
    log('blind_read','COMPLETED',cleared_positions=len(accepted))
    if reused and len(accepted) != len(indices):
        raise ValueError('LOCAL_CANDIDATE_BLIND_READ_FAILED')
    refined = not reused and any(record.get('refined_residual_pixels') for record in records)
    def retry_without_refinement(reason):
        fallback = dest/'without-residual-refinement'
        log('rollback','RUNNING',reason=reason,fallback_log='without-residual-refinement/repair-log.json')
        try:
            result = repair(source,marks,fallback,inspector,product,observation,max_area,
                            protocol=protocol,aligned_logos=aligned_logos,refine_residuals=False)
        except (OSError,RuntimeError,ValueError):
            log('rollback','FAILED')
            raise
        log('rollback','BASE_REPAIR_ACCEPTED',final_candidate_sha256=digest(result[0]))
        return result

    if refined and any(record.get('refined_residual_pixels') and not record['ok'] for record in records):
        return retry_without_refinement('RESIDUAL_BLIND_READ_NOT_CLEARED')
    if not accepted:
        log('blind_read','FAILED',reason='NO_CLEARED_WATERMARK_POSITIONS')
        raise ValueError('NO_CLEARED_WATERMARK_POSITIONS')
    if aligned_logos is not None and any(record['method'] == aligned_logos.method and not record['ok']
                                         for record in records):
        log('blind_read','FAILED',reason='ALIGNED_LOGO_POSITION_NOT_CLEARED')
        raise ValueError('ALIGNED_LOGO_POSITION_NOT_CLEARED')
    image, mask_path = combine(accepted,dest)
    if reused:
        image.write_bytes((first/'candidate.png').read_bytes())
    approved = [{k:v for k,v in marks[i].items() if k not in ('reading_target','reference')} for i in accepted]
    # A text-only approval on a coloured badge leaves its unlettered background intact.
    badge_text_only = any(marks[i]['watermark_id'].startswith('LIBRARY_GS_222-purple_')
                         and marks[i].get('content_type')=='TEXT'
                         and (marks[i].get('reference') or {}).get('locator')=='shop-lettering/v1'
                         for i in accepted)
    aligned_methods = {'COMPLEMENTARY_SAME_VIEW_REGIONS'}
    if aligned_logos is not None:
        aligned_methods.add(aligned_logos.method)
    log('quality_review','RUNNING',candidate_sha256=digest(image),mask_sha256=digest(mask_path))
    try:
        checked = inspector.inspect_v2(source,image,product,'REMOVE_TEXT',mask_path,
            observation=dict(observation, watermarks=approved, preserve_regions=observation.get('preserve_regions',[]),
                             blind_read_verified=True, badge_text_only=badge_text_only,
                             aligned_logo_repair=any(records[i]['method'] in aligned_methods for i in accepted),
                             aligned_logo_reference_ids=[records[i]['id'] for i in accepted
                                                         if records[i].get('reference_source_sha256') or records[i].get('verified_local_reference_sha256')],
                             residual_refinement_regions=[residual_regions[i] for i in accepted if i in residual_regions]))
    except (OSError,RuntimeError,ValueError) as exc:
        log('quality_review','FAILED',error_type=type(exc).__name__)
        raise
    answer = (checked.get('judgement',{}).get('results') or [{}])[0]
    quality = dict(status=checked.get('quality_status'),passed=checked['ok'],checks=answer.get('checks'),
                   model_reason=answer.get('reason'),overlay_status=(checked.get('overlay_scan') or {}).get('status'))
    review_status = ('PENDING' if quality['status']=='MODEL_REVIEW_PENDING' else
                     'PASSED' if checked['ok'] else 'FAILED')
    log('quality_review',review_status,quality=quality)
    if not checked['ok']:
        if refined and checked.get('quality_status')!='MODEL_REVIEW_PENDING':
            return retry_without_refinement(checked.get('quality_status','WATERMARK_PROTECTION_REVIEW_FAILED'))
        raise ValueError(checked.get('quality_status','WATERMARK_PROTECTION_REVIEW_FAILED'))
    if 'overlay_scan' in observation and (checked.get('overlay_scan') or {}).get('status') not in ('NONE','PRESENT'):
        log('quality_review','FAILED',reason='CANDIDATE_OVERLAY_SCAN_UNRESOLVED')
        raise ValueError('CANDIDATE_OVERLAY_SCAN_UNRESOLVED')
    receipt = dict(algorithm='GLOBAL_STYLE_GLYPHS',protocol=protocol,positions=records,
                   output_path=str(image),output_sha256=digest(image),mask_path=str(mask_path),mask_sha256=digest(mask_path))
    if reused:
        receipt['parent_candidate_sha256'] = parent_candidate[1]['final_sha256']
    return image,dict(checked,repair=receipt,route='global_styles',source_sha256=digest(source),candidate_sha256=digest(image))
