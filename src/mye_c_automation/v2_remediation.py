"""V2 candidate strategy for the existing prepare/compiler/binding interfaces."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import cv2
from mye_c_automation.candidate_quality import sha256
from mye_c_automation.job_manager import atomic_json
from mye_c_automation.product_state import canonical_state_hash

def _watermark_execution_observation(observation,job):
    """Keep the sealed audit intact and ignore automatic protection geometry in new jobs."""
    if job.get('watermark_geometry')!='library_keep_only':
        return observation
    from mye_c_automation.ai_judge.image_action_decision import mark_disposition

    marks=[mark for mark in observation.get('watermarks',[]) if
           mark_disposition(mark)=='REMOVABLE' or
           (mark.get('action')=='KEEP' and mark.get('watermark_id','').startswith('LIBRARY_'))]
    execution=dict(observation,watermarks=marks,preserve_regions=[])
    # The specialized translucent route requires an automatic foreground box.
    execution.pop('translucent_text',None)
    return execution


def _has_watermark_protection(observation):
    return bool(observation.get('preserve_regions') or any(
        mark['action']=='KEEP' for mark in observation.get('watermarks',[])))


def _frozen_protection(observation,repair):
    from mye_c_automation.watermark_processing.translucent import ALGORITHM
    if repair.get('algorithm')==ALGORITHM:
        # The specialized route separately verifies its refined foreground
        # edges. Explicit retained text and logos still use sealed geometry.
        return dict(observation,preserve_regions=[region for region in observation['preserve_regions']
                                                 if region['kind']!='PRODUCT_FOREGROUND'])
    return observation


def _check_watermark_scope(source,candidate,observation,*,residual=False):
    """Check actual edits against sealed targets and bounded glyph refinement."""
    import numpy as np
    from PIL import Image
    from mye_c_automation.ai_judge.image_action_decision import region

    with Image.open(source) as image:
        before=np.array(image.convert('RGBA'))
    with Image.open(candidate) as image:
        after=np.array(image.convert('RGBA'))
    if before.shape!=after.shape:
        raise ValueError('WATERMARK_PLAN_OUTSIDE_TARGETS')
    height,width=before.shape[:2]
    allowed=np.zeros((height,width),np.uint8)
    for mark in observation['watermarks']:
        if mark['action']!='REMOVE_TEXT':
            continue
        points=np.minimum(np.array(region(mark))*[width,height],[width-1,height-1]).astype(np.int32)
        (left,top),(right,bottom)=points.min(axis=0),points.max(axis=0)
        dx=dy=2
        if mark['content_type']=='TEXT' and not residual:
            dx=max(2,min(round(.12*width),max(round(.25*(right-left)),2*(bottom-top))))
            dy=max(2,min(round(.06*height),round(.75*(bottom-top))))
        if 'bbox' in mark:
            cv2.rectangle(allowed,(left-dx,top-dy),(right+dx,bottom+dy),1,-1)
        else:
            part=np.zeros_like(allowed)
            cv2.fillPoly(part,[points],1)
            expanded=cv2.dilate(part,np.ones((2*dy+1,2*dx+1),np.uint8))
            np.maximum(allowed,expanded,out=allowed)
    if np.any(before[allowed==0]!=after[allowed==0]):
        raise ValueError('WATERMARK_PLAN_OUTSIDE_TARGETS')


def _confirmed_twin_scope(source,candidate,entry,candidate_entry):
    if (entry['decision']!='REMOVE_TEXT' or entry.get('overlay_review_reason') or
            candidate_entry['decision']!='KEEP' or (candidate_entry.get('overlay_scan') or {}).get('status')!='NONE'):
        raise ValueError('GLOBAL_STYLE_TWIN_NOT_AUTHORIZED')
    _check_watermark_scope(source,candidate,{'watermarks':entry['regional_decisions']})


def verify_audit(root,job):
    root=Path(root);read=lambda n:json.loads((root/n).read_text(encoding='utf-8'))
    manifest=read('full_audit_evidence_manifest.json')
    if (root/'watermark_preflight.json').exists() and not any(
            ref['path']=='watermark_preflight.json' for ref in manifest['files']):
        raise ValueError('WATERMARK_PREFLIGHT_UNBOUND')
    for ref in manifest['files']:
        path=(root/ref['path']).resolve()
        if not path.is_relative_to(root.resolve()) or sha256(path)!=ref['sha256']:raise ValueError('FULL_AUDIT_EVIDENCE_CHANGED')
    if canonical_state_hash(read('audit_product.json'))!=job['input_state_sha256']:raise ValueError('V2_SOURCE_CHANGED')
    results=read('full_ai_judgements.json')
    if (root/'v2_policy_reassessment.json').exists():
        from mye_c_automation.ai_judge import image_action_decision as visual
        from mye_c_automation.automation_policy import AutomationPolicy
        receipt=read('v2_policy_reassessment.json');policy=AutomationPolicy(receipt['policy'])
        if (receipt['source_judgements_sha256']!=sha256(root/'full_ai_judgements.json') or
            receipt['policy_sha256']!=policy.sha256 or policy.config.get('delete_decorated_composites') is not True or not policy.permits('DELETE') or
            receipt['implementation_sha256']!=sha256(visual.__file__)):raise ValueError('V2_REASSESSMENT_UNBOUND')
        expected={digest:visual.reassess_seller_poster(row) for digest,row in results.items()}
        expected={digest:row for digest,row in expected.items() if row!=results[digest] and row['results'][0].get('image_sha256')==digest}
        if receipt['overrides']!=expected:raise ValueError('V2_REASSESSMENT_CHANGED')
        results.update(expected)
    return read('full_inventory.json'),results


def record_seller_reassessment(root,job,policy):
    """Append bound current-policy evidence without touching sealed initial audit files."""
    root=Path(root)
    if policy.config.get('delete_decorated_composites') is not True or not policy.permits('DELETE'):return
    from mye_c_automation.ai_judge import image_action_decision as visual
    _,results=verify_audit(root,job)
    if (root/'v2_policy_reassessment.json').exists():return
    changed={digest:visual.reassess_seller_poster(row) for digest,row in results.items()}
    changed={digest:row for digest,row in changed.items() if row!=results[digest] and row['results'][0].get('image_sha256')==digest}
    if changed:
        atomic_json(root/'v2_policy_reassessment.json',dict(source_judgements_sha256=sha256(root/'full_ai_judgements.json'),policy_sha256=policy.sha256,policy=policy.config,implementation_sha256=sha256(visual.__file__),overrides=changed,model_requests=0))

def _local_candidates(root, job):
    from .global_styles import read
    from .job_manager import JobManager
    invocation = read(root/'process_invocation.json', {})
    if not invocation.get('local_parent'):
        return {}
    parent = Path(invocation['local_parent']).resolve()
    if parent.parent != root.parent or parent == root:
        raise ValueError('LOCAL_PARENT_SCOPE_CHANGED')
    previous = JobManager(root.parent).load(parent.name)
    if any(previous.get(k) != job.get(k) for k in ('pid','shop_id','account_fingerprint','watermark_store')):
        raise ValueError('LOCAL_PARENT_SCOPE_CHANGED')
    # Background discovery can add pending observations without changing an approval.
    def approvals(value):
        return [r for r in value['global_style_rules'] if r.get('status','active') in ('active','keep')]
    if previous.get('image_options') != job.get('image_options') or approvals(previous) != approvals(job):
        return {}
    originals = read(parent/'full_inventory.json', {})['contents']
    final = read(parent/'final_inventory.json', {})['contents']
    result = {}
    for sha, record in read(parent/'local_watermarks.json', {})['images'].items():
        key = record['final_sha256']
        if key == sha:
            continue
        if (originals.get(sha, {}).get('sha256') != sha or final.get(key,{}).get('sha256') != key
                or Path(final[key]['file']).resolve() != Path(record['candidate_path']).resolve()
                or sha256(originals[sha]['file']) != sha):
            raise ValueError('LOCAL_CANDIDATE_EVIDENCE_CHANGED')
        result[sha] = (parent, record)
    return result


def prepare(directory,job,policy,gate):
    from mye_c_automation.image_repairs_v2 import blur_text, remove_text, lama_torchscript, protected_region_comparison
    from mye_c_automation.budget_manager import BudgetExceeded
    from mye_c_automation.sku_assignment import select_v2
    from mye_c_automation.plan_compiler import compile_auto_plan
    root=Path(directory).resolve();inventory,judgements=verify_audit(root,job)
    from mye_c_automation.visual_versions import find_versions
    version_path=root/'full_visual_versions.json'
    versions=json.loads(version_path.read_text(encoding='utf-8')) if version_path.exists() else find_versions(inventory,judgements)
    if not version_path.exists():atomic_json(version_path,versions)
    atomic_json(root/'automation_policy_summary.json',dict(sha256=policy.sha256,config=policy.config))
    inventory,judgements=verify_audit(root,job)
    preflight_path=root/'watermark_preflight.json'
    preflight=json.loads(preflight_path.read_text(encoding='utf-8'))['items'] if preflight_path.exists() else None
    product=json.loads((root/'audit_product.json').read_text(encoding='utf-8'))
    invocation=root/'process_invocation.json'
    scheduled=invocation.is_file() and json.loads(invocation.read_text(encoding='utf-8')).get('scheduled_account') is not None
    if scheduled and product.get('status')!='PENDING':
        raise ValueError('SCHEDULE_PRODUCT_NO_LONGER_PENDING')
    options=job['image_options'];candidates=[];quality=[];proofs=[];records=[];approved_observations={}
    from .aligned_logo_repair import AlignedLogoRepair
    aligned_logos=AlignedLogoRepair(inventory,preflight or {},options)
    local_candidates = _local_candidates(root, job)
    from .local_watermark_pass import LocalMethodReplay
    local_replay = LocalMethodReplay(inventory,preflight or {},job.get('global_style_rules',[])) if local_candidates else None
    next_sku_index=len((product.get('images') or {}).get('sku',[]))
    sku_ids=[row.get('skuId',row.get('id')) for row in product.get('skus',[])]
    invalid_sku_rows={index for index,value in enumerate(sku_ids) if type(value) not in (str,int) or not str(value).strip() or sum(str(other)==str(value) for other in sku_ids)!=1}
    if policy.config.get('allow_snapshot_sku_rows') is True:
        from mye_c_automation.snapshot_sku import locators
        if locators(product) is not None:invalid_sku_rows=set()
    unresolved_reference_urls={row.get('skuImageUrl') or row.get('imageUrl') or row.get('image') for index,row in enumerate(product.get('skus',[])) if index in invalid_sku_rows}
    inspector=getattr(gate,'inspector',None)
    loaded_lama=getattr(inspector,'lama_backend',None)
    confirmed_only=job.get('watermark_policy')=='confirmed_styles_v1'
    from .ai_judge.staged_vision import WHOLE_IMAGE_COVERAGE
    whole_image_overlay_scan=job.get('watermark_coverage')==WHOLE_IMAGE_COVERAGE
    recheck_sources=set(job.get('watermark_sources',[]))
    removed_positions={}
    candidate_overlay_scans={}
    def repair_content(digest,content):
        nonlocal loaded_lama
        result=judgements[digest];action=result['decision'];o=result.get('observation');reason=None;asset=None
        if recheck_sources and (digest not in recheck_sources or not preflight or preflight[digest]['decision']!='REMOVE_TEXT'):
            unchanged=(preflight or {}).get(digest,{}).get('decision',action)=='KEEP'
            reason=('OUTSIDE_WATERMARK_RECHECK' if digest not in recheck_sources else
                    (preflight or {}).get(digest,{}).get('reason') or 'GLOBAL_STYLE_PREFLIGHT_REQUIRED')
            yield 'KEEP' if unchanged else 'REVIEW',o,reason,None,None
            return
        if 'global_style_rules' in job and preflight is None and action in {'REMOVE_TEXT','AI_REGENERATE'}:
            yield 'REVIEW',o,'GLOBAL_STYLE_PREFLIGHT_REQUIRED',None,None
            return
        if preflight is not None:
            entry=preflight[digest]
            action=entry['decision'];reason=entry['reason']
            if confirmed_only and action=='KEEP':
                yield action,o,reason,None,None
                return
            if 'global_style_rules' in job and (action=='REMOVE_TEXT' or not confirmed_only and action=='REVIEW' and entry.get('approved_matches')):
                from .global_styles import BLIND_PROTOCOL, LEGACY_BLIND_PROTOCOL, repair_instances
                try:
                    if inspector is None or not policy.permits('REMOVE_TEXT') or options['rights']!='OWNED_OR_LICENSED':
                        raise ValueError('GLOBAL_STYLE_REPAIR_UNAVAILABLE')
                    ids={'LIBRARY_'+hit['sample_id'] for hit in entry.get('approved_matches',[])}
                    marks=[mark for mark in entry['regional_decisions'] if mark['action']=='REMOVE_TEXT' and mark['watermark_id'] in ids]
                    twin=versions['matches'].get(digest)
                    if digest not in local_candidates and not recheck_sources and not entry.get('protected_matches') and whole_image_overlay_scan and twin and policy.permits('REPLACE_TWIN'):
                        twin_digest=twin['candidate_sha256']
                        try:
                            _confirmed_twin_scope(content['file'],inventory['contents'][twin_digest]['file'],
                                                  entry,preflight[twin_digest])
                        except (ValueError,OSError):
                            pass
                        else:
                            removed_positions[digest]=ids
                            candidate_overlay_scans[digest]=preflight[twin_digest]['overlay_scan']
                            yield 'REPLACE_TWIN',o,None,None,twin
                            return
                    dest=root/'v2_candidates'/digest/'global-styles'
                    if confirmed_only and entry.get('repair_protocol') in (BLIND_PROTOCOL, LEGACY_BLIND_PROTOCOL):
                        from .store_watermarks import repair
                        hits_by_id={'LIBRARY_'+h['sample_id']:h for h in entry['approved_matches']}
                        bound=[]
                        for mark in marks:
                            hit=hits_by_id[mark['watermark_id']]
                            bound.append(dict(mark,source_store=hit.get('source_store'),reading_target=hit.get('reading_target','diagonal_down'),
                                              reference=hit.get('reference')))
                        image,checked=repair(content['file'],bound,dest,inspector,product,o,
                                             options['max_mask_area'],protocol=entry['repair_protocol'],
                                             aligned_logos=aligned_logos, **({'parent_candidate': local_candidates[digest], 'local_replay':local_replay}
                                                 if digest in local_candidates else {}))
                    else:
                        image,checked=repair_instances(content['file'],marks,dest,inspector.inspect_v2,product,o,options['max_mask_area'],action=='REVIEW',allow_partial=confirmed_only)
                    if entry.get('protected_matches'):
                        import numpy as np
                        from PIL import Image
                        from .global_styles import verify_protected_mask
                        with Image.open(checked['repair']['mask_path']) as mask:
                            verify_protected_mask(np.asarray(mask),entry['protected_matches'])
                    if confirmed_only:
                        removed_positions[digest]={p['id'] for p in checked['repair']['positions'] if p['ok']}
                        if 'overlay_scan' in checked:
                            candidate_overlay_scans[digest]=checked['overlay_scan']
                    quality.append(dict(checked,action='REMOVE_TEXT'))
                    asset=dict(path=str(image.relative_to(root)),sha256=checked['candidate_sha256'])
                    yield 'REMOVE_TEXT',dict(o,watermarks=marks,preserve_regions=[]),None,asset,None
                except (ValueError,OSError,RuntimeError,KeyError,TypeError,cv2.error) as exc:
                    quality.append(dict(ok=False,source_sha256=digest,action='REMOVE_TEXT',route='global_styles',reason=str(exc)))
                    if confirmed_only:
                        o=dict(o,watermarks=entry['regional_decisions'],preserve_regions=[])
                        yield 'KEEP',o,str(exc),None,None
                    else:
                        yield 'REVIEW',o,str(exc),None,None
                return
            if action=='REVIEW':
                yield action,o,reason,None,None
                return
            if action=='REMOVE_TEXT' and o.get('schema_version')=='image-review.staged-v1':
                from mye_c_automation.ai_judge.staged_vision import effective
                folder=root/'v2_candidates'/digest/'planning'
                if not entry['plan'] or not (folder/'binding.json').is_file():
                    yield 'REVIEW',o,'WATERMARK_PREFLIGHT_UNBOUND',None,None
                    return
                o=effective(root,digest,result)
        audited_observation=o
        if action=='REMOVE_TEXT' and (preflight is not None or o.get('schema_version')!='image-review.staged-v1'):
            o=_watermark_execution_observation(o,job)
        twin=None if scheduled and action=='DELETE' else versions['matches'].get(digest)
        if twin and reason!='WATERMARK_PLAN_KEEP_ALL' and (
                preflight is None or not entry['plan'] or not _has_watermark_protection(o)):
            try:
                if preflight is not None and entry['plan']:
                    _check_watermark_scope(content['file'],inventory['contents'][twin['candidate_sha256']]['file'],o)
                action='REPLACE_TWIN'
            except (ValueError,OSError):
                twin=None
        else:
            twin=None
        if action in {'REMOVE_TEXT','AI_REGENERATE'}:
            try:
                if not policy.permits(action):raise ValueError('ACTION_NOT_AUTHORIZED')
                if options['rights']!='OWNED_OR_LICENSED':raise ValueError('RIGHTS_NOT_AUTHORIZED')
                if inspector is None:raise ValueError('CONTENT_VALIDATOR_UNAVAILABLE')
                if preflight is None and action=='REMOVE_TEXT' and o.get('schema_version')=='image-review.staged-v1':
                    from mye_c_automation.ai_judge.staged_vision import plan,effective
                    folder=root/'v2_candidates'/digest/'planning'
                    o=effective(root,digest,result) if (folder/'binding.json').exists() else plan(inspector.judge,content['file'],o,folder,product)
                    audited_observation=o
                    o=_watermark_execution_observation(o,job)
                from mye_c_automation.image_repairs_v2 import pixels
                from mye_c_automation.watermark_processing import pixel_binding
                original_pixels = pixels(content['file']) if action=='REMOVE_TEXT' else None
                bound, bindings = (pixel_binding.bind_text(original_pixels,audited_observation)
                                   if action=='REMOVE_TEXT' else (o,[]))
                if action=='REMOVE_TEXT':
                    bound=_watermark_execution_observation(bound,job)
                binding_receipts = [binding.receipt() for binding in bindings]
                from mye_c_automation.watermark_processing.translucent import try_repair as try_translucent
                use_translucent = action == 'REMOVE_TEXT' and bool(audited_observation.get('translucent_text'))
                use_ocr=action=='REMOVE_TEXT' and options.get('watermark_processing',{}).get('ocr_fallback',True)
                stages=[]
                if action=='REMOVE_TEXT':
                    if use_translucent:stages.append('translucent')
                    stages.extend(('local','cross_image'))
                    if use_ocr:stages.append('ocr')
                    stages.extend(('residual','verified_telea','OPENCV_TELEA','OPENCV_NS','text_blur'))
                else:
                    stages.append('AI_REGENERATE')
                if action=='REMOVE_TEXT' and not use_translucent and not use_ocr and policy.permits('AI_REGENERATE') and (getattr(inspector,'image_edit_backend',None) is not None or options.get('image_edit')):
                    stages.append('AI_REGENERATE')
                residual=None
                telea_source=None
                readable_residual=False
                reviewed_pixels={}
                local_algorithms=set()
                attempt=-1
                for route in stages:
                    if route=='cross_image':
                        # Finish primary attempts for the whole product before
                        # drawing on two independently reviewed source images.
                        yield None
                        if not templates:
                            quality.append(dict(ok=False,source_sha256=digest,action=action,route=route,
                                                reason='CROSS_IMAGE_NO_CONSENSUS_TEMPLATE'))
                            continue
                    if route in local_algorithms or route=='residual' and residual is None:continue
                    if route=='verified_telea' and telea_source is None:continue
                    if route=='text_blur' and not readable_residual:continue
                    attempt_action='AI_REGENERATE' if route=='AI_REGENERATE' else 'REMOVE_TEXT'
                    attempt+=1
                    current_observation=bound if route in {'local','OPENCV_TELEA','OPENCV_NS'} else o
                    if route=='translucent':
                        current_observation=audited_observation
                    mask_source=None;prior_mask=None
                    repair=None
                    try:
                        dest=root/'v2_candidates'/digest/str(attempt);dest.mkdir(parents=True,exist_ok=True)
                        ocr_ref=None
                        if attempt_action=='REMOVE_TEXT':
                            if route=='ocr':
                                from mye_c_automation.watermark_processing.ocr_fallback import prepare_fallback
                                current_observation,ocr_ref=prepare_fallback(content['file'],o,dest/'ocr-fallback',inspector.judge,product,
                                    max_area=options['max_mask_area'],policy=options.get('watermark_processing'))
                            if route=='residual':
                                current_observation,mask_source,prior_mask=residual
                                current_observation,_=pixel_binding.bind_text(pixels(mask_source),current_observation)
                            def local_lama(image,mask):
                                nonlocal loaded_lama
                                if loaded_lama is None:
                                    if not options.get('lama_model_path'):raise ValueError('LAMA_UNAVAILABLE')
                                    loaded_lama=lama_torchscript(options['lama_model_path'],options.get('lama_model_sha256'))
                                local_lama.model_sha256=getattr(loaded_lama,'model_sha256',None)
                                local_lama.input_contract=getattr(loaded_lama,'input_contract','INJECTED_BACKEND')
                                return loaded_lama(image,mask)
                            local_lama.model_sha256=options.get('lama_model_sha256') or getattr(loaded_lama,'model_sha256',None)
                            backend = local_lama if loaded_lama is not None or options.get('lama_model_path') else None
                            if route=='cross_image':
                                repair=cross_image.try_repair(content['file'],digest,o,dest,templates,
                                                              options=options,lama=backend)
                            elif route=='verified_telea':
                                repair=pixel_binding.telea_from_verified_mask(content['file'],telea_source,bindings,dest,
                                                                              options.get('watermark_processing'))
                            elif route=='translucent':
                                repair = try_translucent(content['file'],current_observation,dest,
                                                         max_mask_area=options['max_mask_area'],lama=backend)
                            elif route=='text_blur':
                                repair=blur_text(content['file'],bound,dest,options)
                            else:
                                repair=remove_text(content['file'],current_observation,dest,rights=options['rights'],
                                    algorithm='LAMA_INPAINT' if route in {'ocr','residual'} else route if route.startswith('OPENCV_') else None,
                                    lama=backend,max_area=options['max_mask_area'],cache_dir=root.parent/'repair_cache',
                                    mask_source=mask_source,prior_mask=prior_mask,processing_policy=options.get('watermark_processing'))
                        else:
                            backend=getattr(inspector,'image_edit_backend',None)
                            model=getattr(inspector,'image_edit_model',None)
                            if backend is None and options.get('image_edit'):
                                from mye_c_automation.image_repairs_v2 import configured_image_edit
                                config=options['image_edit'];model=config['model']
                                backend=lambda source,context,observation,dest:configured_image_edit(config,source,context,observation,dest)
                            if backend is None:raise ValueError('IMAGE_EDIT_BACKEND_UNAVAILABLE')
                            # The configured adapter must return a budgeted model response,
                            # including actual usage and a candidate path (no fake estimates).
                            from mye_c_automation.ai_judge.client import safe_payload
                            from mye_c_automation.model_config import require_enabled_model
                            require_enabled_model(model)
                            context=safe_payload({},product)['context']
                            constraints=(Path(__file__).resolve().parent/'prompts/image_edit.v2.md').read_text(encoding='utf-8')
                            context.update(pid=job['pid'],_image_edit_constraints=constraints)
                            raw=inspector.judge.invoke_image_adapter(model,{'id':digest,'sha256':digest,'prompt_sha256':hashlib.sha256(constraints.encode()).hexdigest(),'observation_sha256':hashlib.sha256(json.dumps(o,sort_keys=True).encode()).hexdigest()},context,
                                lambda:backend(content['file'],context,o,dest))
                            path=Path(raw['candidate_path']).resolve()
                            if not path.is_relative_to(dest.resolve()) or path==Path(content['file']).resolve():raise ValueError('IMAGE_EDIT_OUTPUT_UNBOUND')
                            repair=dict(input_path=content['file'],input_sha256=digest,output_path=str(path),output_sha256=sha256(path),algorithm='CONFIGURED_IMAGE_EDIT',mask_path=None)
                            atomic_json(dest/'edit.json',repair)
                        if ocr_ref:repair['ocr_fallback']=ocr_ref
                        executed=repair.get('execution_observation',current_observation)
                        if preflight is not None and entry['plan']:
                            if route=='residual':
                                _check_watermark_scope(mask_source,repair['output_path'],current_observation,residual=True)
                                repair['residual_parent_sha256']=sha256(mask_source)
                            else:
                                _check_watermark_scope(content['file'],repair['output_path'],o)
                        if (preflight is not None and entry['plan']) or (
                                action=='REMOVE_TEXT' and job.get('watermark_geometry')=='library_keep_only'):
                            if _has_watermark_protection(o):
                                protection=protected_region_comparison(content['file'],repair['output_path'],
                                    _frozen_protection(o,repair),repair.get('mask_path'))
                                if protection['changed_pixels']:
                                    raise ValueError('WATERMARK_PLAN_PROTECTION_CHANGED')
                        signature=pixel_binding.pixel_digest(repair['output_path'])
                        if route=='residual' and not ((pixel_binding.load_mask(repair['mask_path'])>0) &
                                                      (pixel_binding.load_mask(prior_mask)==0)).any():
                            raise ValueError('RESIDUAL_NO_NEW_MASK_COVERAGE')
                        if signature in reviewed_pixels:
                            quality.append(dict(ok=False,source_sha256=digest,action=attempt_action,route=route,
                                attempt=attempt+1,reason='DUPLICATE_CANDIDATE_PIXELS',duplicate_of=reviewed_pixels[signature],
                                candidate_pixel_sha256=signature,repair=repair))
                            continue
                        reviewed_pixels[signature]=route
                        checked=inspector.inspect_v2(content['file'],repair['output_path'],product,attempt_action,repair.get('mask_path'),observation=executed)
                        if bindings:
                            remaining=pixel_binding.retained_strokes(pixels(repair['output_path']),bindings,source=original_pixels)
                            checked.update(pixel_binding=binding_receipts,pixel_bound_residuals=remaining)
                            if remaining and checked.get('quality_status')!='FAIL_IDENTITY':
                                checked.update(ok=False,quality_status='FAIL_WATERMARK_REMAINS')
                        checked['candidate_pixel_sha256']=signature
                        if (checked.get('ok') and route in {'translucent','local'}
                                and o.get('schema_version')=='image-review.staged-v1' and len(samples)<32):
                            extracted=cross_image.samples_for_repair(digest,content['file'],executed,repair,checked)
                            samples.extend(extracted[:32-len(samples)])
                        quality.append(dict(checked,repair=repair,source_sha256=digest,action=attempt_action,
                                            route=route,attempt=attempt+1))
                        if checked.get('ok'):
                            asset=dict(path=str(Path(repair['output_path']).relative_to(root)),sha256=repair['output_sha256']);action=attempt_action;break
                        if route=='residual':
                            # This candidate actually reached its second visual assessment.
                            # Failure to construct a residual candidate can still use an existing local fallback.
                            break
                        if checked.get('quality_status')=='FAIL_WATERMARK_REMAINS':
                            readable_residual=True
                        if route=='local':
                            local_algorithms.add(repair['algorithm'])
                        if (route in {'local','ocr'} and repair.get('mask_path') and
                                checked.get('quality_status')=='FAIL_WATERMARK_REMAINS'):
                            if bindings and repair['algorithm']!='OPENCV_TELEA':
                                telea_source=repair
                            from mye_c_automation.ai_judge.image_quality_v2 import residual_observation
                            feedback=residual_observation(executed,checked)
                            if feedback is not None:
                                atomic_json(dest/'residual_feedback.json',dict(original_observation=o,
                                    quality=checked,derived_execution_observation=feedback,maximum_supplemental_rounds=1,
                                    note='Only residual locations are inpainted from original pixels; the prior candidate is retained elsewhere.'))
                                residual=(feedback,repair['output_path'],repair['mask_path'])
                    except (ValueError,OSError,ImportError,KeyError,TypeError,RuntimeError,cv2.error) as exc:
                        failed=dict(ok=False,source_sha256=digest,action=attempt_action,route=route,
                                    attempt=attempt+1,error_type=type(exc).__name__,reason=str(exc))
                        if repair and repair.get('output_path'):
                            failed['repair']={'output_path':repair['output_path']}
                        quality.append(failed)
                        if sha256(content['file'])!=digest:raise ValueError('ORIGINAL_CHANGED') from exc
                        if (attempt_action=='AI_REGENERATE' or isinstance(exc,BudgetExceeded) or str(exc).startswith((
                                'RIGHTS_', 'ACTION_NOT_AUTHORIZED', 'ORIGINAL_', 'STAGED_',
                                'LAMA_MODEL_CHANGED', 'OCR_FALLBACK_SOURCE_CHANGED',
                                'TRANSLUCENT_SOURCE_CHANGED', 'CROSS_IMAGE_SAMPLE_CHANGED',
                                'BUDGET_', 'BUSINESS_VALIDATION_FAILED:',
                        ))):raise
                if asset is None:raise ValueError('V2_QUALITY_REJECTED')
            except (ValueError,OSError,ImportError,KeyError,TypeError,RuntimeError,cv2.error) as exc:reason=str(exc);action='REVIEW'
        yield action,o,reason,asset,twin

    from mye_c_automation.watermark_processing import cross_image
    watermark_results={}
    samples=[];templates=[];first_round={}
    for digest,content in inventory['contents'].items():
        steps=repair_content(digest,content)
        first_round[digest]=(next(steps),steps)
    templates=cross_image.consensus_templates(samples)
    for digest,content in inventory['contents'].items():
        outcome,steps=first_round.pop(digest)
        action,o,reason,asset,twin=next(steps) if outcome is None else outcome
        result=judgements[digest]
        retained=[]
        review_reasons=[]
        removed=removed_positions.get(digest,set())
        candidate_start=len(candidates)
        if action=='DELETE':
            if o and o['retail_box_status']=='PRESENT':
                for other_digest,other in judgements.items():
                    observed=other.get('observation') or {}
                    if (other_digest==digest or other['decision']!='KEEP' or observed.get('retail_box_status')!='PRESENT'):continue
                    retained=[{k:r[k] for k in ('pool','index','url','sha256')} for r in inventory['occurrences'] if r['sha256']==other_digest and r['target_type']=='image_slot'][:1]
                    if retained:break
                if not retained:action='REVIEW';reason='LAST_RETAIL_BOX_EVIDENCE'
        positions=[r for r in inventory['occurrences'] if r['sha256']==digest and r['target_type']=='image_slot']
        if not positions:
            positions=[r for r in inventory['occurrences'] if r['sha256']==digest and r['target_type']=='description_image']
        references=[r for r in inventory['occurrences'] if r['sha256']==digest and r['target_type']=='sku_reference']
        if positions and 'global_style_rules' in job:
            positions.extend(r for r in inventory['occurrences'] if r['sha256']==digest and
                             r['target_type']=='description_image' and r not in positions)
        if positions:
            for reference in references:
                if reference['sku_row_index'] in invalid_sku_rows and (not scheduled or asset or twin):
                    candidates.append(dict(remedy_id='V2_REF_'+reference['id'],item_id='V2_REF_'+reference['id'],action='WEB_DEFER',
                        target={'sku_row_index':reference['sku_row_index'],'source_occurrence_id':reference['id']},
                        source={'type':'V2_VISION','sha256':digest,'url':reference['url']},checks={},evidence_ids=['full_ai_judgements.json'],v2_contract=True,reason_codes=['SKU_MAPPING_UNRESOLVED']))
        if not positions and references:
            if (asset or twin) and any(r['sku_row_index'] in invalid_sku_rows for r in references):
                action='REVIEW';reason='SKU_MAPPING_UNRESOLVED';asset=None;twin=None
            if asset or twin:
                for url in dict.fromkeys(r['url'] for r in references):
                    reference=next(r for r in references if r['url']==url)
                    positions.append(dict(id='SKU_'+str(next_sku_index).zfill(3),pool='sku',index=next_sku_index,
                        url=url,v2_append_sku=True,v2_source_occurrence_id=reference['id']))
                    next_sku_index+=1
            elif action!='KEEP':
                for reference in references:
                    candidates.append(dict(remedy_id='V2_REF_'+reference['id'],item_id='V2_REF_'+reference['id'],action='WEB_DEFER',
                        target={'sku_row_index':reference['sku_row_index'],'source_occurrence_id':reference['id']},
                        source={'type':'V2_VISION','sha256':digest,'url':reference['url']},checks={},evidence_ids=['full_ai_judgements.json'],v2_contract=True,
                        reason_codes=[reason] if reason else result['reason_codes'] or ['SKU_REFERENCE_UNRESOLVED']))
        for occurrence in positions:
            target={k:occurrence[k] for k in ('pool','index')};target['image_id']=occurrence['id']
            deferred_reference=bool(asset or twin) and target['pool']=='sku' and occurrence['url'] in unresolved_reference_urls
            row=dict(remedy_id='V2_'+occurrence['id'],item_id='V2_'+occurrence['id'],action='WEB_DEFER' if action=='REVIEW' or deferred_reference else action,
                target=target,source={'type':'V2_VISION','sha256':digest,'url':occurrence['url'],'original_sha256':digest},checks={},
                evidence_ids=['full_ai_judgements.json'],v2_contract=True,reason_codes=[reason] if reason else result['reason_codes'])
            if deferred_reference:row['reason_codes']=['SKU_MAPPING_UNRESOLVED']
            if occurrence.get('v2_append_sku'):
                row.update(v2_append_sku=True,v2_source_occurrence_id=occurrence['v2_source_occurrence_id'])
            if action=='DELETE' and retained:row['source']['retained_references']=deepcopy(retained)
            if asset and not deferred_reference:
                row['candidate_asset']=dict(asset,pool=target['pool'],index=target['index'])
                row['source']['sha256']=asset['sha256']
            if twin and not deferred_reference:
                row['source'].update(type='V2_VISUAL_TWIN',sha256=twin['candidate_sha256'],url=twin['replacement_url'],original_url=occurrence['url'],version_evidence='full_visual_versions.json')
                row['reason_codes']=['EXISTING_CLEAN_VERSION_PRIORITY']
            if row['action'] not in {'KEEP','WEB_DEFER'}:
                from mye_c_automation.model_config import review_models
                row['checks']={'vision_bound':True,'rights_authorized':options['rights']=='OWNED_OR_LICENSED','quality_passed':bool(asset or twin) if action!='DELETE' else len(result['models'])==1 and tuple(result['models'])==review_models(result['models'])}
                proofs.append(deepcopy(row))
            candidates.append(row)
        if confirmed_only and preflight is not None:
            from .global_styles import removal_report
            has_target=any(row.get('candidate_asset') or row['action']=='REPLACE_TWIN'
                           for row in candidates[candidate_start:])
            report_asset=asset if not twin else {'sha256':twin['candidate_sha256']}
            report=removal_report(preflight[digest],removed if has_target else set(),report_asset,reason,
                                  candidate_overlay_scans.get(digest) if has_target else None)
            watermark_results[digest]=report
            review_reasons=[value for value in report.get('overlay_review_reasons',[])
                            if action!='REVIEW' or value!=reason]
            if report['status'] in {'MATCHED_NOT_REMOVED','PARTIALLY_REMOVED'}:
                review_reasons.append('KNOWN_WATERMARK_REMAINS')
            if review_reasons:
                review_id='V2_WATERMARK_'+digest
                candidates.append(dict(remedy_id=review_id,item_id=review_id,action='WEB_DEFER',
                    target=dict(source_sha256=digest,occurrence_ids=content['occurrence_ids']),
                    source=dict(type='WATERMARK_RESIDUAL_REVIEW'),checks={},v2_contract=True,
                    evidence_ids=['watermark_preflight.json','v2_quality.json'],
                    reason_codes=review_reasons))
        selected_observation=deepcopy(o)
        if asset and action in {'REMOVE_TEXT','AI_REGENERATE'}:
            from mye_c_automation.ai_judge.image_action_decision import mark_disposition
            selected_observation['watermarks']=[m for m in selected_observation.get('watermarks',[]) if mark_disposition(m)!='REMOVABLE' or (confirmed_only and action=='REMOVE_TEXT' and m['watermark_id'] not in removed)]
        chosen=inventory['contents'][twin['candidate_sha256']] if twin else content
        if twin:selected_observation=deepcopy(judgements[twin['candidate_sha256']]['observation'])
        decision='KEEP' if twin or asset and action in {'REMOVE_TEXT','AI_REGENERATE'} else action
        if whole_image_overlay_scan and review_reasons and decision=='KEEP':
            decision='REVIEW'
        if decision=='KEEP' and selected_observation:
            approved_observations[digest]=selected_observation
        records.append(dict(sha256=twin['candidate_sha256'] if twin else asset['sha256'] if asset else digest,url=twin['replacement_url'] if twin else content['urls'][0],image_id=chosen['occurrence_ids'][0],observation=selected_observation,decision=decision,width=chosen['width'],height=chosen['height']))
    for occurrence in inventory['occurrences']:
        if occurrence['sha256'] is None:
            records.append(dict(sha256='MISSING_'+occurrence['id'],url=occurrence.get('url'),image_id=occurrence['id'],observation=None,decision='REVIEW',width=0,height=0))
            target={'image_id':occurrence['id'],'pool':occurrence.get('pool'),'index':occurrence.get('index')}
            reason='SOURCE_UNAVAILABLE'
            if scheduled and occurrence['target_type']=='sku_reference':
                target['sku_row_index']=occurrence['sku_row_index']
                if not occurrence.get('url'):reason='SKU_REFERENCE_MISSING'
            candidates.append(dict(remedy_id='V2_MISSING_'+occurrence['id'],item_id='V2_MISSING_'+occurrence['id'],action='WEB_DEFER',target=target,source={},checks={},evidence_ids=['full_inventory.json'],reason_codes=[reason]))
    if scheduled:
        from mye_c_automation.sku_assignment import packaging
        selection=dict(scope='EXISTING_SKU_IMAGE_REFERENCES',assignments={},row_assignments=[],
                       selected_sku_images=[],reason_codes=[])
        has_box=any(o['retail_box_status']=='PRESENT' for o in approved_observations.values())
        mismatches={}
        for reference in inventory['occurrences']:
            if reference['target_type']!='sku_reference' or reference['sha256'] not in approved_observations:continue
            index=reference['sku_row_index'];sku=product['skus'][index]
            kind=packaging(sku.get('skuName',sku.get('name','')))
            observed=approved_observations[reference['sha256']]['retail_box_status']
            if (kind=='without_box' and observed!='ABSENT') or (kind=='with_box' and has_box and observed!='PRESENT'):
                mismatches[index]=reference
        if mismatches and policy.permits('SKU_ASSIGN'):
            originals=[r for r in records if judgements.get(r['sha256'],{}).get('decision')=='KEEP']
            proposed=select_v2(product,originals,allow_snapshot_rows=policy.config.get('allow_snapshot_sku_rows') is True)
            sku_indices={str(sku_ids[index]):index for index in mismatches if index not in invalid_sku_rows}
            located_rows={row['index']:row for row in proposed['row_assignments']}
            for image in proposed['selected_sku_images']:
                sku_id=image['target_sku_id']
                index=sku_indices.get(sku_id) if sku_id is not None else (image['target_sku_locator'] or {}).get('index')
                if index not in mismatches:continue
                kind=packaging(mismatches[index]['sku_name'])
                required='PRESENT' if kind=='with_box' else 'ABSENT'
                if image['source_retail_box_status']!=required or image['url']==mismatches[index]['url']:continue
                if sku_id is not None:
                    selection['assignments'][sku_id]=image['url']
                else:
                    selection['row_assignments'].append(located_rows[index])
                selection['selected_sku_images'].append(image)
                mismatches.pop(index)
        for index,reference in mismatches.items():
            candidates.append(dict(remedy_id='SCHEDULE_SKU_'+reference['id'],item_id=reference['id'],action='WEB_DEFER',
                target={'sku_row_index':index},source={},checks={},evidence_ids=['full_ai_judgements.json'],
                reason_codes=['SKU_IMAGE_PACKAGING_MISMATCH']))
        images=product.get('images') or {}
        if images.get('detail') == []:
            candidates.append(dict(remedy_id='SCHEDULE_STRUCTURE',item_id='SCHEDULE_STRUCTURE',action='WEB_DEFER',
                target={},source={},checks={},evidence_ids=['audit_product.json'],reason_codes=['EXISTING_IMAGE_STRUCTURE_REQUIRES_REVIEW']))
    else:
        selection=select_v2(product,records,allow_snapshot_rows=policy.config.get('allow_snapshot_sku_rows') is True)
    atomic_json(root/'v2_sku_selection.json',selection)
    sku_candidate=None
    if selection['assignments'] or selection['row_assignments']:
        row=dict(remedy_id='V2_SKU',item_id='V2_SKU',action='SKU_ASSIGN',target={'sku_ids':list(selection['assignments'])},source={'type':'V2_SKU','sha256':canonical_state_hash(product)},checks={'vision_bound':True,'quality_passed':True},evidence_ids=['v2_sku_selection.json'],assignments=selection['assignments'],sku_pool_urls=[r['url'] for r in selection['selected_sku_images']],v2_contract=True)
        if selection['row_assignments']:
            row.update(row_assignments=deepcopy(selection['row_assignments']),target={'sku_row_indices':[r['index'] for r in selection['row_assignments']]})
            row['checks']['snapshot_rows_bound']=True
        candidates.append(row);proofs.append(deepcopy(row))
        sku_candidate=row
    if selection['reason_codes'] and product.get('skus'):
        candidates.append(dict(remedy_id='V2_SKU_DEFER',item_id='V2_SKU_DEFER',action='WEB_DEFER',target={},source={},checks={},evidence_ids=['v2_sku_selection.json'],reason_codes=selection['reason_codes']))
    for row in candidates:
        if row['action']!='DELETE':continue
        references=[r for r in inventory['occurrences'] if r['sha256']==row['source']['sha256'] and r['target_type']=='sku_reference']
        if not references:continue
        ids=[product['skus'][r['sku_row_index']].get('skuId',product['skus'][r['sku_row_index']].get('id')) for r in references]
        if (policy.permits('SKU_ASSIGN') and all(type(value) in (str,int) and str(value).strip() and str(value) in selection['assignments'] for value in ids)):
            row['source']['sku_replacements']={str(value):selection['assignments'][str(value)] for value in ids}
        elif policy.permits('SKU_ASSIGN') and all(any(bound['index']==ref['sku_row_index'] for bound in selection['row_assignments']) for ref in references):
            row['source']['snapshot_sku_replacements']=[deepcopy(bound) for bound in selection['row_assignments'] if any(ref['sku_row_index']==bound['index'] for ref in references)]
        else:row.update(action='WEB_DEFER',reason_codes=['SKU_REFERENCE_REQUIRES_REPLACEMENT'])
    unresolved=[]
    for row in candidates:
        if sku_candidate and policy.permits('SKU_ASSIGN') and row.get('reason_codes')==['SOURCE_UNAVAILABLE']:
            occurrence=next((r for r in inventory['occurrences'] if r['id']==row.get('target',{}).get('image_id')),None)
            if occurrence and occurrence['target_type']=='sku_reference' and not occurrence.get('url'):
                index=occurrence['sku_row_index'];sku=product['skus'][index];sku_id=sku.get('skuId',sku.get('id'))
                replacement=selection['assignments'].get(str(sku_id))
                if replacement is None:
                    replacement=next((r['url'] for r in selection['row_assignments'] if r['index']==index),None)
                if replacement:
                    # An absent old reference is resolved by an independently
                    # selected, source-bound replacement. A failed nonempty
                    # image URL is never treated as reviewed by this branch.
                    sku_candidate['source'].setdefault('resolved_missing_references',[]).append(dict(
                        source_occurrence_id=occurrence['id'],sku_row_index=index,replacement_url=replacement))
                    continue
        if (sku_candidate and policy.permits('DELETE') and policy.permits('SKU_ASSIGN') and row['action']=='WEB_DEFER' and
            row.get('reason_codes')==['SKU_REFERENCE_UNRESOLVED'] and judgements.get(row.get('source',{}).get('sha256'),{}).get('decision')=='DELETE'):
            index=row['target']['sku_row_index'];sku=product['skus'][index];sku_id=sku.get('skuId',sku.get('id'))
            if type(sku_id) in (str,int) and str(sku_id) in selection['assignments'] and selection['assignments'][str(sku_id)]!=row['source']['url']:
                sku_candidate['source'].setdefault('reference_deletions',[]).append(dict(sku_id=str(sku_id),sku_row_index=index,
                    source_occurrence_id=row['target']['source_occurrence_id'],source_sha256=row['source']['sha256'],source_url=row['source']['url']))
                continue
            bound=next((entry for entry in selection['row_assignments'] if entry['index']==index and entry['url']!=row['source']['url']),None)
            if bound:
                sku_candidate['source'].setdefault('snapshot_reference_deletions',[]).append(dict(sku_row_index=index,source_occurrence_id=row['target']['source_occurrence_id'],source_sha256=row['source']['sha256'],source_url=row['source']['url']))
                continue
        unresolved.append(row)
    candidates=unresolved
    for pool in ('main','detail','sku'):
        deletions=[r for r in candidates if r['action']=='DELETE' and r['target']['pool']==pool]
        if pool=='sku' and (selection['assignments'] or selection['row_assignments']) and policy.permits('SKU_ASSIGN'):continue
        if deletions and len(deletions)>=len(product.get('images',{}).get(pool,[])):
            for row in deletions:
                row.update(action='WEB_DEFER',reason_codes=['DELETE_WOULD_EMPTY_POOL'])
            proofs=[r for r in proofs if r['remedy_id'] not in {d['remedy_id'] for d in deletions}]
    blocked_hashes={r.get('source',{}).get('original_sha256',r.get('source',{}).get('sha256')) for r in candidates if r['action']=='WEB_DEFER' and r.get('v2_contract')}
    for row in candidates:
        if row['action']=='DELETE' and row['source'].get('original_sha256',row['source']['sha256']) in blocked_hashes:
            row.update(action='WEB_DEFER',reason_codes=['CONTENT_GROUP_PARTIALLY_DEFERRED'])
    from mye_c_automation.title_generation import prepare_title
    if recheck_sources:
        for row in candidates:
            if row['action'] not in {'KEEP','WEB_DEFER'} and not (
                    row['action']=='REMOVE_TEXT' and row['source'].get('original_sha256') in recheck_sources):
                row.update(action='WEB_DEFER',reason_codes=['OUTSIDE_WATERMARK_RECHECK'])
    else:
        candidates.extend(prepare_title(root,job,policy,judge=getattr(inspector,'judge',None)))
    proofs=[deepcopy(row) for row in candidates if row.get('v2_contract') and row['action'] not in {'KEEP','WEB_DEFER'}]
    atomic_json(root/'v2_quality.json',dict(items=quality,**({'watermark_results':watermark_results} if confirmed_only else {})))
    atomic_json(root/'v2_action_proofs.json',{'source_product_sha256':canonical_state_hash(product),'candidates':proofs})
    return compile_auto_plan(root,job,candidates,policy)

def validate_candidate(row):
    if row.get('title_generation'):
        from mye_c_automation.title_generation import validate_title_candidate
        return validate_title_candidate(row)
    checks=row.get('checks',{})
    if row['action'] not in {'DELETE','REMOVE_TEXT','AI_REGENERATE','SKU_ASSIGN','REPLACE_TWIN'}:raise ValueError('V2_ACTION')
    if not checks.get('vision_bound') or not checks.get('quality_passed'):raise ValueError('V2_PROOF_INCOMPLETE')
    if row['action'] in {'REMOVE_TEXT','AI_REGENERATE'} and not checks.get('rights_authorized'):raise ValueError('RIGHTS_NOT_AUTHORIZED')
    if row['action'] in {'REMOVE_TEXT','AI_REGENERATE'} and not row.get('candidate_asset'):raise ValueError('V2_ASSET_REQUIRED')
    return row

def verify(root,row,product,*,watermark_memo=None):
    root=Path(root);read=lambda n:json.loads((root/n).read_text(encoding='utf-8'))
    job=read('job.json');inventory,results=verify_audit(root,job);validate_candidate(row)
    if job.get('watermark_sources') and (row['action']!='REMOVE_TEXT'
            or row['source'].get('original_sha256') not in job['watermark_sources']):
        raise ValueError('OUTSIDE_WATERMARK_RECHECK')
    proposed={k:v for k,v in row.items() if k not in {'decision','automation_policy_sha256'}}
    proof=read('v2_action_proofs.json')
    if proof['source_product_sha256']!=canonical_state_hash(product) or proposed not in proof['candidates']:raise ValueError('V2_PROOF_UNBOUND')
    if row.get('title_generation'):
        from mye_c_automation.title_generation import verify_title
        return verify_title(root,row,product)
    if row['action']=='SKU_ASSIGN':
        if row['assignments']!=read('v2_sku_selection.json')['assignments']:raise ValueError('V2_SKU_UNBOUND')
        if row.get('row_assignments',[])!=read('v2_sku_selection.json').get('row_assignments',[]):raise ValueError('V2_SKU_ROWS_UNBOUND')
        if row.get('row_assignments'):
            from mye_c_automation.snapshot_sku import validate_assignments
            validate_assignments(product,row['row_assignments'])
        if row.get('sku_pool_urls')!=[r['url'] for r in read('v2_sku_selection.json')['selected_sku_images']]:raise ValueError('V2_SKU_POOL_UNBOUND')
        for deletion in row['source'].get('reference_deletions',[]):
            occurrence=next((r for r in inventory['occurrences'] if r['id']==deletion['source_occurrence_id'] and r['target_type']=='sku_reference'),None)
            sku=product['skus'][deletion['sku_row_index']]
            if (not occurrence or occurrence['sha256']!=deletion['source_sha256'] or occurrence['url']!=deletion['source_url'] or
                str(sku.get('skuId',sku.get('id')))!=deletion['sku_id'] or results[occurrence['sha256']]['decision']!='DELETE'):
                raise ValueError('V2_REFERENCE_DELETION_UNBOUND')
        for deletion in row['source'].get('snapshot_reference_deletions',[]):
            occurrence=next((r for r in inventory['occurrences'] if r['id']==deletion['source_occurrence_id'] and r['target_type']=='sku_reference' and r['sku_row_index']==deletion['sku_row_index']),None)
            if not occurrence or occurrence['sha256']!=deletion['source_sha256'] or occurrence['url']!=deletion['source_url'] or results[occurrence['sha256']]['decision']!='DELETE' or not any(entry['index']==deletion['sku_row_index'] and entry['url']!=deletion['source_url'] for entry in row.get('row_assignments',[])):raise ValueError('V2_REFERENCE_DELETION_UNBOUND')
        return
    target=row['target']
    if row.get('v2_append_sku'):
        occ=next((r for r in inventory['occurrences'] if r['id']==row.get('v2_source_occurrence_id') and r['target_type']=='sku_reference' and r['url']==row['source'].get('original_url',row['source']['url'])),None)
        if target.get('pool')!='sku':raise ValueError('V2_REFERENCE_POOL_INVALID')
    else:occ=next((r for r in inventory['occurrences'] if r['id']==target['image_id'] and r.get('pool')==target['pool'] and r.get('index')==target['index']),None)
    if not occ:raise ValueError('V2_DECISION_UNBOUND')
    watermark_preflight=read('watermark_preflight.json')['items'][occ['sha256']] if (root/'watermark_preflight.json').exists() else None
    confirmed_only=job.get('watermark_policy')=='confirmed_styles_v1'
    if confirmed_only and watermark_preflight is None:
        raise ValueError('GLOBAL_STYLE_PREFLIGHT_REQUIRED')
    if row['action']=='REPLACE_TWIN':
        from .ai_judge.staged_vision import WHOLE_IMAGE_COVERAGE
        whole_image_overlay_scan=job.get('watermark_coverage')==WHOLE_IMAGE_COVERAGE
        if confirmed_only and not whole_image_overlay_scan and watermark_preflight['decision'] in {'KEEP','REMOVE_TEXT','REVIEW'}:
            raise ValueError('GLOBAL_STYLE_TWIN_NOT_AUTHORIZED')
        from mye_c_automation.visual_versions import compare_versions, clean_candidate, VERSION
        versions=read('full_visual_versions.json');twin=versions['matches'].get(occ['sha256'])
        if (versions.get('schema')!=VERSION or not twin or twin['candidate_sha256']!=row['source']['sha256'] or twin['replacement_url']!=row['source']['url']):raise ValueError('V2_TWIN_UNBOUND')
        source=inventory['contents'][occ['sha256']];candidate=inventory['contents'][twin['candidate_sha256']]
        if 'global_style_rules' in job:
            twin_preflight=read('watermark_preflight.json')['items'][twin['candidate_sha256']]
            if twin_preflight['decision']!='KEEP':
                raise ValueError('V2_TWIN_STYLE_REVIEW_REQUIRED')
            if whole_image_overlay_scan:
                _confirmed_twin_scope(source['file'],candidate['file'],watermark_preflight,twin_preflight)
        if watermark_preflight is not None and watermark_preflight['plan']:
            from mye_c_automation.ai_judge.staged_vision import effective
            planned=_watermark_execution_observation(effective(root,occ['sha256'],results[occ['sha256']]),job)
            if watermark_preflight['decision']!='REMOVE_TEXT' or _has_watermark_protection(planned):
                raise ValueError('WATERMARK_PREFLIGHT_UNBOUND')
            _check_watermark_scope(source['file'],candidate['file'],planned)
        if sha256(source['file'])!=occ['sha256'] or sha256(candidate['file'])!=twin['candidate_sha256'] or not clean_candidate(results[twin['candidate_sha256']],candidate):raise ValueError('V2_TWIN_SOURCE_CHANGED')
        observation=results[occ['sha256']]['observation']
        if whole_image_overlay_scan:
            observation=dict(observation,watermarks=watermark_preflight['regional_decisions'])
        elif watermark_preflight is not None and watermark_preflight.get('plan'):
            observation=effective(root,occ['sha256'],results[occ['sha256']])
        if not compare_versions(source['file'],candidate['file'],observation)['verified']:raise ValueError('V2_TWIN_ALIGNMENT_FAILED')
        return
    requested=results[occ['sha256']]['decision']
    if confirmed_only and watermark_preflight:
        requested=watermark_preflight['decision']
    if (requested=='REVIEW' and watermark_preflight is not None
            and watermark_preflight.get('reason')=='WATERMARK_REVIEW_RESOLVED'):
        from mye_c_automation.ai_judge.staged_vision import effective
        if effective(root,occ['sha256'],results[occ['sha256']])['decision']!='REMOVE_TEXT':
            raise ValueError('WATERMARK_PREFLIGHT_UNBOUND')
        requested='REMOVE_TEXT'
    if requested!=row['action']:
        attempts=read('v2_quality.json')['items']
        fallback=(not confirmed_only and requested=='REMOVE_TEXT' and row['action']=='AI_REGENERATE' and
            any(q.get('source_sha256')==occ['sha256'] and q.get('action')=='REMOVE_TEXT' and q.get('ok') is False for q in attempts) and
            any(q.get('source_sha256')==occ['sha256'] and q.get('action')=='AI_REGENERATE' and q.get('ok') is True and q.get('candidate_sha256')==row.get('candidate_asset',{}).get('sha256') for q in attempts))
        if not fallback:raise ValueError('V2_DECISION_UNBOUND')
    source=inventory['contents'][occ['sha256']]
    if sha256(source['file'])!=occ['sha256']:raise ValueError('V2_ORIGINAL_CHANGED')
    if row['action']=='DELETE' and row['source'].get('sku_replacements'):
        assignments=read('v2_sku_selection.json')['assignments']
        if any(assignments.get(key)!=url for key,url in row['source']['sku_replacements'].items()):raise ValueError('V2_DELETE_SKU_REPLACEMENT_UNBOUND')
    if row['action']=='DELETE' and row['source'].get('snapshot_sku_replacements'):
        assignments=read('v2_sku_selection.json').get('row_assignments',[])
        if any(entry not in assignments for entry in row['source']['snapshot_sku_replacements']):raise ValueError('V2_DELETE_SKU_REPLACEMENT_UNBOUND')
    if row['action']!='DELETE':
        asset=row['candidate_asset'];path=(root/asset['path']).resolve()
        if not path.is_relative_to(root.resolve()) or sha256(path)!=asset['sha256']:raise ValueError('V2_ASSET_CHANGED')
        checked=next((q for q in read('v2_quality.json')['items'] if q.get('ok') is True and q['source_sha256']==occ['sha256'] and q['candidate_sha256']==asset['sha256']),None)
        if not checked:raise ValueError('V2_QUALITY_UNBOUND')
        repair=checked['repair']
        from mye_c_automation.ai_judge.staged_vision import effective
        bound_observation=effective(root,occ['sha256'],results[occ['sha256']])
        audited_observation=bound_observation
        if requested=='REMOVE_TEXT':
            bound_observation=_watermark_execution_observation(bound_observation,job)
        if watermark_preflight is not None and requested=='REMOVE_TEXT' and bound_observation.get('schema_version')=='image-review.staged-v1':
            if confirmed_only:
                bound_observation=dict(bound_observation,watermarks=watermark_preflight['regional_decisions'],preserve_regions=[])
            elif watermark_preflight['decision']!='REMOVE_TEXT' or not watermark_preflight['plan']:
                raise ValueError('WATERMARK_PREFLIGHT_UNBOUND')
            if checked.get('route')=='residual' and not confirmed_only:
                from mye_c_automation.ai_judge.image_quality_v2 import residual_observation
                parent_sha=repair.get('residual_parent_sha256')
                parent=next((q for q in read('v2_quality.json')['items'] if q.get('source_sha256')==occ['sha256']
                             and q.get('candidate_sha256')==parent_sha and q.get('route') in ('local','ocr')
                             and q.get('quality_status')=='FAIL_WATERMARK_REMAINS' and q.get('ok') is False),None)
                if not parent or not parent_sha:
                    raise ValueError('RESIDUAL_SOURCE_UNBOUND')
                parent_path=Path(parent['repair']['output_path']).resolve()
                if not parent_path.is_relative_to(root.resolve()) or sha256(parent_path)!=parent_sha:
                    raise ValueError('RESIDUAL_SOURCE_UNBOUND')
                feedback=residual_observation(parent['repair'].get('execution_observation',bound_observation),parent)
                if not feedback:
                    raise ValueError('RESIDUAL_FEEDBACK_UNBOUND')
                _check_watermark_scope(source['file'],parent_path,bound_observation)
                _check_watermark_scope(parent_path,path,feedback,residual=True)
            else:
                _check_watermark_scope(source['file'],path,bound_observation)
        if (watermark_preflight is not None and requested=='REMOVE_TEXT'
            and bound_observation.get('schema_version')=='image-review.staged-v1') or (
                requested=='REMOVE_TEXT' and job.get('watermark_geometry')=='library_keep_only'):
            if _has_watermark_protection(bound_observation):
                from mye_c_automation.image_repairs_v2 import protected_region_comparison
                if protected_region_comparison(source['file'],path,
                        _frozen_protection(bound_observation,repair))['changed_pixels']:
                    raise ValueError('WATERMARK_PLAN_PROTECTION_CHANGED')
        from mye_c_automation.image_repairs_v2 import TEXT_BLUR
        if checked.get('route')=='text_blur' or repair.get('algorithm')==TEXT_BLUR:
            import numpy as np
            from mye_c_automation.image_repairs_v2 import deterministic_quality, pixels, text_blur_mask
            from mye_c_automation.watermark_processing.pixel_binding import bind_text, load_mask
            original=pixels(source['file'])
            execution,_=bind_text(original,audited_observation)
            execution=_watermark_execution_observation(execution,job)
            h,w=original.shape[:2]
            mask_path=Path(repair['mask_path']).resolve()
            expected_mask,_=text_blur_mask((w,h),execution,job['image_options'])
            if (checked.get('route')!='text_blur' or repair.get('algorithm')!=TEXT_BLUR or
                not mask_path.is_relative_to(root.resolve()) or repair.get('execution_observation')!=execution or
                not np.array_equal(load_mask(mask_path),expected_mask) or
                not deterministic_quality(source['file'],path,mask_path)['ok']):
                raise ValueError('V2_TEXT_BLUR_UNVERIFIED')
        if 'pixel_binding' in checked:
            from mye_c_automation.image_repairs_v2 import pixels
            from mye_c_automation.watermark_processing.pixel_binding import bind_text, pixel_digest, retained_strokes
            original_pixels=pixels(source['file'])
            _,bindings=bind_text(original_pixels,audited_observation)
            if ([binding.receipt() for binding in bindings]!=checked['pixel_binding']
                    or pixel_digest(path)!=checked['candidate_pixel_sha256']
                    or retained_strokes(pixels(path),bindings,source=original_pixels)):
                raise ValueError('V2_PIXEL_BINDING_UNVERIFIED')
        if repair.get('algorithm')=='CROSS_IMAGE_LAMA':
            from mye_c_automation.watermark_processing.cross_image import verify_proof
            verify_proof(root,repair,bound_observation,inventory,read('v2_quality.json')['items'])
        if repair.get('ocr_fallback'):
            from mye_c_automation.watermark_processing.ocr_fallback import verify_fallback
            verify_fallback(root,repair,source['file'],bound_observation)
        if repair.get('mask_path') and sha256(repair['mask_path'])!=repair['mask_sha256']:raise ValueError('V2_MASK_CHANGED')
        from mye_c_automation.watermark_processing.translucent import ALGORITHM, verify_protection
        protection_evidence=bound_observation
        if repair.get('algorithm') == ALGORITHM:
            protection_evidence=audited_observation
            verify_protection(source['file'],path,repair['mask_path'],protection_evidence,repair)
        if repair.get('protection_overlap_trial'):
            from mye_c_automation.image_repairs_v2 import protected_region_comparison
            actual=protected_region_comparison(source['file'],path,protection_evidence,repair.get('mask_path'))
            if (checked.get('protection_review_status')!='PASS' or checked.get('protected_region_comparison')!=actual or
                repair.get('protected_region_comparison')!=actual):raise ValueError('V2_PROTECTION_COMPARISON_UNBOUND')
            comparison_path=Path(checked.get('protection_comparison_path','')).resolve()
            if (not comparison_path.is_relative_to(root.resolve()) or
                sha256(comparison_path)!=checked.get('protection_comparison_sha256') or
                json.loads(comparison_path.read_text(encoding='utf-8'))!=actual):raise ValueError('V2_PROTECTION_COMPARISON_CHANGED')
        if 'global_style_rules' in job and requested=='REMOVE_TEXT':
            from .global_styles import verify_pixels,source_store_name
            if 'source_store' in watermark_preflight and watermark_preflight['source_store']!=job.get('watermark_store',source_store_name(product)):
                raise ValueError('WATERMARK_SOURCE_STORE_CHANGED')
            if confirmed_only and 'positions' not in repair:raise ValueError('GLOBAL_STYLE_POSITIONS_REQUIRED')
            aligned_logos=None
            if any(position.get('method') in ('ALIGNED_LOGO','COMPLEMENTARY_SAME_VIEW_REGIONS') and position.get('ok') is True
                   for position in repair.get('positions',[])):
                from .aligned_logo_repair import AlignedLogoRepair
                if checked.get('aligned_logo_review') is not True:
                    raise ValueError('ALIGNED_LOGO_QUALITY_UNBOUND')
                aligned_logos=AlignedLogoRepair(inventory,json.loads((root/'watermark_preflight.json').read_bytes())['items'],
                                                job['image_options'])
            local_replay=None
            if repair.get('parent_candidate_sha256'):
                from .local_watermark_pass import LocalMethodReplay
                local_replay=LocalMethodReplay(inventory,read('watermark_preflight.json')['items'],job['global_style_rules'])
                parent_result = _local_candidates(root,job).get(occ['sha256'])
                if not parent_result or parent_result[1]['final_sha256'] != repair['parent_candidate_sha256']:
                    raise ValueError('LOCAL_CANDIDATE_EVIDENCE_CHANGED')
            verify_pixels(source['file'],path,repair,watermark_preflight,job['global_style_rules'],
                          watermark_memo=watermark_memo,aligned_logos=aligned_logos,local_replay=local_replay,
                          preserve_regions=(results[occ['sha256']].get('observation') or {}).get('preserve_regions',[]))
        if repair.get('module_result_path'):
            receipt=Path(repair['module_result_path']).resolve()
            if not receipt.is_relative_to(root.resolve()) or sha256(receipt)!=repair.get('module_result_sha256'):raise ValueError('V2_MODULE_RECEIPT_CHANGED')
            processing=json.loads(receipt.read_text(encoding='utf-8'))
            if (processing.get('processing_status')!='PROCESSED' or processing.get('input_sha256')!=occ['sha256'] or
                processing.get('output_sha256')!=asset['sha256']):raise ValueError('V2_MODULE_RECEIPT_UNBOUND')
            for mask_path,digest in processing['mask_sha256'].items():
                file=Path(mask_path).resolve()
                if not file.is_relative_to(root.resolve()) or sha256(file)!=digest:raise ValueError('V2_MODULE_RECEIPT_MASK_CHANGED')


def protected_snapshot(snapshot):
    """Compare all non-image business fields; record server time separately."""
    value=deepcopy(snapshot);value.pop('images',None);value.pop('updatedAt',None)
    for sku in value.get('skus') or []:
        for field in ('skuImageUrl','imageUrl','image'):sku.pop(field,None)
    return json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False)


def verify_content(directory,plan,writer):
    """Read back approved bytes and all protected fields; no OCR or new edits."""
    from mye_c_automation.final_state import validate_final_snapshot
    root=Path(directory);read=lambda n:json.loads((root/n).read_text(encoding='utf-8'))
    before=read('audit_product.json');after=writer.product(plan['pid']);expected=read('expected_after.json')
    atomic_json(root/'independent_after.json',after)
    structural=validate_final_snapshot(after,context={'before':before,'plan':plan,'saved_readback':True})
    description_ok=('descriptionJson' in expected)==('descriptionJson' in after) and type(expected.get('descriptionJson')) is type(after.get('descriptionJson')) and expected.get('descriptionJson')==after.get('descriptionJson')
    if 'TITLE_REWRITE' in plan.get('automation',{}).get('actions',[]):
        from mye_c_automation.product_state import generated_title_readback_preserved
        description_ok=('descriptionJson' in expected)==('descriptionJson' in after) and generated_title_readback_preserved(expected.get('descriptionJson'),after.get('descriptionJson'),source_title=before.get('titleEn'),saved_title=expected.get('titleEn'))
    items=[];decisions=read('auto_decisions.json')['items']
    for row in decisions:
        if row.get('decision')!='AUTO_SAFE':continue
        observed=[]
        try:
            target=row['target'];action=row['action']
            if action in {'REMOVE_TEXT','AI_REGENERATE','REPLACE_TWIN'}:
                position=plan['post_actions'].get('target_positions',{}).get(target['image_id'],target)
                if position['pool']=='description':
                    if action=='REPLACE_TWIN':
                        from mye_c_automation.description_images import body_image_nodes
                        from mye_c_automation.image_content_plan import content_changes
                        deleted,_=content_changes(plan)
                        index=target['index']-sum(r['index']<target['index'] and r['url'] in deleted for r in body_image_nodes(before.get('descriptionJson')))
                        url=next(r['url'] for r in body_image_nodes(after.get('descriptionJson')) if r['index']==index)
                    else:
                        from mye_c_automation.image_content_plan import uploaded_from_snapshot
                        pairs=zip(plan['post_actions'].get('uploads',[]),uploaded_from_snapshot(before,plan,after))
                        url=next(u for ref,u in pairs if ref['pool']=='description' and ref['index']==target['index'])
                else:url=after['images'][position['pool']][position['index']]
                data=writer.fetch_image(url);digest=hashlib.sha256(data).hexdigest()
                approved=row['source']['sha256'] if action=='REPLACE_TWIN' else row['candidate_asset']['sha256']
                ok=digest==approved
                observed.append(dict(url=url,observed_sha256=digest,expected_sha256=approved))
            elif action=='DELETE':
                ok=description_ok if target['pool']=='description' else after['images'][target['pool']]==expected['images'][target['pool']]
                for retained in row['source'].get('retained_references',[]):
                    index=retained['index']-sum(r.get('decision')=='AUTO_SAFE' and r['action']=='DELETE' and r['target'].get('pool')==retained['pool'] and r['target'].get('index',-1)<retained['index'] for r in decisions)
                    url=after['images'][retained['pool']][index]
                    approved=next((r['candidate_asset']['sha256'] for r in decisions if r.get('decision')=='AUTO_SAFE' and r['action'] in {'REMOVE_TEXT','AI_REGENERATE'} and r['target'].get('pool')==retained['pool'] and r['target'].get('index')==retained['index']),retained['sha256'])
                    data=writer.fetch_image(url)
                    digest=hashlib.sha256(data).hexdigest()
                    observed.append(dict(url=url,observed_sha256=digest,expected_sha256=approved))
                    ok=ok and digest==approved
            elif action=='TITLE_REWRITE':
                from mye_c_automation.title_generation import verify_title
                approved=verify_title(root,row,before)
                ok=after.get('titleEn')==expected.get('titleEn')==approved['titleEn']
            elif action=='SKU_ASSIGN':
                lookup={str(s.get('skuId',s.get('id'))):s for s in after.get('skus',[])}
                resolved={str(s.get('skuId',s.get('id'))):s for s in expected.get('skus',[])}
                reference=lambda s:s.get('skuImageUrl') or s.get('imageUrl') or s.get('image')
                # The approved plan binds source URLs; the executor resolves
                # uploads and replacement mappings before saving the SKU row.
                ok=all(reference(lookup[k])==reference(resolved[k]) for k in row['assignments'])
                if row.get('row_assignments'):
                    ok=ok and all(reference(after['skus'][entry['index']])==reference(expected['skus'][entry['index']]) for entry in row['row_assignments'])
            else:ok=False
            items.append({'remedy_id':row['remedy_id'],'ok':ok,'scope':'V2_APPROVED_BYTES_AND_REFERENCE_READBACK','readback':observed})
        except (KeyError,IndexError,OSError,ValueError):items.append({'remedy_id':row['remedy_id'],'ok':False,'readback':observed})
    protected_after=deepcopy(after)
    title_exact=after.get('titleEn')==expected.get('titleEn')
    if 'TITLE_REWRITE' in plan.get('automation',{}).get('actions',[]) and title_exact and expected.get('titleEn')==plan['desired'].get('titleEn'):
        if 'titleEn' in before:protected_after['titleEn']=before['titleEn']
        else:protected_after.pop('titleEn',None)
    if (plan.get('post_actions',{}).get('content_groups') or 'TITLE_REWRITE' in plan.get('automation',{}).get('actions',[])) and description_ok and 'descriptionJson' in before:protected_after['descriptionJson']=deepcopy(before['descriptionJson'])
    protected_exact=protected_snapshot(before)==protected_snapshot(protected_after)
    metadata_changes=[dict(field='updatedAt',before=before.get('updatedAt'),after=after.get('updatedAt'),before_present='updatedAt' in before,after_present='updatedAt' in after)] if ('updatedAt' in before)!=('updatedAt' in after) or before.get('updatedAt')!=after.get('updatedAt') else []
    def sku_references(snapshot):return [{key:row[key] for key in ('skuImageUrl','imageUrl','image') if key in row} for row in snapshot.get('skus') or []]
    sku_references_exact=sku_references(after)==sku_references(expected)
    inventory=read('full_inventory.json');expected_hashes={url:digest for digest,c in inventory['contents'].items() for url in c['urls']}
    receipts=root/'upload_receipts.json'
    if receipts.exists():
        for receipt in read('upload_receipts.json').get('uploads',[]):expected_hashes[receipt['url']]=receipt['sha256']
    image_readback=[];downloaded={}
    def check_image(pool,index,url,sku_id=None):
        digest=expected_hashes.get(url);observed=None;error=None
        try:
            if url not in downloaded:downloaded[url]=hashlib.sha256(writer.fetch_image(url)).hexdigest()
            observed=downloaded[url]
        except (OSError,ValueError,KeyError,TypeError,RuntimeError) as exc:error=type(exc).__name__
        image_readback.append(dict(pool=pool,index=index,url=url,sku_id=sku_id,expected_sha256=digest,observed_sha256=observed,ok=digest is not None and observed==digest,error=error))
    for pool in ('main','detail','sku'):
        for index,url in enumerate((after.get('images') or {}).get(pool,[])):check_image(pool,index,url)
    from mye_c_automation.plan_v2 import is_scheduled_image_plan
    if plan.get('post_actions',{}).get('content_groups') or is_scheduled_image_plan(plan):
        from mye_c_automation.description_images import body_image_nodes
        for row in body_image_nodes(after.get('descriptionJson')):check_image('description',row['index'],row['url'])
    for index,sku in enumerate(after.get('skus') or []):
        url=sku.get('skuImageUrl') or sku.get('imageUrl') or sku.get('image')
        if url:check_image('sku_reference',index,url,sku.get('skuId',sku.get('id')))
    byte_ok=all(row['ok'] for row in image_readback)
    result=dict(ok=structural['ok'] and description_ok and protected_exact and title_exact and sku_references_exact and byte_ok and after.get('images')==expected.get('images') and all(i['ok'] for i in items),items=items,structure=structural,description_exact=description_ok,protected_fields_exact=protected_exact,title_exact=title_exact,server_metadata_changes=metadata_changes,sku_references_exact=sku_references_exact,image_readback=image_readback,independent_snapshot_sha256=sha256(root/'independent_after.json'))
    atomic_json(root/'content_validation.json',result);return result
