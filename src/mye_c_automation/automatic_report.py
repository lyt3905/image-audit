"""Unified job report: observed counters, provenance and explicit unknown usage."""
from collections import Counter
import json,sqlite3
from pathlib import Path
from urllib.parse import quote
from mye_c_automation.job_manager import atomic_json

def summarize_deferred(directory,rows):
    """Separate repeated image occurrences from SKU rows and excluded fields."""
    path=Path(directory)/'full_audit_report.json'
    full=json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
    occurrences=full.get('occurrences',[]);groups={};sku=[];outside=[];other=[]
    known_contents={entry['sha256'] for entry in occurrences if entry.get('sha256')}
    for row in rows:
        target=row.get('target',{});reasons=sorted(set(row.get('reason_codes',[])))
        if row.get('item_id','').startswith('ANOMALY_') and any('title' in reason or 'brand_rule' in reason for reason in reasons):
            outside.append(row['item_id']);continue
        if 'sku_row_index' in target:
            sku.append(row['item_id']);continue
        occurrence=next((entry for entry in occurrences if entry.get('id')==target.get('image_id')),None)
        if occurrence is None and target.get('pool') is not None:
            occurrence=next((entry for entry in occurrences if (entry.get('pool'),entry.get('index'))==(target.get('pool'),target.get('index'))),None)
        digest=occurrence.get('sha256') if occurrence else target.get('source_sha256')
        if digest in known_contents:
            key=(digest,tuple(reasons))
            group=groups.setdefault(key,{'sha256':digest,'reason_codes':reasons,'occurrences':[]})
            group['occurrences'].append(row['item_id'])
        else:other.append(row['item_id'])
    return {'record_count':len(rows),'unique_image_contents':len({key[0] for key in groups}),
            'image_issue_groups':list(groups.values()),'sku_row_records':sku,
            'outside_image_scope_records':outside,'other_records':other}

def image_observations(directory):
    """Read existing observations only; never invent labels, calls or stage times."""
    import hashlib
    root=Path(directory)
    def read(name,default=None):
        path=root/name
        return json.loads(path.read_text(encoding='utf-8')) if path.exists() else ({} if default is None else default)
    if read('job.json').get('image_workflow')=='v2':
        inventory=read('full_inventory.json');judgements=read('full_ai_judgements.json');metrics=read('full_ai_metrics.json')
        items=[]
        for occurrence in inventory.get('occurrences',[]):
            digest=occurrence.get('sha256');decision=judgements.get(digest,{})
            calls=[{k:c.get(k) for k in ('model','called','status','usage_status','total_tokens','elapsed_ms','error_type')} for c in metrics.get('calls',[]) if c.get('item_id')=='IMG_'+str(digest)]
            items.append(dict(occurrence,vision=decision,model_events=calls,semantic_source='AI_VISION_ONLY'))
        names=['full_inventory.json','full_ai_judgements.json','full_ai_metrics.json','full_audit_protocol.json','full_visual_versions.json','v2_quality.json','v2_sku_selection.json']
        return dict(schema='image-observations/v2',pid=read('job.json').get('pid'),image_count=len(items),images=items,
            visual_versions=read('full_visual_versions.json'),remediation_priority=['EXISTING_CLEAN_VERSION','LARGE_PROMOTIONAL_FRAME_DELETE','LOCAL_OVERLAY_REPAIR'],
            sources=[dict(path=n,sha256=hashlib.sha256((root/n).read_bytes()).hexdigest()) for n in names if (root/n).exists()],warnings=[],duplicate_image_ids=[])
    raw=read('audit_raw.json');flags=read('audit_flags.json');queue=read('ai_queue.json').get('items',[])
    judgements=read('ai_judgements.json');metrics=read('ai_metrics.json')
    templates=read('template_scan.json');residuals=read('residual_manifest.json').get('items',[])
    highpass=read('highpass_manifest.json').get('items',[]);rois=read('candidate_crop_manifest.json').get('items',[])
    decisions=read('auto_decisions.json').get('items',[]);items=[]
    for row in raw.get('images',[]):
        pool,index=row.get('kind'),row.get('index')
        if pool not in {'main','detail','sku'}:continue
        identity=row.get('image_id') or pool.upper()+'_'+str(index).zfill(3)
        queued=[q for q in queue if q.get('task_type')=='watermark' and q.get('pool')==pool and q.get('index')==index and q.get('source_url')==row.get('url')]
        ids={q['id'] for q in queued}
        events=[e for e in metrics.get('calls',[]) if e.get('item_id') in ids]
        calls=[e for e in events if e.get('called')]
        actual=sum(e['total_tokens'] for e in calls) if calls and all(type(e.get('total_tokens')) is int for e in calls) else None
        status_counts=dict(Counter(e['usage_status'] for e in events))
        token_status=('UNKNOWN' if actual is None else 'ACTUAL_ZERO' if actual==0 else 'ACTUAL_REPORTED') if calls else (
            'BUDGET_BLOCKED' if 'BUDGET_BLOCKED' in status_counts else 'NOT_CALLED' if events or not queued or 'calls' in metrics else 'UNKNOWN')
        model_results=[{'item_id':q['id'],'judgement':judgements.get(q['id'],{'status':'NOT_CALLED'})} for q in queued]
        missing_models=[m for m in metrics.get('models',[]) if m not in {e.get('model') for e in events if e.get('called')}]
        by_identity=lambda records:[r for r in records if r.get('image_id',r.get('evidence_id'))==identity]
        timing=row.get('timing_ms') or {}
        timing=dict(timing,residual=next((r.get('elapsed_ms') for r in by_identity(residuals)),None),
                    highpass=next((r.get('elapsed_ms') for r in by_identity(highpass)),None))
        items.append({'image_id':identity,'pool':pool,'index':index,'url':row.get('url'),
            'source_sha256':row.get('content_sha256'),'source_field':row.get('source','images'),
            'source_index':row.get('source_index',index),'error':row.get('error'),
            'processing_status':row.get('processing_status',{}),
            'ground_truth':None,'label_status':'UNLABELED',
            'signals':{'ocr':{'items':row.get('ocr'),'hits':[h for h in flags.get('ocr_hits',[]) if h.get('kind')==pool and h.get('index')==index]},
                'cv':{'borders':row.get('borders'),'phash_pairs':[p for p in flags.get('duplicates',[]) if pool=='main' and index in (p.get('a'),p.get('b'))]},
                'residual':{'audit':row.get('residual'),'evidence':by_identity(residuals)},
                'highpass':by_identity(highpass),'template':{'configuration_status':templates.get('status','UNKNOWN'),'items':by_identity(templates.get('items',[]))},
                'roi':by_identity(rois)},
            'models':{'judgements':model_results,'events':events,'not_called_models':missing_models,
                      'actual_tokens':actual,'token_status':token_status,'usage_status_counts':status_counts,
                      'events_available':'calls' in metrics},
            'actions':[r for r in decisions if (r.get('target',{}).get('pool'),r.get('target',{}).get('index'))==(pool,index) or r.get('item_id') in ids],
            'timing_ms':{key:timing.get(key) for key in ('download','cv','ocr','residual','highpass')},
            'model_attempt_elapsed_ms':sum(e['elapsed_ms'] for e in events) if events and all(type(e.get('elapsed_ms')) in (int,float) for e in events) else None})
    source_names=['audit_raw.json','audit_flags.json','ai_queue.json','ai_judgements.json','ai_metrics.json',
                  'template_scan.json','residual_manifest.json','highpass_manifest.json','candidate_crop_manifest.json','auto_decisions.json','quality_metrics.json']
    sources=[{'path':name,'sha256':hashlib.sha256((root/name).read_bytes()).hexdigest()} for name in source_names if (root/name).exists()]
    duplicate_ids=[key for key,count in Counter(r['image_id'] for r in items).items() if count>1]
    return {'schema':'image-observations/v1.3','pid':raw.get('pid'),'image_count':len(items),'images':items,'sources':sources,
            'warnings':['DUPLICATE_IMAGE_IDS'] if duplicate_ids else [],'duplicate_image_ids':duplicate_ids,
            'purpose':'Observed signals only; no ground truth or execution authorization. Model events cover the machine audit queue; independent quality calls remain in quality_metrics.json. Attempt timing includes admission/cache/validation. CV timing includes audit residual statistics; download time is per unique URL, repeated across its occurrences. Do not sum overlapping/shared stages. Missing measurements remain null.'}

def _budget(path):
    if not path.is_file():return {'status':'UNKNOWN'}
    connection=sqlite3.connect('file:'+quote(path.resolve().as_posix(),safe='/:')+'?mode=ro',uri=True)
    try:
        rows=list(connection.execute('SELECT resource,cap,used FROM budgets'))
        actual,known=connection.execute('SELECT actual,known FROM token_usage WHERE id=1').fetchone()
        return {'limits':{r:c for r,c,u in rows},'used':{r:u for r,c,u in rows},'actual_tokens':actual if known else None,'token_usage_known':bool(known)}
    finally:connection.close()

def write(directory,job,status,result,writer=None,inspector=None):
    root=Path(directory)
    def read(name,default=None):
        path=root/name
        return json.loads(path.read_text(encoding='utf-8')) if path.exists() else ({} if default is None else default)
    metrics=read('run_metrics.json');pipeline=read('full_ai_metrics.json',read('ai_metrics.json'))
    phases=read('quality_metrics.json',{'phases':{}})
    judge=getattr(inspector,'judge',None);quality=getattr(judge,'metrics',None)
    if job.get('image_workflow')=='v2' and isinstance(quality,dict):
        from copy import deepcopy
        quality=deepcopy(quality)
        quality['calls']=[c for c in quality.get('calls',[]) if c.get('task_type') not in {'image_action_decision','vision_initial','title_rewrite'}]
        quality['requests']=sum(c.get('called') is True for c in quality['calls'])
        quality['cache_hits']=sum(c.get('status')=='CACHE_HIT' for c in quality['calls'])
        quality['usage_available']=all(c.get('total_tokens') is not None for c in quality['calls'] if c.get('called'))
        quality['total_tokens']=sum(c['total_tokens'] for c in quality['calls'] if c.get('called')) if quality['usage_available'] else None
    if isinstance(quality,dict):
        phases['phases'][getattr(inspector,'metrics_phase','current')]=quality
        atomic_json(root/'quality_metrics.json',phases)
    sources=[pipeline]+list(phases.get('phases',{}).values())
    title_calls=read('title_ai_metrics.json').get('calls',[])
    if title_calls:
        called=[c for c in title_calls if c.get('called')]
        known=all(c.get('total_tokens') is not None for c in called)
        sources.append(dict(calls=title_calls,requests=len(called),cache_hits=0,usage_available=known,total_tokens=sum(c['total_tokens'] for c in called) if known else None))
    def summed(key):
        values=[source.get(key) for source in sources]
        return sum(values) if values and all(type(v) is int for v in values) else None
    budget=_budget(root/'budget.sqlite');write_budget=_budget(root/'auto_write_budget.sqlite')
    actual=summed('total_tokens') if all(source.get('usage_available') is True for source in sources) and budget.get('token_usage_known',True) else None
    requests=summed('requests')
    admitted=budget.get('used',{}).get('ai_requests')
    coverage=('UNKNOWN' if type(admitted) is not int else
              'VERIFIED' if type(requests) is int and requests==admitted else 'INCOMPLETE')
    if coverage=='INCOMPLETE':actual=None
    ai={'reported_requests':requests,'admitted_requests':budget.get('used',{}).get('ai_requests'),
        'metrics_completeness':coverage,
        'actual_tokens':actual,'token_status':'UNKNOWN' if actual is None else 'NOT_CALLED' if requests==0 else 'ACTUAL_ZERO' if actual==0 else 'ACTUAL_REPORTED',
        'cache_hits':summed('cache_hits'),'quality_metrics_available':isinstance(quality,dict),
        'accounted_tokens':budget.get('used',{}).get('total_tokens')}
    full=read('full_audit_report.json')
    raw=read('audit_raw.json');flags=read('audit_flags.json');before=read('before.json');after=read('after.json')
    observations=image_observations(root)
    atomic_json(root/'image_observations.json',observations)
    decisions=read('auto_decisions.json').get('items',[]);deferred=read('deferred_items.json').get('items',[])
    plan=read('plan.v2.json');dry=read('dry_run.json');receipt=read('apply_receipt.json');retry=read('translation_retry.json')
    executor={key:receipt.get(key,result.get(key)) for key in ('site_save_calls','upload_calls','translate_calls','status_calls')}
    if executor['site_save_calls'] is None:executor['site_save_calls']=read('save_attempt.json').get('site_save_calls')
    if executor['upload_calls'] is None:executor['upload_calls']=read('upload_receipts.json').get('upload_calls')
    if type(retry.get('translate_calls')) is int:executor['translate_calls']=(executor.get('translate_calls') or 0)+retry['translate_calls']
    executor['publish_calls']=0
    observed=getattr(writer,'metrics',None)
    if isinstance(observed,dict):executor['current_command_observed']=observed
    counts=Counter(row['action'] for row in decisions if row.get('decision')=='AUTO_SAFE')
    details=[]
    def at(snapshot,pool,index):
        try:return snapshot.get('images',{}).get(pool,[])[index]
        except (IndexError,KeyError,TypeError):return None
    for row in decisions:
        if row.get('decision')!='AUTO_SAFE':continue
        target=row['target'];pool,index=target.get('pool'),target.get('index');old=None;new=None
        if pool is not None and type(index) is int:
            old=at(before,pool,index)
            if row['action'] in {'DELETE_REDUNDANT','DELETE'}:new='REMOVED'
            else:
                position=(plan.get('post_actions') or {}).get('target_positions',{}).get(target.get('image_id'),target)
                new=at(after,position['pool'],position['index']) if after else 'UPLOAD_TOKEN:'+row['candidate_asset']['sha256'][:16] if row.get('candidate_asset') else row['source'].get('url')
        elif row['action'] in {'TITLE_REWRITE','BRAND_CODE'}:
            field='titleEn' if row['action']=='TITLE_REWRITE' else 'brandId';old=before.get(field);new=after.get(field,plan.get('desired',{}).get(field))
        elif row['action']=='SKU_ASSIGN':new=row.get('row_assignments') or row.get('assignments')
        details.append({'item_id':row['item_id'],'action':row['action'],'target':target,'before':old,'after':new,'source':row['source'],'evidence_ids':row['evidence_ids'],'checks':row['checks']})
    run_times=metrics.setdefault('timing_ms_by_run',{})
    if result.get('run_id') and type(result.get('total_elapsed_ms')) in (int,float):run_times[result['run_id']]=result['total_elapsed_ms']
    timing=dict(metrics.get('timing',{}));timing['total_ms']=round(sum(run_times.values()),3) if run_times else result.get('total_elapsed_ms',timing.get('total_ms'))
    model_budget={}
    path=root/'budget.sqlite'
    if path.is_file():
        connection=sqlite3.connect('file:'+quote(path.resolve().as_posix(),safe='/:')+'?mode=ro',uri=True)
        try:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name='model_scope'").fetchone():
                scope=connection.execute('SELECT job,policy,status FROM model_scope').fetchall()
                entries=connection.execute('SELECT id,state,reserved,reserved_usd,actual,usd,usage,metadata FROM model_calls').fetchall()
                model_budget={'scope':scope,'requests':[{'request_id':r[0],'state':r[1],'reserved_tokens':r[2],'reserved_usd':r[3],'reported_tokens':r[4],'reported_usd':r[5],'raw_usage':json.loads(r[6]) if r[6] else None,'metadata':json.loads(r[7])} for r in entries], 'SPEND_CAP_GUARANTEED':False}
                atomic_json(root/'model_budget_summary.json',model_budget)
        finally:connection.close()
    data={'schema':'automatic-report/v1','status':status,'technical_status':result.get('technical_status',status),'identity':{'pid':job['pid'],'shop':job['shop_id'],'job_id':job['job_id'],'automation_policy_sha256':read('automation_policy_summary.json').get('sha256')},
          'audit':{'image_occurrences':sum(r.get('kind') in {'main','detail','sku'} for r in raw.get('images',[])),'machine_anomalies':len(flags.get('anomalies',[])),'deferred_items':len(deferred),
                   'image_observations':'image_observations.json','full_audit_status':full.get('audit_status'),
                   'full_compliance_status':full.get('compliance_status'),'full_unresolved_count':full.get('unresolved_count'),
                   'full_evidence_manifest':'full_audit_evidence_manifest.json' if full else None},
          'deferred_summary':summarize_deferred(root,deferred),
          'excluded_findings':[finding for finding in flags.get('anomalies',[]) if isinstance(finding,dict) and
              (finding.get('type','').startswith('title') or finding.get('type') in {'modelCode_missing','modelCode_title_inclusion','brand_rule'}) and
              read('automation_policy_summary.json').get('config',{}).get('allow_actions',{}).get('TITLE_REWRITE') is not True],
          'ai':ai,'budget':{'audit_and_models':budget,'writes':write_budget,'controlled_models':model_budget},'timing_ms':timing,
          'actions':{'planned_safe_counts':dict(counts),'executed_safe_counts':dict(counts) if executor.get('site_save_calls')==1 else {}},
          'action_details':details,'conditional_transitions':read('conditional_decisions.json',{'items':[]})['items'],'deferred':deferred,'dry_run':dry,'executor':executor,
          'verification':{'structure':read('final_check.json',read('verification.json')),'content':read('content_validation.json'),'recovery':read('recovery_readback.json'),'overall_status':status},
          'unverified_items':(['PROVIDER_USAGE_UNKNOWN'] if actual is None else [])+
              (['MODEL_METRICS_INCOMPLETE'] if coverage=='INCOMPLETE' else [])}
    from mye_c_automation.title_generation import summary as title_summary
    data['title']=title_summary(root)
    if job.get('image_workflow')=='v2':
        inventory=read('full_inventory.json');judgements=read('full_ai_judgements.json');quality_records=read('v2_quality.json').get('items',[])
        occurrences=inventory.get('occurrences',[]);valid_refs=[o for o in occurrences if o.get('sha256')]
        by_model={}
        for source in sources:
            for call in source.get('calls',[]):
                if not call.get('called'):continue
                row=by_model.setdefault(call['model'],dict(requests=0,known_total_tokens=0,unknown_usage_calls=0,total_tokens=0))
                row['requests']+=1
                if type(call.get('total_tokens')) is int:row['known_total_tokens']+=call['total_tokens']
                else:row['unknown_usage_calls']+=1
        for row in by_model.values():row['total_tokens']=None if row['unknown_usage_calls'] else row['known_total_tokens']
        data['ai']['by_model']=by_model
        data['v2_workflow']=dict(pools=dict(Counter(o['pool'] for o in occurrences if o.get('target_type')=='image_slot')),
            sku_references=sum(o.get('target_type')=='sku_reference' for o in occurrences),unique_images=len(inventory.get('contents',{})),
            duplicate_references=len(valid_refs)-len(inventory.get('contents',{})),source_unavailable=sum(not o.get('sha256') for o in occurrences),
            audit_actions=dict(Counter(r['decision'] for r in judgements.values())),
            quality_attempts=quality_records,sku=read('v2_sku_selection.json'),uploads=read('upload_receipts.json'),
            visual_rule_adjustments=[dict(sha256=digest,adjustments=row['policy_adjustments']) for digest,row in judgements.items() if row.get('policy_adjustments')],
            content_groups=plan.get('post_actions',{}).get('content_groups',[]),
            save=read('save_attempt.json'),readback=read('content_validation.json'),non_image_fields_protected=read('content_validation.json').get('protected_fields_exact'))
    metrics.update(automatic_report=data,executor=executor,timing=timing)
    metrics.setdefault('ai',{}).update(requests=requests,total_tokens=actual,usage_available=actual is not None)
    atomic_json(root/'run_metrics.json',metrics);atomic_json(root/'report_data.json',data)
    text=f"# 商品自动审核与整改 {job['pid']}\n\nShop: {job['shop_id']} · Job: {job['job_id']}\n\nStatus: **{status}**\n\n"
    text+=f"审核图片：{data['audit']['image_occurrences']}；待处理项：{len(deferred)}；实际 Token：{actual if actual is not None else 'UNKNOWN'}。\n\n"
    if full:text+='完整审核：'+str(full.get('audit_status'))+'；合规结论：'+str(full.get('compliance_status'))+'；未确认：'+str(full.get('unresolved_count'))+'。原始覆盖和逐项证据见 full_audit_report.json / full_audit_evidence_manifest.json。\n\n'
    text+='## 执行与验证\n\n```json\n'+json.dumps({'actions':data['actions'],'executor':executor,'timing_ms':timing,'ai':ai,'verification':data['verification']},ensure_ascii=False,indent=2)+'\n```\n\n'
    text+='## 逐项变更与证据\n\n```json\n'+json.dumps(details,ensure_ascii=False,indent=2)+'\n```\n\n## 暂缓项目（原引用保留）\n\n'
    text+='原始暂缓记录 '+str(len(deferred))+' 条；涉及 '+str(data['deferred_summary']['unique_image_contents'])+' 份独立图片内容。重复业务位置、SKU行和范围外字段分开见report_data.json的deferred_summary。\n\n'
    for row in deferred:text+='- '+row['item_id']+': '+', '.join(row.get('reason_codes',[]))+'\n'
    text+='\n完整机器记录：report_data.json；逐图片独立信号：image_observations.json。来源、质量、预算、预演与回读证据均保留在同一 Job 目录。缺失 usage 标 UNKNOWN，不等同于零 Token。\n'
    (root/'report.md').write_text(text,encoding='utf-8')
    return data

if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser(description='Export existing per-image observations offline; never calls a site or model')
    parser.add_argument('directory',type=Path);parser.add_argument('--output',required=True,type=Path)
    args=parser.parse_args();atomic_json(args.output,image_observations(args.directory))
