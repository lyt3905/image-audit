"""Synchronous supplier-style matching and local candidate preparation."""
from hashlib import sha256
from pathlib import Path
from time import perf_counter

import cv2
import numpy as np
from PIL import Image

from .aligned_logo_repair import AlignedLogoRepair, white_background
from .donor_regions import DonorRegionRepair
from .local_stroke_repair import RepeatedStrokes, solid_logo, framed_logo, reference_strokes, approved_diagonal
from .global_styles import digest, matches, protected_positions, removable_positions, verify_protected_mask
from . import gcc_stencil_repair
from .one_command import _progress
from .colour_lettering_repair import restore as restore_coloured_letters
from .strip_restore import restore as restore_strip
from .store_watermarks import initial_repair
from .watermark_matching import MatchCache, ReferenceTemplates


REPLAYABLE = frozenset({'GCC_STENCIL_INPAINT','CALIBRATED_RED_SUPPLIER_TEXT','ENCLOSED_CAPTION_FIELD','MATCHED_COLOUR_LETTERING','SOLID_COLOUR_BACKGROUND','COMPLEMENTARY_SAME_VIEW_REGIONS',
                        'REPEATED_STROKE_RECONSTRUCTION','APPROVED_STENCIL_INTERPOLATION','FRAMED_COLOUR_BACKGROUND','STRIP_BACKGROUND_INTERPOLATION','APPROVED_DIAGONAL_STROKES','CALIBRATED_CYAN_OVERPRINT'})


def _references(inventory,entries,rules):
    references={}
    for key, entry in entries.items():
        if 'approved_matches' not in entry:
            continue
        content = inventory['contents'][key]
        width, height = content['width'], content['height']
        boxes = []
        excluded = [*entry.get('raw_matches',entry.get('approved_matches',[])), *entry.get('protected_matches',[])]
        excluded.extend(r for r in rules if r.get('source') == key and r.get('status') in ('review','rejected') and r.get('bbox'))
        for hit in excluded:
            l,t,r,b = AlignedLogoRepair._box(hit['bbox'], width, height)
            boxes.append((max(0,l-12), max(0,t-12), min(width,r+12), min(height,b+12)))
        references[key] = (content['file'], boxes)

    return references


class LocalMethodReplay:
    """Rebuild a selected algorithm from the child's original bytes and bound decisions."""
    def __init__(self,inventory,entries,rules):
        self.repeated=RepeatedStrokes(inventory,entries)
        self.donors=DonorRegionRepair(_references(inventory,entries,rules))

    def donor_proposal(self,rgb,key,mark):
        mask,pixels,evidence=self.donors.propose(rgb,key,mark)
        references=sorted({r['sha256'] for r in evidence['donors'] if r.get('changed_pixels',0)>0})
        return mask,pixels,references

    def reproduce(self,rgb,key,mark,method):
        if method=='GCC_STENCIL_INPAINT':
            return gcc_stencil_repair.restore(rgb,mark)
        if method in ('APPROVED_DIAGONAL_STROKES','CALIBRATED_CYAN_OVERPRINT'):
            mask,pixels,metadata=approved_diagonal(rgb,mark,requested_method=method)
            if metadata['method'] != method:
                raise ValueError('LOCAL_REPLAY_METHOD_CHANGED')
            return mask,pixels
        if method=='CALIBRATED_RED_SUPPLIER_TEXT':
            from .red_supplier_repair import restore
            return restore(rgb,mark)
        if method=='MATCHED_COLOUR_LETTERING':
            return restore_coloured_letters(rgb,mark)
        if method=='ENCLOSED_CAPTION_FIELD':
            from .dense_caption import restore
            return restore(rgb,mark)
        if method=='STRIP_BACKGROUND_INTERPOLATION':
            return restore_strip(rgb,mark)
        if method=='FRAMED_COLOUR_BACKGROUND':
            return framed_logo(rgb,mark)
        if method=='SOLID_COLOUR_BACKGROUND':
            return solid_logo(rgb,mark)
        if method=='APPROVED_STENCIL_INTERPOLATION':
            return reference_strokes(rgb,mark)[:2]
        if method=='COMPLEMENTARY_SAME_VIEW_REGIONS':
            return self.donor_proposal(rgb,key,mark)[:2]
        if method=='REPEATED_STROKE_RECONSTRUCTION':
            return self.repeated.propose(rgb,dict(mark,style=mark['watermark_id'].removeprefix('LIBRARY_GS_').rsplit('_',1)[0]),key)[:2]
        raise ValueError('UNKNOWN_LOCAL_METHOD')


def _propose(original,key,mark,protected,aligned,repeated,donors,record):
    errors = record['attempts'] = {}
    if gcc_stencil_repair.supports(mark):
        try:
            mask,pixels = gcc_stencil_repair.restore(original,mark)
            return mask,pixels,dict(method='GCC_STENCIL_INPAINT')
        except ValueError as exc:
            errors['gcc_stencil']=str(exc)
    if (mark.get('reference') or {}).get('red_supplier_support'):
        from .red_supplier_repair import restore
        try:
            mask,pixels = restore(original,mark)
            return mask,pixels,dict(method='CALIBRATED_RED_SUPPLIER_TEXT')
        except ValueError as exc:
            errors['red_supplier_strokes']=str(exc)
    if (not (mark.get('reference') or {}).get('manual_strokes') and
            ((mark.get('reference') or {}).get('locator')=='222-diagonal-stencil/v1'
             or mark['watermark_id'].startswith('LIBRARY_GS_gcc-diagonal_'))):
        try:
            return approved_diagonal(original,mark)
        except ValueError as exc:
            errors['diagonal']=str(exc)
    if not (mark.get('reference') or {}).get('manual_strokes'):
        try:
            mask,pixels=restore_strip(original,mark)
            return mask,pixels,dict(method='STRIP_BACKGROUND_INTERPOLATION')
        except ValueError as exc:
            errors['strip']=str(exc)
    try:
        return reference_strokes(original,mark)
    except ValueError as exc:
        errors['approved_stencil']=str(exc)
    try:
        if aligned.supports(mark):
            mask,pixels,donor = aligned.propose(original,mark,key)
            mask,pixels,refined = aligned.refine_residual(original,pixels,mask,mark,key,protected)
            metadata=dict(method='ALIGNED_REFERENCE' if donor else 'VERIFIED_WHITE')
            if donor:
                metadata['reference_sha256']=donor
            if refined:
                metadata['residual_pixels']=refined
            return mask,pixels,metadata
        method,mask,pixels = initial_repair(original,mark)
        background = white_background(original,mask)
        if background is not None:
            return mask,np.broadcast_to(background,original.shape),dict(method='VERIFIED_WHITE')
        patch,donor = aligned._find_reference(original,mask,key)
        if patch is not None:
            return mask,patch,dict(method='ALIGNED_REFERENCE',reference_sha256=donor)
        # Reuse the existing narrowly bound stencils that distinguish lettering
        # from textured product print. A generic glyph proposal needs corroboration.
        if method in ('MANUAL_STROKES','DP_OUTLINE_ON_TEXTURE','DP_WHITE_LETTERS',
                      'TOMEKA_FOOTER_STROKES','PURPLE_TAG_STROKES','CT_RED_FOOTER','FLAT_BANNER',
                      'ISOLATED_COLOR_OVERLAY','UNIFORM_LABEL','FLAT_SAMPLE','MR_BLUE_HEADER'):
            return mask,pixels,dict(method=method)
        raise ValueError('CLEAN_SAME_VIEW_REQUIRED')
    except ValueError as exc:
        errors['existing_repair']=str(exc)
    if (mark.get('reference') or {}).get('manual_strokes'):
        raise ValueError(errors['existing_repair'])
    try:
        mask,pixels = solid_logo(original,mark)
        return mask,pixels,dict(method='SOLID_COLOUR_BACKGROUND')
    except ValueError as exc:
        errors['solid_logo']=str(exc)
    try:
        mask,pixels=framed_logo(original,mark)
        return mask,pixels,dict(method='FRAMED_COLOUR_BACKGROUND')
    except ValueError as exc:
        errors['frame']=str(exc)
    try:
        mask,pixels,metadata = donors.propose(original,key,mark)
        return mask,pixels,metadata
    except ValueError as exc:
        errors['same_view']=str(exc)
    try:
        mask,pixels = restore_coloured_letters(original,mark)
        return mask,pixels,dict(method='MATCHED_COLOUR_LETTERING')
    except ValueError as exc:
        errors['colour_lettering']=str(exc)
    try:
        mask,pixels,metadata = repeated.propose(original,mark,key)
        return mask,pixels,dict(metadata,method='REPEATED_STROKE_RECONSTRUCTION')
    except ValueError as exc:
        errors['repeated_strokes']=str(exc)
    try:
        from .dense_caption import restore
        mask,pixels = restore(original,mark)
        return mask,pixels,dict(method='ENCLOSED_CAPTION_FIELD')
    except ValueError as exc:
        errors['enclosed_caption']=str(exc)
    raise ValueError(errors['existing_repair'])


def _photo_candidate(directory, key, content, hits, indices, protected, aligned, options, repeated, donors):
    with Image.open(content['file']) as photo:
        rgba = np.array(photo.convert('RGBA'))
    original = rgba[:, :, :3].copy()
    used = np.zeros(original.shape[:2], np.uint8)
    maximum = options.get('max_mask_area', .25) * used.size
    records = []
    accepted_masks = {}
    directory = directory / key
    for hit in hits:
        mark = dict(hit, watermark_id='LIBRARY_' + hit['sample_id'])
        record = dict(id=mark['watermark_id'], match_index=indices[hit['sample_id']], bbox=mark['bbox'], applied=False)
        records.append(record)
        try:
            if options.get('rights') != 'OWNED_OR_LICENSED':
                raise ValueError('IMAGE_RIGHTS_UNVERIFIED')
            mask,pixels,metadata = _propose(original,key,mark,protected,aligned,repeated,donors,record)
            verify_protected_mask(mask, protected)
            from .supplier_text_locator import verify_removed_name
            verify_removed_name(original,pixels,mask,mark)
            if np.any(used & mask):
                for earlier in records[:-1]:
                    previous=accepted_masks.get(earlier['id'])
                    if previous is None:continue
                    a,b,c,d=earlier['bbox'];l,t,r,bottom=mark['bbox']
                    intersect=max(0,min(c,r)-max(a,l))*max(0,min(d,bottom)-max(b,t))
                    area=(c-a)*(d-b)+(r-l)*(bottom-t)-intersect
                    shared=np.count_nonzero(previous&mask)/max(1,np.count_nonzero(mask))
                    if intersect>=.58*area and shared>=.80:
                        record.update(covered_by=earlier['id'], proposed_method=metadata['method'],
                                      proposed_mask_sha256=sha256(mask.tobytes()).hexdigest())
                        raise ValueError('COVERED_BY_APPROVED_POSITION')
                raise ValueError('OVERLAPPING_POSITIONS')
            if np.count_nonzero(used) + np.count_nonzero(mask) > maximum:
                raise ValueError('MASK_AREA')
            selected = mask > 0
            if not np.any(original[selected] != pixels[selected]):
                raise ValueError('NO_LOCAL_PIXEL_CHANGE')
            directory.mkdir(parents=True, exist_ok=True)
            mask_path = directory / f"mask-{record['match_index']}.png"
            Image.fromarray(mask).save(mask_path)
            record.update(mask_path=str(mask_path.resolve()), mask_sha256=digest(mask_path))
            rgba[:, :, :3][selected] = pixels[selected]
            used |= mask
            accepted_masks[record['id']]=mask
            record.update(applied=True,**metadata)
        except (ValueError, OSError, cv2.error) as exc:
            record['reason'] = str(exc)
    if not used.any():
        return content, records, {}
    path = directory / 'candidate.png'
    mask_path = directory / 'mask.png'
    Image.fromarray(used).save(mask_path)
    Image.fromarray(rgba).save(path)
    final = dict(content, sha256=digest(path), file=str(path.resolve()), format='PNG', ocr=None)
    return final, records, dict(candidate_path=final['file'], mask_path=str(mask_path.resolve()), mask_sha256=digest(mask_path))


def prepare_local_watermarks(directory, job, inventory):
    """Prepare final image bytes for review; input references retain their identity and order."""
    directory = Path(directory)
    start = perf_counter()
    store = job['watermark_store']
    if not store:
        raise ValueError('LOCAL_WATERMARK_STORE_MISSING')
    rules = [rule for rule in job['global_style_rules'] if rule.get('source_store') == store]
    options = job['image_options']
    templates = ReferenceTemplates()
    try:
        cache = MatchCache(directory.parent / 'shared_watermark_match_cache', rules, store)
    except OSError:
        cache = None
    entries = {}
    images = {}
    contents = inventory['contents']
    for i, (key, content) in enumerate(contents.items(), 1):
        path = content['file']
        if digest(path) != key:
            raise ValueError('LOCAL_WATERMARK_SOURCE_CHANGED')
        entry = {}
        record = dict(final_sha256=key, status='UNCHANGED', matches=[], reason='NO_MATCH')
        try:
            hits = matches(path, rules, source_store=store, templates=templates, cache=cache)
            protected = protected_positions(path, rules, store)
            allowed = removable_positions(hits, protected)
            entry.update(approved_matches=allowed, protected_matches=protected, raw_matches=hits)
            record['matches'] = hits
            if hits and not allowed:
                record.update(status='SKIPPED', reason='PROTECTED_REGION')
        except (ValueError, OSError, cv2.error) as exc:
            record.update(status='SKIPPED', reason=str(exc))
        entries[key] = entry
        images[key] = record
        _progress(directory, f"商品 {job['pid']} · 店铺 {store} · 匹配 {i}/{len(contents)} · 命中 {len(record['matches'])} 处")

    matched_at = perf_counter()
    aligned = AlignedLogoRepair(inventory, entries, options)
    aligned.references.update(_references(inventory,entries,rules))
    repeated = RepeatedStrokes(inventory,entries)
    donors = DonorRegionRepair(aligned.references)
    final_contents = {}
    for key, content in contents.items():
        entry, row = entries[key], images[key]
        final = content
        if entry.get('approved_matches'):
            indices = {hit['sample_id']: i for i, hit in enumerate(row['matches'])}
            final, positions, evidence = _photo_candidate(directory / 'local_watermark_candidates', key, content,
                                               entry['approved_matches'], indices, entry['protected_matches'], aligned, options, repeated, donors)
            row.update(evidence)
            row['positions'] = positions
            applied = sum(p['applied'] for p in positions)
            if applied:
                covered=sum(bool(p.get('covered_by')) for p in positions)
                row.update(status='REPAIRED' if applied+covered == len(row['matches']) else 'PARTIALLY_REPAIRED',
                           reason='LOCAL_CANDIDATE', final_sha256=final['sha256'])
            else:
                row.update(status='SKIPPED', reason=positions[0]['reason'])
            _progress(directory, f"商品 {job['pid']} · 本地修复 {applied}/{len(row['matches'])} 处 · {row['reason']}")
        output = final_contents.setdefault(final['sha256'], dict(final, urls=[], occurrence_ids=[]))
        for field in ('urls','occurrence_ids'):
            output[field].extend(v for v in content[field] if v not in output[field])
    occurrences = [dict(o, sha256=images[o['sha256']]['final_sha256']) if o.get('sha256') else dict(o)
                   for o in inventory['occurrences']]
    final_inventory = dict(inventory, occurrences=occurrences, contents=final_contents)
    return final_inventory, dict(images=images, match_seconds=round(matched_at-start,3),
                                 repair_seconds=round(perf_counter()-matched_at,3))

