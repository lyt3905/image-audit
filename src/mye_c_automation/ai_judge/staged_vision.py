"""Versioned phase contracts derived from canonical business enums, no I/O client."""
from copy import deepcopy
import hashlib,json
from pathlib import Path
from jsonschema import Draft202012Validator
from .structured_output import load_v2_schema

VERSION='image-review.staged-v1'
WHOLE_IMAGE_COVERAGE='whole_image_v1'
INITIAL=('decision','visual_class','retail_box_status','sku_suitability','abstain','reason')
MARK_FIELDS=('watermark_id','group_id','action','kind','owner','content_type','bbox','polygon')

def phase_schema(phase, *, whole_image_overlay_scan=False):
    if phase=='blind_read':
        position=dict(type='integer',minimum=1)
        reading=dict(type='object',additionalProperties=False,required=['position','status','text'],
                     properties=dict(position=position,status=dict(enum=['READABLE','UNREADABLE','UNCERTAIN']),
                                     text=dict(type='string',maxLength=160)))
        return dict(type='object',additionalProperties=False,required=['readings'],
                    properties=dict(readings=dict(type='array',minItems=1,maxItems=8,items=reading)))
    old=load_v2_schema();properties=old['properties']
    if phase=='initial':props={k:deepcopy(properties[k]) for k in INITIAL}
    else:
        mark=deepcopy(properties['watermarks']['items'])
        mark['properties']={k:v for k,v in mark['properties'].items() if k in MARK_FIELDS}
        mark['required']=[k for k in MARK_FIELDS if k not in {'bbox','polygon'}];mark.pop('allOf',None)
        if phase=='planning':
            mark['properties']['action']['enum']=['KEEP','REMOVE_TEXT','REVIEW']
        marks=dict(type='array',maxItems=256,items=mark)
        if phase=='planning':
            protected=deepcopy(properties['preserve_regions']);protected['maxItems']=256
            protected['items']['additionalProperties']=False
            protected['items']['properties']['scope']['enum']=['EXACT_REGION']
            props=dict(watermarks=marks,preserve_regions=protected,reason=deepcopy(properties['reason']))
        elif phase=='quality':
            from .image_quality_v2 import CHECKS
            props=dict(decision=dict(enum=['MATCH','MISMATCH','UNCERTAIN']),abstain=dict(type='boolean'),
                checks=dict(type='object',properties={k:dict(type='boolean') for k in sorted(CHECKS)},required=sorted(CHECKS),additionalProperties=False),
                residual_watermarks=marks,reason=deepcopy(properties['reason']))
        else:raise ValueError('UNKNOWN_VISION_PHASE')
    if whole_image_overlay_scan and phase in {'initial', 'quality'}:
        props['overlay_scan'] = dict(
            type='object', required=['status', 'regions'], additionalProperties=False,
            properties={
                'status': {'enum': ['NONE', 'PRESENT', 'UNCERTAIN']},
                'regions': dict(type='array', maxItems=64, items=dict(
                    type='object', required=['bbox', 'content_type'], additionalProperties=False,
                    properties={
                        'bbox': deepcopy(properties['watermarks']['items']['properties']['bbox']),
                        'content_type': {'enum': ['TEXT', 'LOGO', 'GRAPHIC', 'TEXT_AND_GRAPHIC']},
                    },
                )),
            },
        )
    props['reason']['maxLength']=600
    required = list(props)
    if phase == 'planning':
        props['initial_watermark_review_resolved'] = {'type':'boolean'}
        props['translucent_text'] = {
            'type': 'object', 'additionalProperties': False,
            'properties': {
                'watermark_id': {'type': 'string', 'minLength': 1, 'maxLength': 128},
                'text': {'type': 'string', 'minLength': 3, 'maxLength': 64},
            },
            'required': ['watermark_id', 'text'],
        }
    return dict(type='object',properties=props,required=required,additionalProperties=False)

def phase_prompt(phase, *, confirmed_only=False, whole_image_overlay_scan=False):
    text=(Path(__file__).resolve().parents[1]/'prompts'/('vision_'+phase+'.staged.md')).read_text(encoding='utf-8')
    if confirmed_only and phase=='initial':
        text+='\nFor this job, approved watermark styles are matched separately after initial review. Return KEEP for an otherwise usable image; report seller watermarks separately in overlay_scan when supplied by the schema. Do not request repair, deletion or review solely because of watermarks. Still assess independent product, packaging and advertising issues.'
    elif confirmed_only and phase=='quality':
        text+='\nFor this job, evaluate the checks.overlay_removed flag and residual_watermarks only at the supplied repair_observation.watermarks positions. Other lettering, including skipped positions, must remain unchanged. Check preservation across the entire supplied image.'
    elif phase in {'initial','planning'}:
        policy=(Path(__file__).resolve().parents[1]/'prompts'/'watermark_policy.staged.md').read_text(encoding='utf-8')
        text+='\n\n'+policy
    if whole_image_overlay_scan and phase in {'initial', 'quality'}:
        scan_image = 'original product image' if phase == 'initial' else 'CANDIDATE, including positions outside the repair scope and skipped positions'
        text += (
            f'\nIndependently scan the entire {scan_image} for readable added seller or marketplace overlays. '
            'Include corner marks, large translucent or diagonal marks, repeated overlays, seller handles, and separate seller logos. '
            'Visible independent seller logos count even without readable text. Preserve factory artwork, manufacturer branding, product and packaging print, product specifications, and creator credits. '
            'Report overlay_scan.status PRESENT when a seller overlay is visible, UNCERTAIN when assessment or seller role is genuinely uncertain, and NONE when no seller overlay or credible candidate is visible. '
            'In overlay_scan.regions include each visible or suspected instance when it can be located, with tight normalized [left,top,right,bottom] bounds in the full image and its content_type. '
            'Use an empty regions array for NONE or when the location cannot be established. Never guess coordinates.'
        )
        if phase == 'quality' and confirmed_only:
            text += ' A remaining overlay outside the repair scope changes overlay_scan but does not change the outcome of the targeted repair checks.'
    schema=phase_schema(phase,whole_image_overlay_scan=whole_image_overlay_scan)
    return text+'\nOUTPUT_JSON_SCHEMA:\n'+json.dumps(schema,ensure_ascii=False,separators=(',',':'))

def validate_phase(phase,row,*,whole_image_overlay_scan=False):
    schema=phase_schema(phase,whole_image_overlay_scan=whole_image_overlay_scan)
    errors=list(Draft202012Validator(schema).iter_errors(row))
    if errors:raise ValueError('SCHEMA_VALIDATION_FAILED:'+(';'.join('/'.join(map(str,e.absolute_path))+':'+str(e.validator) for e in errors[:8])))
    if phase=='blind_read':
        for reading in row['readings']:
            if (reading['status']=='READABLE') != bool(reading['text'].strip()):
                raise ValueError('BLIND_READ_TRANSCRIPTION_CONFLICT')
        return row
    if 'overlay_scan' in row:
        from .image_action_decision import region
        scan=row['overlay_scan']
        if scan['status']=='NONE' and scan['regions']:
            raise ValueError('BUSINESS_VALIDATION_FAILED:OVERLAY_SCAN_CONTRADICTION')
        for located in scan['regions']:
            region(located)
    if phase!='initial':
        from .image_action_decision import region
        from mye_c_automation.watermark_processing.contracts import check_polygon
        marks=row.get('watermarks',row.get('residual_watermarks',[]));ids=set()
        if any(mark['action']=='REMOVE_TEXT' and (
            mark['owner'] in {'MANUFACTURER','PRODUCT','PACKAGING','CREATOR'} or
            mark['kind'] in {'MANUFACTURER_LOGO','PRODUCT_PRINT','PACKAGING_PRINT','MODEL_TEXT',
                             'CREATOR_CREDIT','NORMAL_PHOTO_TEXT','UNKNOWN_TEXT'}
        ) for mark in marks):
            raise ValueError('BUSINESS_VALIDATION_FAILED:PROTECTED_REMOVAL_CONFLICT')
        for mark in marks:
            check_polygon(mark)
            if mark['watermark_id'] in ids:raise ValueError('BUSINESS_VALIDATION_FAILED:DUPLICATE_MARK_ID')
            ids.add(mark['watermark_id'])
        for p in row.get('preserve_regions',[]):check_polygon(p)
        if phase == 'planning' and 'translucent_text' in row:
            hint = row['translucent_text']
            if not any(m['watermark_id'] == hint['watermark_id'] and m['action'] == 'REMOVE_TEXT'
                       and m['content_type'] == 'TEXT' for m in marks):
                raise ValueError('BUSINESS_VALIDATION_FAILED:TRANSLUCENT_TARGET_UNBOUND')
        if phase=='quality':
            if row['decision']=='MATCH' and (row['abstain'] or not all(row['checks'].values()) or marks):raise ValueError('BUSINESS_VALIDATION_FAILED:QUALITY_CONTRADICTION')
            if marks and (row['checks']['overlay_removed'] or any(m['action']!='REMOVE_TEXT' for m in marks)):raise ValueError('BUSINESS_VALIDATION_FAILED:RESIDUAL_CONTRADICTION')
    return row

def bind_initial(row,item):
    validate_phase('initial',row,whole_image_overlay_scan=item.get('whole_image_overlay_scan',False))
    return dict(deepcopy(row),schema_version=VERSION,task_type='image_action_decision',item_id=item['id'],image_id=item['id'],
        image_sha256=item['sha256'],image_type=item['image_type'],evidence_ids=deepcopy(item['evidence_ids']))

def execution_marks(marks):
    # This is executor configuration, not a fabricated model observation/score.
    return [dict(deepcopy(m),repair_mode='REGION') if m['action']=='REMOVE_TEXT'
            else dict(deepcopy(m),action='KEEP') for m in marks]

def planned_observation(initial, planning, approved_matches=()):
    observed = deepcopy(initial)
    observed.update(watermarks=execution_marks(planning['watermarks']),
                    preserve_regions=deepcopy(planning['preserve_regions']))
    if 'translucent_text' in planning:
        observed['translucent_text'] = deepcopy(planning['translucent_text'])
    if (initial['decision']=='REVIEW' and not initial['abstain'] and approved_matches
            and planning.get('initial_watermark_review_resolved') is True):
        marks=planning['watermarks']
        approved_ids={'LIBRARY_'+hit['sample_id'] for hit in approved_matches}
        removals=[mark for mark in marks if mark['action']=='REMOVE_TEXT']
        if (any(mark['watermark_id'] in approved_ids for mark in marks)
                and not any(mark['action']=='REVIEW' for mark in marks)
                and all(mark['watermark_id'] in approved_ids for mark in removals)):
            observed['decision']='REMOVE_TEXT' if removals else 'KEEP'
    return observed


def decide(client,item,context):
    from mye_c_automation.model_config import review_models
    try:
        response=client.request_vision_phase('initial',item,context);raw=response['result'];observed=bind_initial(raw,item)
        action=raw['decision'] if not raw['abstain'] else 'REVIEW'
        return dict(decision=action,observation=observed,results=[deepcopy(raw)],staged_evidence=response,policy_adjustments=[],models=list(review_models(client.models)),
            decision_authority='MODEL',confidence_policy='NOT_REQUESTED',normalized_results=[deepcopy(raw)],field_differences={},geometry_differences={},
            reason_codes=['VISION_UNRESOLVED'] if action=='REVIEW' else [],second_model_called=False)
    except (ValueError,OSError,KeyError,TypeError) as exc:
        return dict(decision='REVIEW',observation=None,results=[],models=list(review_models(client.models)),reason_codes=['STAGED_INITIAL_FAILED:'+str(exc)],
            policy_adjustments=[],decision_authority='MODEL',confidence_policy='NOT_REQUESTED',second_model_called=False)

def plan(client,source,observation,directory,context,*,matches=None):
    from mye_c_automation.job_manager import atomic_json
    from mye_c_automation.candidate_quality import sha256
    root=Path(directory);root.mkdir(parents=True,exist_ok=True)
    if sha256(source)!=observation['image_sha256']:raise ValueError('STAGED_SOURCE_CHANGED')
    item=dict(id=observation['item_id'],sha256=observation['image_sha256'],image_type=observation['image_type'],local=str(source),evidence_ids=observation['evidence_ids'])
    context=dict(context,_initial_observation={k:observation[k] for k in INITIAL})
    if matches:
        context['_approved_watermark_matches']=matches
    result=client.request_vision_phase('planning',item,context)
    validate_phase('planning',result['result'])
    if matches:
        from mye_c_automation.watermark_library import merge_matches
        raw=result['result']
        result=dict(result,model_result=raw,approved_matches=matches,result=merge_matches(raw,matches))
        validate_phase('planning',result['result'])
    if sha256(source)!=item['sha256']:raise ValueError('STAGED_SOURCE_CHANGED')
    atomic_json(root/'response.json',result)
    derived = planned_observation(observation, result['result'],matches or ())
    atomic_json(root/'observation.json',derived)
    atomic_json(root/'binding.json',dict(source_sha256=item['sha256'],initial_sha256=fingerprint(observation),response_sha256=sha256(root/'response.json'),observation_sha256=sha256(root/'observation.json')))
    return derived


def overlay_covered(region, positions):
    """Associate model review locations with independently approved boxes."""
    left,top,right,bottom=region['bbox']
    area=(right-left)*(bottom-top)
    for position in positions:
        if position.get('action')!='KEEP' and position.get('content_type','TEXT')!=region['content_type']:
            continue
        x0,y0,x1,y1=position['bbox']
        overlap=max(0,min(right,x1)-max(left,x0))*max(0,min(bottom,y1)-max(top,y0))
        if overlap>=.60*area:
            return True
    return False


def unconfirmed_overlays(scan, positions):
    """Return review-only locations and a reason that survives unlocated findings."""
    if not scan or scan['status']=='UNCERTAIN':
        regions=(scan or {}).get('regions',[])
        unconfirmed=[row for row in regions if not overlay_covered(row,positions)]
        if regions and not unconfirmed and any(overlay_covered(row,[p for p in positions if p.get('action')=='KEEP']) for row in regions):
            return [],None
        return unconfirmed,'OVERLAY_DETECTION_UNCERTAIN'
    if scan['status']=='NONE':
        return [],None
    unconfirmed=[row for row in scan['regions'] if not overlay_covered(row,positions)]
    return unconfirmed,'UNCONFIRMED_WATERMARK' if unconfirmed or not scan['regions'] else None


def prepare_watermark_decisions(root,inventory,results,client,context,*,discover_unresolved=False,global_rules=None,confirmed_only=False,whole_image_overlay_scan=False,source_store='',local_matches=None):
    """Freeze regional decisions for original bytes before any image remediation."""
    from cv2 import error as MatchError
    from mye_c_automation.budget_manager import BudgetExceeded
    from mye_c_automation.job_manager import atomic_json
    from mye_c_automation.watermark_library import load_library, match

    root=Path(root)
    library_error=None
    try:
        library=load_library() if global_rules is None else []
    except (OSError,ValueError,KeyError,TypeError) as exc:
        library=[];library_error=str(exc)
    templates=cache=None
    if global_rules is not None and local_matches is None:
        from mye_c_automation.global_styles import matches
        from mye_c_automation.watermark_matching import MatchCache, ReferenceTemplates
        templates=ReferenceTemplates()
        if confirmed_only and discover_unresolved and global_rules:
            try:
                cache=MatchCache(root.parent/'shared_watermark_match_cache',global_rules,source_store)
            except OSError:
                pass

    contents=inventory['contents']
    reusable_styles={r['style'] for r in global_rules or () if r.get('status','active')=='active'
                     and not r['source_only']}
    preferred={r['style'] for r in global_rules or () if r.get('status','active')=='active' and
               (r['source'] in contents or (source_store and r.get('source_store')==source_store))}
    first_full=None
    if confirmed_only and whole_image_overlay_scan and not source_store:
        first_full=next((digest for digest in contents if not results[digest].get('excluded_from_recheck')),None)

    def match_confirmed(content,scope):
        options=dict(search_other_styles=confirmed_only,source_store=source_store,templates=templates,cache=cache)
        if scope:
            hits=matches(content['file'],global_rules,preferred_styles=scope,**options)
            if hits:
                return hits,scope
        return matches(content['file'],global_rules,**options),None

    def preferred_scope():
        shortlist=preferred & reusable_styles
        if confirmed_only and whole_image_overlay_scan and shortlist and shortlist!=reusable_styles:
            return tuple(sorted(shortlist))
        return None

    def images():
        if local_matches is not None or not confirmed_only or not global_rules or len(global_rules)<150 or len(contents)<4:
            for digest in contents:
                yield digest,None
            return
        from concurrent.futures import ThreadPoolExecutor
        from itertools import islice
        if first_full is not None:
            yield first_full,None
        with ThreadPoolExecutor(max_workers=2) as workers:
            remaining=(digest for digest in contents if digest!=first_full)
            while batch:=list(islice(remaining,2)):
                scope=preferred_scope()
                futures={digest:workers.submit(match_confirmed,contents[digest],scope) for digest in batch
                         if not results[digest].get('excluded_from_recheck')}
                for digest in batch:
                    yield digest,futures.get(digest)

    entries={};files=[]
    for digest,future in images():
        content=contents[digest]
        result=results[digest]
        initial=result.get('observation')
        entry=dict(decision=result['decision'],regions=dict(REMOVE_TEXT=0,KEEP=0,REVIEW=0),
                   regional_decisions=[],reason=None,plan=None)
        entries[digest]=entry
        if result.get('excluded_from_recheck'):
            entry.update(reason='OUTSIDE_WATERMARK_RECHECK',approved_matches=[],overlay_review_reason=None)
            continue
        if library_error and result['decision'] in {'REMOVE_TEXT','DELETE','AI_REGENERATE'}:
            entry.update(decision='REVIEW',reason='WATERMARK_LIBRARY_UNAVAILABLE:'+library_error)
            continue
        try:
            from mye_c_automation.global_styles import protected_positions
            if global_rules is None:
                hits=match(content['file'],library)
            elif local_matches is not None:
                hits=local_matches[digest]
                if isinstance(hits,Exception):
                    raise hits
            else:
                if future is not None:
                    hits,scope=future.result()
                else:
                    hits,scope=match_confirmed(content,None if digest==first_full else preferred_scope())
                if scope:
                    entry['match_search_styles']=list(scope)
            protected=protected_positions(content['file'],global_rules or (),source_store) if confirmed_only else []
        except (OSError,ValueError,MatchError) as exc:
            entry.update(decision='REVIEW',reason='WATERMARK_TEMPLATE_MATCH_FAILED:'+str(exc))
            continue
        if confirmed_only:
            from mye_c_automation.watermark_library import merge_matches
            from mye_c_automation.global_styles import BLIND_PROTOCOL, removable_positions
            if protected:
                hits=removable_positions(hits,protected)
                entry['protected_matches']=protected
            preferred.update(hit['style'] for hit in hits)
            if any(r.get('repair_protocol')==BLIND_PROTOCOL for r in global_rules or []):
                entry['source_store']=source_store
                if hits and all(h.get('repair_protocol')==BLIND_PROTOCOL for h in hits):
                    owners={h['source_store'] for h in hits if h['source_store']}
                    if not source_store and len(owners)>1 and not any(r.get('global_reuse') for r in global_rules or ()):
                        entry.update(decision='REVIEW',reason='WATERMARK_STORE_AMBIGUOUS',
                                     approved_matches=[],overlay_scan=(initial or {}).get('overlay_scan'),
                                     overlay_review_reason='WATERMARK_STORE_AMBIGUOUS')
                        continue
                    entry.update(repair_protocol=BLIND_PROTOCOL,matched_store=source_store or next(iter(owners),''),
                                 store_evidence='source_metadata_and_pixels' if source_store else 'visual_template')
            elif any(r.get('repair_protocol')=='gcc-blind-v1' for r in global_rules or []):
                entry['source_store']=source_store
                if hits and all(h['style']=='gcc-diagonal' for h in hits) and (source_store=='gcc-model-store' or len(hits)>=2):
                    entry.update(repair_protocol='gcc-blind-v1',matched_store='gcc-model-store',
                                 store_evidence='source_metadata_and_pixels' if source_store else 'repeated_visual_template')
            entry['match_version']=2
            entry['approved_matches']=hits
            marks=merge_matches({'watermarks':[]},hits)['watermarks']
            entry['regional_decisions']=marks
            entry['regions']['REMOVE_TEXT']=len(marks)
            entry['reason']='KNOWN_WATERMARK_MATCHED' if hits else 'NO_KNOWN_WATERMARK_MATCH'
            if result['decision'] in {'KEEP','REMOVE_TEXT'} and initial and not initial.get('abstain'):
                entry['decision']='REMOVE_TEXT' if hits else 'KEEP'
            elif hits and result['decision'] in {'DELETE','AI_REGENERATE'}:
                entry.update(decision='REVIEW',reason='WATERMARK_TEMPLATE_DECISION_CONFLICT')
            if whole_image_overlay_scan:
                scan=(initial or {}).get('overlay_scan')
                unconfirmed,review_reason=unconfirmed_overlays(scan,hits+protected)
                from mye_c_automation.global_styles import unapproved_diagonals
                pending=unapproved_diagonals(content['file'],global_rules or [],source_store,hits+protected)
                if pending:
                    entry['pending_style_positions']=pending
                    unconfirmed=[r for r in unconfirmed if not overlay_covered(r,pending)]+pending
                    review_reason=review_reason or 'UNCONFIRMED_WATERMARK'
                entry['overlay_scan']=scan
                entry['overlay_review_reason']=review_reason
                entry['regions']['REVIEW']=len(unconfirmed)
                marks.extend(dict(row,action='REVIEW',kind='STORE_WATERMARK',owner='UNKNOWN',
                                  watermark_id=f'DISCOVERY_{index}',group_id=f'DISCOVERY_{index}')
                             for index,row in enumerate(unconfirmed))
                if review_reason and entry['decision']!='REMOVE_TEXT':
                    entry.update(decision='REVIEW',reason=review_reason)
            continue
        if hits:
            entry['approved_matches']=hits
            if result['decision'] in {'DELETE','AI_REGENERATE'} or (
                    result['decision']=='KEEP' and any(hit['action']=='REMOVE_TEXT' for hit in hits)):
                entry.update(decision='REVIEW',reason='WATERMARK_TEMPLATE_DECISION_CONFLICT')
                continue
        discovery_only=discover_unresolved and result['decision']=='REVIEW'
        if (result['decision']!='REMOVE_TEXT' and not discovery_only) or not initial or initial.get('schema_version')!=VERSION:
            continue
        folder=root/'v2_candidates'/digest/'planning'
        try:
            prepared=plan(client,content['file'],initial,folder,context,matches=hits)
            response=json.loads((folder/'response.json').read_text(encoding='utf-8'))['result']
            for mark in response['watermarks']:
                action=mark['action']
                if action=='REMOVE_TEXT' and mark['owner'] not in {'OWN_STORE','THIRD_PARTY_STORE'}:
                    action='REVIEW'
                if global_rules is not None and action=='REMOVE_TEXT' and not any(
                        mark['watermark_id']=='LIBRARY_'+hit['sample_id'] for hit in hits):
                    action='REVIEW'
                entry['regions'][action]+=1
                entry['regional_decisions'].append(dict(mark,action=action))
            entry['model_reason']=response['reason']
            counts=entry['regions']
            if (discovery_only and prepared['decision']=='REVIEW') or counts['REVIEW'] or not response['watermarks']:
                entry.update(decision='REVIEW',reason='WATERMARK_DECISION_UNRESOLVED')
            elif not counts['REMOVE_TEXT']:
                entry.update(decision='KEEP',reason='WATERMARK_PLAN_KEEP_ALL')
            elif discovery_only and prepared['decision']=='REMOVE_TEXT':
                entry.update(decision='REMOVE_TEXT',reason='WATERMARK_REVIEW_RESOLVED')
            entry['plan']=str((folder/'observation.json').relative_to(root).as_posix())
            files.extend((folder/name).relative_to(root).as_posix() for name in
                         ('binding.json','observation.json','response.json'))
        except (ValueError,OSError,KeyError,TypeError,BudgetExceeded) as exc:
            entry.update(decision='REVIEW',reason='WATERMARK_PLANNING_FAILED:'+str(exc))
    atomic_json(root/'watermark_preflight.json',dict(schema='watermark-preflight/v1',items=entries))
    return entries,['watermark_preflight.json',*files]

def fingerprint(value):return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

def effective(root,digest,result):
    from mye_c_automation.candidate_quality import sha256
    observed=result.get('observation');folder=Path(root)/'v2_candidates'/digest/'planning'
    if not observed or observed.get('schema_version')!=VERSION or not folder.exists():return observed
    read=lambda n:json.loads((folder/n).read_text(encoding='utf-8'))
    binding=read('binding.json');response=read('response.json');derived=read('observation.json')
    if (binding['source_sha256']!=digest or binding['initial_sha256']!=fingerprint(observed) or binding['response_sha256']!=sha256(folder/'response.json')
        or binding['observation_sha256']!=sha256(folder/'observation.json')):raise ValueError('STAGED_PLAN_UNBOUND')
    validate_phase('planning',response['result'])
    if 'approved_matches' in response:
        from mye_c_automation.watermark_library import merge_matches
        validate_phase('planning',response['model_result'])
        if merge_matches(response['model_result'],response['approved_matches'])!=response['result']:
            raise ValueError('WATERMARK_TEMPLATE_PLAN_CHANGED')
    expected = planned_observation(observed, response['result'],response.get('approved_matches',()))
    if derived!=expected:raise ValueError('STAGED_PLAN_CHANGED')
    return derived
