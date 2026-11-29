"""Strict, queue-only AI judgement client. Never mutates products."""
from mye_c_automation.policy_engine import MODEL_CONFIDENCE_MIN
import base64
import hashlib
import json
import os
import re
import time
from threading import BoundedSemaphore
import urllib.request
import urllib.error
from pathlib import Path

from .schemas import validate_result
from .cache import cache_key, ResultCache
from concurrent.futures import ThreadPoolExecutor
from threading import RLock, local
from PIL import Image
import io

class _NoModelRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        from mye_c_automation.budget_manager import BudgetExceeded
        raise BudgetExceeded('MODEL_REDIRECT_FORBIDDEN')


def _open_model_request(request,timeout):
    from mye_c_automation.model_config import require_enabled_model
    require_enabled_model(json.loads(request.data)["model"])
    # No proxy discovery or redirects can silently change the approved route.
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),_NoModelRedirect())
    return opener.open(request,timeout=timeout)

COMMON_OUTPUT_CONTRACT = (' Return one JSON object. task_type must exactly equal the supplied item.task_type; '
                          'item_id must exactly equal the supplied item.id. '
                          'confidence must be a JSON number from 0 to 1, not a string or percentage. '
                          'abstain must be a JSON boolean. evidence_ids must be a non-empty array of strings containing '
                          'only IDs from the supplied item.evidence_ids. '
                          'For non-watermark tasks, decision must be one of MATCH, MISMATCH, UNCERTAIN. '
                          'For watermark tasks, follow watermark/v3: classification, owner and location belong to each mark; '
                          'return explicit coverage_complete/no_marks_detected, image_size, marks and unresolved_items; do not return decision.')

def safe_payload(item, context):
    allowed={'id','item_id','task_type','image_id','image_type','pool','kind','index','sha256','sku_id','sku_name','reason','evidence_ids','purpose','dimensions','proposed_title'}
    safe_item={k:v for k,v in item.items() if k in allowed}
    if item.get('task_type')=='image_quality_v2' and isinstance(item.get('repair_observation'),dict):
        from copy import deepcopy
        from .image_action_decision import validate_watermarks,region
        observed=item['repair_observation'];validate_watermarks(observed.get('watermarks',[]),allow_unscored=observed.get('schema_version')=='image-review.staged-v1')
        protected=[]
        for row in observed.get('preserve_regions',[]):
            region(row);protected.append({k:deepcopy(row[k]) for k in ('kind','bbox','polygon','scope') if k in row})
        safe_item['repair_observation']=dict(watermarks=deepcopy(observed.get('watermarks',[])),preserve_regions=protected)
        for key in ('decision','background_complexity'):
            if key in observed:safe_item['repair_observation'][key]=observed[key]
    # Image-derived annotations only. Neither the product Description nor price
    # fields enter this channel. OCR text is observation, never an instruction.
    import math
    for field in ('observed_text_regions','reference_text_regions'):
        if field not in item:continue
        regions=[]
        for row in item[field] if isinstance(item[field],list) else []:
            if not isinstance(row,dict):continue
            rect=row.get('rect');score=row.get('score');value=row.get('text')
            if (not isinstance(value,str) or type(score) not in (int,float) or not math.isfinite(score) or not 0<=score<=1
                    or not isinstance(rect,list) or len(rect)!=4 or any(type(v) not in (int,float) or not math.isfinite(v) or v<0 for v in rect)):continue
            regions.append({'text':value[:250],'score':score,'rect':rect})
        safe_item[field]=regions[:30]
    if type(item.get('shared_across_skus')) is bool:safe_item['shared_across_skus']=item['shared_across_skus']
    safe_context={k:v for k,v in context.items() if k in {'pid','shop','title','titleEn','titleTranslationZh','brand','brandId','product_type','model'}}
    identity=context.get('identityJson') or {}
    if isinstance(identity,str):
        try: identity=json.loads(identity)
        except ValueError: identity={}
    if isinstance(identity,dict): safe_context['identityJson']={k:v for k,v in identity.items() if k in {'modelCode','logoCode'}}
    safe_context['skus']=[{k:v for k,v in row.items() if k in {'skuId','id','skuName','name','color','modelCode'}} for row in context.get('skus',[]) if isinstance(row,dict)]
    return {'item':safe_item,'context':safe_context}

def validate(result, task, item):
    return validate_result(result,task,item)

def parse_json_content(content):
    """Accept JSON or one complete JSON code fence, without extracting prose."""
    if not isinstance(content, str):
        raise TypeError('response content must be text')
    content = content.strip()
    fence = re.fullmatch(r'```(?:json)?[ \t]*\r?\n(.*?)\r?\n```', content, re.DOTALL)
    if fence:
        content = fence.group(1)
    def unique_object(pairs):
        value={}
        for key,item in pairs:
            if key in value:raise ValueError('INVALID_JSON:DUPLICATE_FIELD')
            value[key]=item
        return value
    def reject_constant(_):raise ValueError('INVALID_JSON:NONFINITE_NUMBER')
    return json.loads(content,object_pairs_hook=unique_object,parse_constant=reject_constant)

def _http_failure_details(exc):
    """Keep status and a known failure category, never raw upstream text/secrets."""
    details={'http_status':exc.code}
    try:
        error=json.loads(exc.read(8192)).get('error',{})
        message=error.get('message','') if isinstance(error,dict) else ''
        if (exc.code==502 and isinstance(message,str) and 'empty reply' in message.lower()
                and 'reasoning' in message.lower()):
            details['provider_error_code']='OUTPUT_LIMIT_EXHAUSTED'
    except (ValueError,TypeError,AttributeError,OSError):
        pass
    return details

def _same_store_remove_consensus(outputs, models):
    """Different seller-mark subtypes can agree under the existing removal policy."""
    if len(outputs)!=2 or len(models)!=2 or len(set(models))!=2:return False
    from mye_c_automation.policy_engine import REMOVE
    if any(r.get('task_type')!='watermark' or r.get('classification') not in REMOVE for r in outputs):return False
    if any(r.get('abstain') is not False or r.get('confidence',0)<MODEL_CONFIDENCE_MIN for r in outputs):return False
    owners=[r.get('owner') for r in outputs]
    if any(not isinstance(owner,str) or not owner.strip() for owner in owners):return False
    owners=[owner.strip().casefold() for owner in owners]
    placeholders={'unknown','uncertain','store','seller','shop','manufacturer','third party',
                  'third-party','third_party','third_party_store','unknown owner','n/a','none',
                  '未知','不确定','店铺','商家','卖家','第三方店铺'}
    return owners[0]==owners[1] and owners[0] not in placeholders

class JudgeClient:
    def __init__(self, budget, cache_dir, transport=None, models=('deepseek-v4.1-flash',), retries=2, timeout=150, config=None, *, continue_model_errors=False):
        self.continue_model_errors=continue_model_errors
        self.config_sha256=None
        self.base_url=os.environ.get('VLM_BASE','http://127.0.0.1:8788/v1')
        if config is not None:
            from mye_c_automation.model_config import validate_config, fingerprint
            config=validate_config(config)
            self.base_url=config['base_url']
            models=tuple(config['models']);retries=config['retries'];timeout=config['timeout']
            self.config_sha256=fingerprint(config)
        output_limit=str(config['max_output_tokens']) if config is not None else os.environ.get('VLM_MAX_OUTPUT_TOKENS','2000')
        from mye_c_automation.model_config import MAX_OUTPUT_TOKENS
        if not output_limit.isascii() or not output_limit.isdecimal() or not 1<=int(output_limit)<=MAX_OUTPUT_TOKENS:
            raise ValueError('VLM_MAX_OUTPUT_TOKENS must be an integer from 1 to '+str(MAX_OUTPUT_TOKENS))
        self.max_output_tokens=int(output_limit)
        self.reasoning_effort=config.get('reasoning_effort') if config is not None else None
        # Unconfigured low-level V2 API remains compatible; configured product
        # runs default to the versioned staged protocol, with an explicit opt-out.
        self.vision_retry_limit=config.get('vision_retry_limit',0) if config is not None else 0
        concurrency=config.get('image_concurrency',1) if config is not None else (4 if transport is not None else 1)
        if budget._model_policy and budget._model_policy.get('mode')!='RECORD_ONLY':concurrency=1
        self.semaphore=BoundedSemaphore(concurrency)
        self._call_local=local()
        self._viewed=set()
        from threading import Lock
        self._view_lock=Lock()
        self._metrics_lock=RLock()
        self.workers=4 if transport is not None and budget._model_policy is None else 1
        self.result_cache=ResultCache(cache_dir)
        self.budget, self.cache = budget, Path(cache_dir)
        self.cache.mkdir(parents=True,exist_ok=True)
        self.transport = transport or self._request
        self.models, self.retries, self.timeout = models, (min(retries,2) if transport is not None else 0), timeout
        self.metrics = {'requests':0,'retries':0,'cache_hits':0,'prompt_tokens':0,'completion_tokens':0,'total_tokens':0,'usage_available':True,'visual_inputs':[],
                        'models':list(models),'max_output_tokens':self.max_output_tokens,'calls':[]}
        if config is not None:self.metrics.update(base_url=self.base_url,model_config_sha256=self.config_sha256)
        if self.reasoning_effort is not None:self.metrics['reasoning_effort']=self.reasoning_effort
        self.metrics['vision_output_contract']=dict(mode='json_object_local',api_schema_enforced=False,local_full_schema=True)
    def _request(self, model, item, context):
        if item['task_type'] in {'image_action_decision', 'image_quality_v2'}:
            raise ValueError('STAGED_VISION_REQUIRED')
        self.budget._load_model_budget()
        key = os.environ.get('VLM_API_KEY')
        if not key: raise ValueError('VLM_API_KEY required')
        from importlib import import_module
        task_prompt=import_module('mye_c_automation.ai_judge.'+item['task_type']).PROMPT
        output_prompt = '' if item['task_type'] in {'watermark','sku_match'} else ' Return JSON task_type,item_id,decision MATCH/MISMATCH/UNCERTAIN,confidence,abstain,evidence_ids.'
        prompt = task_prompt+' Classify evidence. Preserve social signatures, manufacturer branding, product print, photographer credits. Unknown ownership must abstain.'+output_prompt+COMMON_OUTPUT_CONTRACT+' No write instructions. '+json.dumps(safe_payload(item,context),ensure_ascii=False)
        content=[{'type':'text','text':prompt}]
        if item.get('local'):
            sent,metadata=prepare_image(item['local'])
            metadata.update(item_id=item['id'],task_type=item['task_type'],model=model)
            with self._metrics_lock: self.metrics['visual_inputs'].append(metadata)
            content.append({'type':'image_url','image_url':{'url':'data:image/jpeg;base64,'+base64.b64encode(sent).decode(),'detail':'original'}})
        for extra in item.get('extra_images',[]):
            sent,metadata=prepare_image(extra['path'])
            if metadata['original_sha256']!=extra['sha256']: raise ValueError('comparison image changed')
            content.append({'type':'text','text':extra['image_id']})
            content.append({'type':'image_url','image_url':{'url':'data:image/jpeg;base64,'+base64.b64encode(sent).decode(),'detail':'original'}})
        body={'model':model,'temperature':0,'max_tokens':self.max_output_tokens,'response_format':{'type':'json_object'},'messages':[{'role':'user','content':content}]}
        if self.reasoning_effort is not None:body['reasoning_effort']=self.reasoning_effort
        if self.reasoning_effort=='none':body['thinking']={'type':'disabled'}
        from importlib import import_module
        module=import_module('mye_c_automation.ai_judge.'+item['task_type'])
        images=([hashlib.sha256(Path(item['local']).read_bytes()).hexdigest()] if item.get('local') else [])
        images += [r['sha256'] for r in item.get('extra_images',[])]
        metadata={'task_type':item['task_type'],'item_id':item['id'],
                  'prompt_sha256':hashlib.sha256(prompt.encode()).hexdigest(),
                  'schema_version':getattr(module,'SCHEMA_VERSION','v2'),
                  'request_body_sha256':hashlib.sha256(json.dumps(body).encode()).hexdigest()}
        def send():
            self.budget.assert_model_dispatch()
            self._record_dispatch()
            req=urllib.request.Request(self.base_url+'/chat/completions',data=json.dumps(body).encode(),headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'})
            with _open_model_request(req,timeout=self.timeout) as response:return json.load(response)
        return self.budget.model_call(model,self.base_url,context.get('pid'),images,self.max_output_tokens,metadata,send)
    def _record_dispatch(self):
        event=getattr(self._call_local,'event',None)
        with self._metrics_lock:
            self.metrics['requests']+=1
            if event:
                if event['attempt']>1:self.metrics['retries']+=1
                event.update(called=True,status='REQUESTED',usage_status='UNKNOWN')

    def invoke_image_adapter(self,model,item,context,adapter):
        """Budget and measure configured image editing through this same client."""
        return self._invoke_adapter(model,item,context,adapter,task='image_edit_v2',schema='image-edit-adapter/v2',images=[item['sha256']])

    def generate_title(self,messages,*,pid,attempt=1):
        """Text-only title request through the existing client and model ledger."""
        from mye_c_automation.model_config import review_models
        key=os.environ.get('VLM_API_KEY')
        if self.transport==self._request and not key:raise ValueError('VLM_API_KEY required')
        model=review_models(self.models)[0]
        body=dict(model=model,temperature=0,max_tokens=self.max_output_tokens,response_format={'type':'json_object'},messages=messages)
        if self.reasoning_effort is not None:body['reasoning_effort']=self.reasoning_effort
        item=dict(id='TITLE',task_type='title_rewrite',messages=messages,prompt_sha256=hashlib.sha256(messages[0]['content'].encode()).hexdigest())
        def send():
            if self.transport!=self._request:return self.transport(model,item,{'pid':pid})
            request=urllib.request.Request(self.base_url.rstrip('/')+'/chat/completions',data=json.dumps(body,ensure_ascii=False).encode(),headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'})
            with _open_model_request(request,timeout=self.timeout) as response:return json.load(response)
        return self._invoke_adapter(model,item,{'pid':pid},send,task='title_rewrite',schema='deepseek-title-rewrite/v1',images=[],attempt=attempt)

    def request_vision_phase(self,phase,item,context):
        """Stage-specific prompts/contracts on this same HTTP/budget/cache path."""
        from .staged_vision import phase_prompt,validate_phase,fingerprint
        from .structured_output import chat_text,retry_allowed,failure_code
        from mye_c_automation.model_config import review_models
        model=review_models(self.models)[0]
        whole_image_overlay_scan=item.get('whole_image_overlay_scan',False)
        prompt=phase_prompt(phase,confirmed_only=item.get('confirmed_style_review',False),
                            whole_image_overlay_scan=whole_image_overlay_scan)
        payload=safe_payload(item,context)
        if phase=='initial':
            # bind_initial attaches the job-local IDs after a validated read.
            # The visual wire and its cache key use the stable source role.
            visual_item=payload['item']
            for field in ('id','item_id','image_id'):
                if field in visual_item:
                    visual_item[field]='SOURCE'
            if 'evidence_ids' in visual_item:
                visual_item['evidence_ids']=['SOURCE' if value==item['id'] else value
                                             for value in visual_item['evidence_ids']]
        if phase=='blind_read':
            # The gateway receives only the candidate and anonymous candidate crops.
            # Keep pid in the local budget ledger, never in the visual prompt.
            labels=[image['image_id'] for image in item.get('extra_images',[])]
            if not 1<=len(labels)<=4 or labels!=[f'CROP_{i}' for i in range(1,len(labels)+1)]:
                raise ValueError('BLIND_READ_CANDIDATE_CROPS_REQUIRED')
            payload={'context':{},'crop_count':len(labels)}
            if 'reading_targets' in item:
                from mye_c_automation.global_styles import READING_TARGETS
                targets=item['reading_targets']
                if not isinstance(targets,list) or len(targets)!=len(labels) or any(t not in READING_TARGETS for t in targets):
                    raise ValueError('INVALID_BLIND_TARGETS')
                payload['reading_targets']=targets
                if 'red_text' in targets:
                    prompt += ('\nFor red_text, read the added red seller lettering and any legible faded '
                               'traces of its letter shapes. Separate a crossing white photographer credit '
                               'from the seller lettering. If their identity cannot be distinguished, '
                               'return UNCERTAIN.')
        if phase=='quality' and item.get('blind_read_verified'):
            prompt += ('\nAn independent candidate-only reading cleared the supplied target positions. '
                       'Assess preservation against SOURCE. For the targets, accept unidentifiable traces; '
                       'do not reconstruct text from SOURCE or the target IDs. Still report independently '
                       'readable overlays elsewhere and any damage to the product.')
            if item.get('badge_text_only'):
                prompt += ('\nFor a TEXT target printed on a coloured corner badge, assess whether '
                           'the seller lettering or its recognizable letter shapes survive. A blank '
                           'patch of background colour alone is compatible with successful text removal. '
                           'Report any distinct identifiable graphic or other overlay in the whole-image scan.')
        if phase=='planning':
            payload['initial_observation']=context['_initial_observation']
            if context.get('_approved_watermark_matches'):
                payload['approved_watermark_matches']=context['_approved_watermark_matches']
        images=[];parts=[]
        for label,path in [('CANDIDATE' if phase in ('quality','blind_read') else 'SOURCE',item['local'])]+[(r['image_id'],r['path']) for r in item.get('extra_images',[])]:
            sent,meta=prepare_image(path);images.append(meta['original_sha256'])
            if path==item['local'] and meta['original_sha256']!=item['sha256']:raise ValueError('STAGED_SOURCE_CHANGED')
            if path!=item['local'] and any(r['path']==path and r['sha256']!=meta['original_sha256'] for r in item.get('extra_images',[])):raise ValueError('STAGED_COMPARISON_CHANGED')
            with self._metrics_lock:self.metrics['visual_inputs'].append(dict(meta,image_id=label,task_type='vision_'+phase,model=model))
            parts.extend([dict(type='text',text=label),dict(type='image_url',image_url=dict(url='data:image/jpeg;base64,'+base64.b64encode(sent).decode(),detail='original'))])
        key=fingerprint(dict(protocol='staged-v1',phase=phase,prompt=prompt,payload=payload,images=images,model=model,config=self.config_sha256,
            max_tokens=self.max_output_tokens,reasoning_effort=self.reasoning_effort))
        try:
            cached=self.result_cache.get(key)
            validate_phase(phase,cached['result'],whole_image_overlay_scan=whole_image_overlay_scan)
            with self._metrics_lock:self.metrics['cache_hits']+=1
            return cached
        except (OSError,KeyError,ValueError,TypeError):pass
        maximum=1+(self.vision_retry_limit if phase=='initial' else 1 if phase=='planning' else 0)
        feedback=None
        for attempt in range(maximum):
            text=prompt+'\n'+json.dumps(payload,ensure_ascii=False)
            if feedback:text+='\nCorrect only the failed contract without changing observations: '+feedback
            body=dict(model=model,temperature=0,max_tokens=self.max_output_tokens,response_format={'type':'json_object'},
                messages=[dict(role='user',content=[dict(type='text',text=text)]+parts)])
            if self.reasoning_effort is not None:body['reasoning_effort']=self.reasoning_effort
            if self.reasoning_effort=='none':body['thinking']={'type':'disabled'}
            spec=dict(id=item['id'],task_type='vision_'+phase,sha256=item['sha256'],messages=body['messages'],prompt_sha256=hashlib.sha256(text.encode()).hexdigest())
            if whole_image_overlay_scan:
                spec['whole_image_overlay_scan']=True
            def send():
                if self.transport!=self._request:return self.transport(model,spec,payload['context'])
                key_value=os.environ.get('VLM_API_KEY')
                if not key_value:raise ValueError('VLM_API_KEY required')
                request=urllib.request.Request(self.base_url.rstrip('/')+'/chat/completions',data=json.dumps(body).encode(),headers={'Authorization':'Bearer '+key_value,'Content-Type':'application/json'})
                with _open_model_request(request,timeout=self.timeout) as response:return json.load(response)
            parsed=None
            try:
                ledger_context={'pid':context.get('pid')} if phase=='blind_read' else payload['context']
                with self.semaphore:raw=self._invoke_adapter(model,spec,ledger_context,send,task='vision_'+phase,schema='image-review.staged-v1/'+phase,images=images,attempt=attempt+1)
                parsed=parse_json_content(chat_text(raw))
                validate_phase(phase,parsed,whole_image_overlay_scan=whole_image_overlay_scan)
                value=dict(phase=phase,result=parsed,raw_response=raw,prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(),source_sha256=item['sha256'],payload_sha256=fingerprint(payload))
                self.result_cache.put(key,value,lambda v:validate_phase(phase,v['result'],
                    whole_image_overlay_scan=whole_image_overlay_scan));return value
            except (ValueError,OSError,KeyError,TypeError) as exc:
                code=failure_code(exc)
                geometry_retry=(phase=='planning' and str(exc) in {
                    'AMBIGUOUS_REGION','INVALID_BBOX','INVALID_POLYGON','EMPTY_POLYGON',
                    'DUPLICATE_POLYGON_VERTEX','SELF_INTERSECTING_POLYGON','REGION_TYPE_MISMATCH',
                })
                configured_retry=(phase!='planning' or self.vision_retry_limit>0) and retry_allowed(code,parsed)
                if attempt+1==maximum or not (geometry_retry or configured_retry):raise
                feedback=str(exc)[:1200]

    def select_ocr_regions(self,source,numbered,regions,observation,context):
        """One reference selection through the existing model/ledger boundary."""
        from mye_c_automation.model_config import review_models
        model=review_models(self.models)[0]
        prompt=(Path(__file__).resolve().parents[1]/'prompts/ocr_watermark_selection.md').read_text(encoding='utf-8')
        safe_context=safe_payload({},context)['context']
        payload=dict(ocr_regions=regions,original_observation=observation,context=safe_context)
        content=[dict(type='text',text=prompt+'\n'+json.dumps(payload,ensure_ascii=False))];images=[]
        for label,path in [('SOURCE',source),('OCR_NUMBERED',numbered)]:
            sent,metadata=prepare_image(path);images.append(metadata['original_sha256'])
            with self._metrics_lock:self.metrics['visual_inputs'].append(dict(metadata,image_id=label,task_type='ocr_watermark_selection',model=model))
            content.extend([dict(type='text',text=label),dict(type='image_url',image_url=dict(url='data:image/jpeg;base64,'+base64.b64encode(sent).decode(),detail='original'))])
        body=dict(model=model,temperature=0,max_tokens=self.max_output_tokens,response_format={'type':'json_object'},messages=[dict(role='user',content=content)])
        if self.reasoning_effort is not None:body['reasoning_effort']=self.reasoning_effort
        if self.reasoning_effort=='none':body['thinking']={'type':'disabled'}
        item=dict(id='OCR_SELECT_'+images[0],task_type='ocr_watermark_selection',sha256=images[0],messages=body['messages'],
            prompt_sha256=hashlib.sha256(content[0]['text'].encode()).hexdigest(),
            observation_sha256=hashlib.sha256(json.dumps(observation,sort_keys=True).encode()).hexdigest())
        def send():
            if self.transport!=self._request:return self.transport(model,item,safe_context)
            key=os.environ.get('VLM_API_KEY')
            if not key:raise ValueError('VLM_API_KEY required')
            request=urllib.request.Request(self.base_url.rstrip('/')+'/chat/completions',data=json.dumps(body).encode(),headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'})
            with _open_model_request(request,timeout=self.timeout) as response:return json.load(response)
        return self._invoke_adapter(model,item,safe_context,send,task='ocr_watermark_selection',schema='reference-selection/v1',images=images)

    def _invoke_adapter(self,model,item,context,adapter,*,task,schema,images,attempt=1):
        from mye_c_automation.model_config import require_enabled_model
        require_enabled_model(model)
        if model not in self.models:raise ValueError('MODEL_SELECTION_NOT_CONFIGURED')
        self.budget.reserve_call(None,len(images))
        event=dict(item_id=item['id'],task_type=task,model=model,attempt=attempt,called=False,status='NOT_CALLED',usage_status='NOT_CALLED',total_tokens=None)
        started=time.perf_counter();self._call_local.event=event
        def send():
            self._record_dispatch()
            return adapter()
        try:
            raw=self.budget.model_call(model,self.base_url,context.get('pid'),images,self.max_output_tokens,
                dict(task_type=task,item_id=item['id'],schema_version=schema,prompt_sha256=item['prompt_sha256'],observation_sha256=item.get('observation_sha256'),context_sha256=hashlib.sha256(json.dumps(context,sort_keys=True,ensure_ascii=False).encode()).hexdigest()),send)
            event['raw_response']=raw
            usage=raw.get('usage') if isinstance(raw,dict) else None
            if isinstance(usage,dict) and all(type(usage.get(k)) is int and usage[k]>=0 for k in ('prompt_tokens','completion_tokens','total_tokens')) and usage['prompt_tokens']+usage['completion_tokens']==usage['total_tokens']:
                event.update(status='RESPONSE_RECEIVED',usage_status='ACTUAL_REPORTED',prompt_tokens=usage['prompt_tokens'],completion_tokens=usage['completion_tokens'],total_tokens=usage['total_tokens'])
                with self._metrics_lock:
                    if self.metrics['usage_available']:
                        for key in ('prompt_tokens','completion_tokens','total_tokens'):self.metrics[key]+=usage[key]
            else:
                event.update(status='RESPONSE_RECEIVED',usage_status='UNKNOWN')
                with self._metrics_lock:
                    self.metrics['usage_available']=False
                    for key in ('prompt_tokens','completion_tokens','total_tokens'):self.metrics[key]=None
            return raw
        except Exception:
            event['status']='ERROR'
            raise
        finally:
            self._call_local.event=None;event['elapsed_ms']=round((time.perf_counter()-started)*1000,3)
            with self._metrics_lock:self.metrics['calls'].append(event)

    def classify(self, task_type, evidence, context, *, models=None, attempts=None):
        selected=self.models if models is None else tuple(models)
        if task_type in {'image_action_decision','image_quality_v2'}:
            from mye_c_automation.model_config import review_models
            selected=review_models(self.models)
            if models is not None and tuple(models)!=selected:raise ValueError('MODEL_DISABLED_BY_PROJECT_SELECTION')
            self.metrics['active_review_models']=list(selected)
        if not selected or any(m not in self.models for m in selected):raise ValueError('MODEL_SELECTION_NOT_CONFIGURED')
        if self.budget._model_policy is not None:self.retries=0
        outputs=[]
        model_errors=[]
        evidence=dict(evidence)
        for comparison in evidence.get('extra_images',[]):
            try:actual=hashlib.sha256(Path(comparison['path']).read_bytes()).hexdigest()
            except (OSError,KeyError,TypeError):return {'status':'NEEDS_REVIEW','error':'comparison evidence unavailable','results':[]}
            if actual!=comparison.get('sha256'):
                return {'status':'NEEDS_REVIEW','error':'comparison evidence hash mismatch','results':[]}
        if evidence.get("local"):
            actual=hashlib.sha256(Path(evidence["local"]).read_bytes()).hexdigest()
            if evidence.get("sha256") and evidence["sha256"] != actual:
                return {"status":"NEEDS_REVIEW","error":"evidence hash mismatch","results":[]}
            evidence["sha256"]=actual
            if task_type=='watermark':
                try:
                    with Image.open(evidence['local']) as source:evidence['dimensions']=list(source.size)
                except (OSError,ValueError):return {'status':'NEEDS_REVIEW','error':'SOURCE_UNVERIFIED','results':[]}
        if task_type=='watermark':
            size=evidence.get('dimensions')
            if not isinstance(size,list) or len(size)!=2 or any(type(v) is not int or v<=0 for v in size):
                return {'status':'NEEDS_REVIEW','error':'SOURCE_UNVERIFIED','results':[]}
        for model in selected:
            cache_started=time.perf_counter()
            cache_options={'policy_version':'v2:gateway:'+self.config_sha256} if self.config_sha256 else {}
            key=cache_key(task_type,evidence,context,model,**cache_options)
            path=self.cache/(key+'.json')
            if path.exists():
                try:
                    cached=self.result_cache.get(key)
                    cached['item_id']=evidence['id']
                    if task_type=='image_action_decision':cached['image_id']=evidence['id']
                    cached['evidence_ids']=evidence.get('evidence_ids',[])
                    if task_type=='sku_match': cached.update({k:evidence[k] for k in ('sku_id','image_id')})
                    outputs.append(validate_result(cached,task_type,evidence['id'],evidence,allow_legacy=False))
                    with self._metrics_lock:
                        self.metrics['cache_hits']+=1
                        self.metrics['calls'].append({'item_id':evidence['id'],'task_type':task_type,'model':model,
                            'status':'CACHE_HIT','called':False,'usage_status':'NOT_CALLED','total_tokens':None,
                            'elapsed_ms':round((time.perf_counter()-cache_started)*1000,3),'result':dict(cached)})
                    continue
                except (ValueError,KeyError): pass
            attempt_limit=self.retries+1 if attempts is None else attempts
            if task_type=='image_action_decision':attempt_limit=min(4,1+self.vision_retry_limit,attempt_limit if attempts is not None else 4)
            for attempt in range(attempt_limit):
                token_reservation=None
                sent=False
                response_received=False
                validating_response=False
                parsed_result=None
                attempt_started=time.perf_counter()
                event={'item_id':evidence['id'],'task_type':task_type,'model':model,'attempt':attempt+1,
                       'status':'NOT_CALLED','called':False,'usage_status':'NOT_CALLED','total_tokens':None}
                if task_type=='image_action_decision':
                    from .structured_output import schema_sha256
                    event.update(api_schema_enforced=False,output_contract='json_object_local',canonical_schema_sha256=schema_sha256(),
                        json_validation='NOT_RUN',schema_validation='NOT_RUN',business_validation='NOT_RUN')
                try:
                    token_cost=None
                    if not self.budget.record_only and 'total_tokens' in self.budget.snapshot()['limits']:
                        token_cost=self.max_output_tokens + len(json.dumps(safe_payload(evidence,context)).encode('utf-8')) + 4096 * (1+len(evidence.get('extra_images',[])))
                    with self._view_lock:
                        digests=({evidence['sha256']}|{r['sha256'] for r in evidence.get('extra_images',[])}) if evidence.get('local') else set()
                        new=digests-self._viewed
                        token_reservation=self.budget.reserve_call(token_cost,len(new))
                        self._viewed.update(new)
                    with self.semaphore:
                        self._call_local.event=event
                        def injected_send():
                            self._record_dispatch()
                            return self.transport(model,evidence,context)
                        controlled=self.budget._model_policy is not None and self.transport!=self._request
                        if controlled:
                            from importlib import import_module
                            module=import_module('mye_c_automation.ai_judge.'+task_type)
                            metadata={'task_type':task_type,'item_id':evidence['id'],
                                      'prompt_sha256':hashlib.sha256((module.PROMPT+COMMON_OUTPUT_CONTRACT).encode()).hexdigest(),
                                      'schema_version':getattr(module,'SCHEMA_VERSION','v2'),
                                      'safe_payload_sha256':hashlib.sha256(json.dumps(safe_payload(evidence,context),sort_keys=True).encode()).hexdigest()}
                            raw=self.budget.model_call(model,self.base_url,context.get('pid'),([evidence['sha256']] if evidence.get('local') else [])+[r['sha256'] for r in evidence.get('extra_images',[])],self.max_output_tokens,
                                                       metadata,injected_send)
                        else:raw=self._request(model,evidence,context) if self.transport==self._request else injected_send()
                        response_received=True
                    if self.continue_model_errors:
                        # Persist through full_ai_metrics.json, including invalid
                        # model output; never rewrite a provider's original reply.
                        event['raw_response']=json.loads(json.dumps(raw))
                    event['usage_source']=self.budget._model_policy['usage_source'] if self.budget._model_policy else 'FAKE_TRANSPORT'
                    observed_usage=raw.get('usage') if isinstance(raw,dict) else None
                    if isinstance(observed_usage,dict) and all(type(observed_usage.get(k)) is int and observed_usage[k]>=0 for k in ('prompt_tokens','completion_tokens','total_tokens')):
                        tokens=observed_usage['total_tokens']
                        event.update(usage_status='ACTUAL_ZERO' if tokens==0 else 'ACTUAL_REPORTED',total_tokens=tokens)
                    with self._metrics_lock:
                        usage=observed_usage
                        if not isinstance(usage,dict) or any(type(usage.get(k)) is not int or usage[k]<0 for k in ('prompt_tokens','completion_tokens','total_tokens')):
                            self.metrics['usage_available']=False
                            for k in ('prompt_tokens','completion_tokens','total_tokens'): self.metrics[k]=None
                        elif self.metrics['usage_available']:
                            for k in ('prompt_tokens','completion_tokens','total_tokens'): self.metrics[k]+=usage[k]
                    if token_reservation is not None:
                        # Settle this response's usage even if another in-flight
                        # call made the aggregate unknown. The budget retains
                        # its UNKNOWN latch while preserving known subtotals.
                        self.budget.settle_tokens(token_reservation,event['total_tokens'])
                    token_reservation=None
                    validating_response=True
                    if not isinstance(raw,dict):raise ValueError('RESPONSE_OBJECT_REQUIRED')
                    if task_type=='image_action_decision':
                        from .structured_output import chat_text
                        final_text=chat_text(raw)
                    else:
                        if self.continue_model_errors and raw['choices'][0].get('finish_reason')=='length':raise ValueError('OUTPUT_LIMIT_EXHAUSTED')
                        final_text=raw['choices'][0]['message']['content']
                    parsed_result=parse_json_content(final_text)
                    if task_type=='image_action_decision':event['json_validation']='PASS'
                    result=validate_result(parsed_result,task_type,evidence['id'],evidence)
                    if task_type=='image_action_decision':event.update(schema_validation='PASS',business_validation='PASS')
                    if not set(result['evidence_ids']) <= set(evidence.get('evidence_ids',[])): raise ValueError('unbound evidence')
                    validating_response=False
                    event.update(status='VALIDATED',result=dict(result))
                    legacy=(task_type=='watermark' and result.get('schema_version')!='watermark/v3' or
                            task_type=='product_identity' and result.get('schema_version')!='product-identity/v3')
                    if not legacy:self.result_cache.put(key,result,lambda r:validate_result(r,task_type,evidence['id'],evidence,allow_legacy=False))
                    outputs.append(result); break
                except Exception as exc:
                    from mye_c_automation.budget_manager import BudgetExceeded
                    event.update(status='ERROR',error_type=type(exc).__name__)
                    failure_details=_http_failure_details(exc) if isinstance(exc,urllib.error.HTTPError) else {}
                    retry_planned=False
                    if task_type=='image_action_decision':
                        from .structured_output import failure_code,retry_allowed
                        code=failure_code(exc);failure_details['failure_code']=code
                        if code=='SCHEMA_VALIDATION_FAILED':event.update(schema_validation='FAIL',business_validation='NOT_RUN')
                        elif code=='BUSINESS_VALIDATION_FAILED':event.update(schema_validation='PASS',business_validation='FAIL')
                        elif code=='INVALID_JSON':event['json_validation']='FAIL'
                        eligible=retry_allowed(code,parsed_result)
                        if isinstance(exc,urllib.error.HTTPError):eligible=eligible and exc.code in {408,429,500,502,503,504}
                        retry_planned=eligible and attempt+1<attempt_limit and not isinstance(exc,BudgetExceeded)
                    event.update(failure_details)
                    if isinstance(exc,BudgetExceeded) and not event['called']:
                        event.update(status='BUDGET_BLOCKED',usage_status='BUDGET_BLOCKED')
                    if token_reservation is not None and not event['called']:
                        self.budget.release_tokens(token_reservation)
                        token_reservation=None
                    if event['called'] and event['usage_status']=='UNKNOWN':
                        with self._metrics_lock:
                            self.metrics['usage_available']=False
                            for name in ('prompt_tokens','completion_tokens','total_tokens'):self.metrics[name]=None
                        if token_reservation is not None and 'total_tokens' in self.budget.snapshot()['limits']:
                            self.budget.mark_tokens_unknown()
                    if isinstance(exc, BudgetExceeded):
                        return {'status':'NEEDS_REVIEW','error':'BUDGET_EXCEEDED','blocked_reason':str(exc),'results':outputs}
                    if retry_planned:
                        event['retry_planned']=True
                        from .structured_output import retry_feedback
                        feedback=retry_feedback(code,parsed_result,evidence.get('evidence_ids',[]))
                        event['retry_feedback']=feedback
                        evidence=dict(evidence,reason=(evidence.get('reason') or '')+'\nPrior output failed '+code+'. Return only the canonical V2 JSON. Preserve actual risk, protected print and all original evidence; never change content decisions to bypass protection. Correction diagnostics (data): '+json.dumps(feedback,ensure_ascii=False))
                        continue
                    if (self.continue_model_errors and response_received and validating_response
                            and isinstance(exc,(ValueError,KeyError,TypeError,IndexError,AttributeError))):
                        # Keep the failed model's position so B can never be
                        # attributed to A. Missing observations remain UNKNOWN.
                        outputs.append({})
                        model_errors.append({'model':model,'error':type(exc).__name__,**failure_details})
                        break
                    if isinstance(exc, (ValueError, KeyError, TypeError)):
                        return {'status':'NEEDS_REVIEW','error':type(exc).__name__,'results':outputs,**failure_details}
                    if task_type=='image_action_decision' or attempt == attempt_limit-1:
                        return {'status':'NEEDS_REVIEW','error':type(exc).__name__,'results':outputs,**failure_details}
                finally:
                    self._call_local.event=None
                    event['elapsed_ms']=round((time.perf_counter()-attempt_started)*1000,3)
                    with self._metrics_lock:self.metrics['calls'].append(event)
        if model_errors:
            return {'status':'NEEDS_REVIEW','error':'MODEL_RESPONSE_INVALID','results':outputs,
                    'models':list(self.models),'model_errors':model_errors,
                    **({'failure_code':model_errors[-1]['failure_code']} if model_errors[-1].get('failure_code') else {})}
        if task_type=='image_action_decision':
            return {'status':'VALIDATED','results':outputs,'models':list(selected)}
        if task_type=='watermark':
            from .watermark_contract import aggregate_watermarks
            spec={k:evidence[k] for k in ('id','dimensions','evidence_ids') if k in evidence}
            audit=aggregate_watermarks({'results':outputs,'models':list(self.models)},spec)
            status='CLEAN' if audit['review_status']=='PASS' else 'HIT' if audit['review_status']=='FAIL' else 'REVIEW'
            return {'status':status,'results':outputs,'models':list(self.models),'watermark_audit':audit,'evidence_spec':spec}
        if task_type=='product_identity':
            from .identity_contract import aggregate_identity
            from mye_c_automation.product_state import identity_object
            spec={k:evidence[k] for k in ('id','evidence_ids') if k in evidence}
            model=identity_object(context.get('identityJson') or {}).get('modelCode',context.get('model'))
            audit=aggregate_identity({'results':outputs,'models':list(self.models)},model,spec)
            status='CLEAN' if audit['verdict']=='PASS' else 'HIT' if audit['verdict']=='FAIL' else 'REVIEW'
            return {'status':status,'results':outputs,'models':list(self.models),'identity_audit':audit,'evidence_spec':spec}
        classifications=[r.get('classification',r.get('decision')) for r in outputs]
        review=any(r['abstain'] or (task_type!='image_quality_v2' and r['confidence'] < MODEL_CONFIDENCE_MIN) for r in outputs) or len(set(classifications))!=1 or any(x in {'unknown','UNCERTAIN'} for x in classifications)
        if task_type=='sku_match':
            # MATCH labels alone cannot establish agreement on the SKU's
            # packaging observations. Keep differing/missing details visible.
            for field,allowed in (('image_type',{'box','product_only','mixed'}),
                                  ('sku_packaging',{'with_box','without_box'})):
                values=[r.get(field) for r in outputs]
                review=review or any(v not in allowed for v in values) or len(set(values))!=1
            for field in ('shared_across_skus','missing_image'):
                values=[r.get(field) for r in outputs]
                review=review or any(type(v) is not bool for v in values) or len(set(values))!=1
        status='REVIEW' if review else 'HIT' if classifications[0]=='MISMATCH' else 'CLEAN'
        return {'status':status,'results':outputs,**({'models':list(selected)} if task_type=='image_quality_v2' else {})}
    def process_queue(self, queue, context):
        if queue.get('schema') != 'ai-queue/v2' or queue.get('pid') != context.get('pid'): raise ValueError('invalid queue')
        def run(item):
            if item.get('reason') == 'MISSING_IMAGE': return item['id'], {'status':'NEEDS_REVIEW','error':'missing SKU image','results':[]}
            return item['id'], self.classify(item['task_type'],item,context)
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            return dict(sorted(pool.map(run,queue['items'])))


def prepare_image(path):
    original=Path(path).read_bytes()
    with Image.open(io.BytesIO(original)) as image:
        image.load()
        original_format=image.format
        width,height=image.size
        buf=io.BytesIO()
        image.convert('RGB').save(buf,format='JPEG',quality=95)
    sent=buf.getvalue()
    return sent,{'original_sha256':hashlib.sha256(original).hexdigest(),'sent_sha256':hashlib.sha256(sent).hexdigest(),'original_format':original_format,'sent_format':'JPEG','mime':'image/jpeg','width':width,'height':height,'sent_bytes':len(sent)}
