"""URL/configuration entry; all business execution belongs to workflow_runner."""
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from datetime import datetime,timezone
from urllib.parse import urlsplit

from mye_c_automation.job_manager import JobManager, atomic_json
from mye_c_automation.paths import config_root, initialize_data

BATCH_PROGRESS_INTERVAL = 15


def _load(path):
    try:return json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError,ValueError,TypeError):raise ValueError('CONFIG_FILE_INVALID: '+Path(path).name) from None


def product_id_from_url(url,base):
    try:
        target=urlsplit(url);site=urlsplit(base)
        origin=lambda p:(p.scheme,p.hostname,p.port or 443)
        match=re.fullmatch(r'/products/([1-9][0-9]*)/?',target.path)
        valid=(origin(target)==origin(site) and target.scheme=='https' and target.hostname
               and not any((target.username,target.password,target.query,target.fragment))
               and site.path in ('','/') and match)
        if not valid:raise ValueError()
        return int(match[1])
    except (ValueError,TypeError,AttributeError):raise ValueError('PRODUCT_URL_MUST_MATCH_CONFIGURED_SITE') from None


@contextmanager
def _runtime_environment(directory,root,*,require_model_key=True):
    names=('VLM_API_KEY','MYEC_CONFIG_DIR','MYEC_DATA_ROOT')
    before={key:os.environ.get(key) for key in names}
    try:
        if not os.environ.get('VLM_API_KEY'):
            from mye_c_automation.configuration import model_api_key
            key=model_api_key(directory)
            if isinstance(key,str) and key.strip():
                os.environ['VLM_API_KEY']=key
            elif require_model_key:
                raise ValueError('MODEL_API_KEY_MISSING')
        os.environ['MYEC_CONFIG_DIR']=str(directory);os.environ['MYEC_DATA_ROOT']=str(root)
        yield
    finally:
        for key,value in before.items():
            if value is None:os.environ.pop(key,None)
            else:os.environ[key]=value


def _writer(config, *, select_shop=None):
    from mye_c_automation.site_client import _SiteTransport
    from mye_c_automation.executor.site_write_client import SiteWriteClient
    transport = _SiteTransport(cfg=config,verify_tls=True)
    if select_shop is not None:
        transport.select_shop(select_shop)
    return SiteWriteClient(transport)


def _reader(config, *, select_shop=None):
    from mye_c_automation.site_client import ReadOnlySiteClient, _SiteTransport
    if select_shop is None:
        return ReadOnlySiteClient(config)
    transport = _SiteTransport(cfg=config, verify_tls=True)
    transport.select_shop(select_shop)
    return ReadOnlySiteClient.from_transport(transport)


def _progress(directory,message):
    with (directory/'process_events.jsonl').open('a',encoding='utf-8') as stream:
        stream.write(json.dumps(dict(at=datetime.now(timezone.utc).isoformat(),message=message),ensure_ascii=False)+'\n')
    print(message,file=sys.stderr,flush=True)


def _summary(directory,job,result,preflight=None):
    deferred=_load(directory/'deferred_items.json')['items'] if (directory/'deferred_items.json').exists() else []
    deferred.extend(result.get('recovery_review_items', []))
    independent=_load(directory/'independent_verification.json') if (directory/'independent_verification.json').exists() else {}
    models=dict(requests=0,gateway_reported_tokens=None,usage_complete=False)
    db_path=directory/'budget.sqlite'
    if db_path.exists():
        db=sqlite3.connect(db_path)
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='model_calls'").fetchone():
                count,known,total=db.execute('SELECT count(*),count(actual),sum(actual) FROM model_calls').fetchone()
                models=dict(requests=count,gateway_reported_tokens=total if count==known else None,usage_complete=count==known)
        finally:db.close()
    status=result.get('status','REVIEW_REQUIRED')
    from mye_c_automation.title_generation import summary as title_summary
    out=dict(status=status,technical_status=result.get('technical_status',status),job_id=job['job_id'],pid=job['pid'],shop=job['shop_id'],
        read_only=job['mode']=='audit',whole_product_clean=status in {'AUTO_VERIFIED','CLEAN'} and not deferred,
        deferred_count=len(deferred),deferred_items=[dict(target=r.get('target'),reasons=r.get('reason_codes')) for r in deferred],
        site_save_calls=result.get('site_save_calls',0),upload_calls=result.get('upload_calls',0),models=models,title=title_summary(directory),
        independent_verification={k:independent[k] for k in ('ok','description_exact','protected_fields_exact','title_exact','sku_references_exact','evidence_directory') if k in independent},
        report=str(directory/'report.md'),evidence_directory=str(directory),result_path=str(directory/'process_result.json'))
    if preflight:out['main_count_preflight']=preflight
    for key in ('final_review','local_watermarks','formal_processing','published_review'):
        if key in result:
            out[key]=result[key]
    if result.get('final_review'):
        out['message']='本地水印处理完成，最终图片已交后台复审。'
    if result.get('discovery'):
        out['discovery']=result['discovery']
        out['read_only']=True
        out['message']='原图已进入后台水印发现流程，本轮跳过商品。'
    if result.get('existing_state_findings'):
        out['existing_state_findings']=result['existing_state_findings']
    quality_path=directory/'v2_quality.json'
    if quality_path.exists():
        from .global_styles import publication_results
        reports=_load(quality_path).get('watermark_results',{})
        if reports:
            out['watermark_publication']=publication_results(reports,independent)
            if job.get('watermark_sources'):
                out['whole_product_clean']=False
                out['watermark_recheck']={sha:dict(removal=reports[sha]['status'],
                    publication=out['watermark_publication'][sha]) for sha in job['watermark_sources'] if sha in reports}
            if any(row.get('overlay_review_reasons') or row['status']=='OVERLAY_REVIEW_REQUIRED' for row in reports.values()):
                out['whole_product_clean']=False
    watermark_plan=directory/'watermark_preflight.json'
    if watermark_plan.is_file():
        entries=_load(watermark_plan)['items']
        out['watermark_preflight']={
            'path':str(watermark_plan),
            'image_decisions':{decision:sum(item['decision']==decision for item in entries.values())
                               for decision in ('REMOVE_TEXT','KEEP','REVIEW')},
            'region_decisions':{decision:sum(item['regions'][decision] for item in entries.values())
                                for decision in ('REMOVE_TEXT','KEEP','REVIEW')},
        }
    audit_report=directory/'full_audit_report.json'
    if audit_report.is_file():
        watermark_review=_load(audit_report).get('watermark_review')
        if watermark_review is not None:
            out['watermark_review']=watermark_review
    if 'product_status_transition' in result:
        out['product_status_transition']=result['product_status_transition']
    atomic_json(directory/'process_result.json',out)
    from .watermark_rechecks import record_result
    if not result.get('final_review'):
        record_result(directory,job,out)
    return out


def _run_batch_product(url, **options):
    payload = json.dumps({'url': url, **options}, default=str)
    child = subprocess.run(
        [sys.executable, '-u', '-m', 'mye_c_automation.one_command'],
        input=payload, stdout=subprocess.PIPE, encoding='utf-8',
        env=dict(os.environ, PYTHONIOENCODING='utf-8', MYEC_WATERMARK_REVIEW_IN_SUMMARY='1'),
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    if child.returncode:
        raise ValueError('PRODUCT_WORKER_FAILED')
    result = json.loads(child.stdout.splitlines()[-1])
    if not isinstance(result, dict) or 'status' not in result:
        raise ValueError('INVALID_PRODUCT_WORKER_RESULT')
    return result


def _restart_interrupted_scheduled_job(work, job, account):
    """Release only the original job's provably unstarted reservation."""
    from mye_c_automation.account_coordination import account_lock
    from mye_c_automation.execution_ledger import ExecutionLedger

    if any((work/name).exists() for name in ('product_status_transition.json','save_attempt.json','apply_receipt.json')):
        return False
    result_path=work/'automatic_result.json'
    if result_path.exists() and _load(result_path).get('remediation_status')!='NOT_RUN':
        return False
    journal=work/'local_execution.json'
    if journal.exists() and _load(journal).get('state')!='RESERVED':
        return False
    identity=(account,job['shop_id'],job['pid'],job['job_id'])
    with account_lock(account):
        ledger=ExecutionLedger()
        try:
            state=ledger.state(*identity)
            if state=='RESERVED':
                ledger.prewrite_failed(*identity)
                return True
            if state=='PREWRITE_FAILED':
                return True
            return state is None and not journal.exists()
        finally:
            ledger.close()


def process_batch(urls,*,config_dir=None,data_dir=None,shop=None,audit_only=False,select_shop=False):
    """Run ordered groups of concurrent product jobs using one verified shop."""
    from concurrent.futures import FIRST_COMPLETED,ThreadPoolExecutor, wait
    from mye_c_automation.automation_policy import AutomationPolicy
    from mye_c_automation.batch_scheduler import BATCH_STOP_CODES, ITEM_SKIP_CODES, classify_batch_exception, outcome_codes

    directory=config_root(config_dir)
    config=_load(directory/'site.local.json')
    pids=[product_id_from_url(url,config.get('base')) for url in urls]
    if not pids or len(pids)!=len(set(pids)):raise ValueError('INVALID_BATCH')
    policy=AutomationPolicy.load(directory/'automation.local.json')
    width=min(5,policy.config['max_products_per_run'])
    allowed=set(policy.config['pid_allowlist'])
    unauthorized=[pid for pid in pids if allowed and pid not in allowed]
    if unauthorized:
        raise ValueError('以下商品不在公共配置的授权范围内：'+', '.join(map(str,unauthorized)))
    if select_shop:
        policy.authorize(pids[0],shop,[],product_count=min(width,len(pids)),execution=not audit_only)
    scope={'select_shop':shop} if select_shop else {}
    current=_reader(config,**scope).current_shop()
    if type(current) is not int or current<=0:raise ValueError('SHOP_CONTEXT_UNVERIFIED')
    if shop is not None and shop!=current:raise ValueError('SHOP_MISMATCH')
    for pid in pids:
        policy.authorize(pid,current,[],product_count=min(width,len(pids)),execution=not audit_only)
    urls_by_pid=dict(zip(pids,urls))

    def run_one(pid,group_size):
        print(f'正在处理商品 {pid}',file=sys.stderr,flush=True)
        try:
            result=_run_batch_product(urls_by_pid[pid],config_dir=directory,data_dir=data_dir,shop=current,
                audit_only=audit_only,product_count=group_size,parallel_audit=True,
                expected_policy_sha256=policy.sha256,batch_marker=batch_marker,select_shop=select_shop)
        except Exception as exc:
            result=classify_batch_exception(exc,fallback='ERROR' if audit_only else 'APPLY_UNKNOWN')
        details=[str(pid),result['status']]
        details.extend(result[key] for key in ('job_id','report','message','error')
                       if isinstance(result.get(key),str) and result[key])
        print('商品 '+' · '.join(details),file=sys.stderr,flush=True)
        return {'pid':pid,'shop':current,'result':result}

    items=[]
    halted=False
    started=perf_counter()
    with TemporaryDirectory(prefix='myec-batch-') as batch_directory, \
            ThreadPoolExecutor(max_workers=min(width,len(pids))) as workers:
        batch_marker = None if audit_only else str(Path(batch_directory) / 'write-in-progress')
        offset=0
        group_number=0
        while offset<len(pids):
            group=pids[offset:offset+width]
            offset+=len(group)
            group_number+=1
            print(f'第 {group_number} 批 · {len(group)} 件',file=sys.stderr,flush=True)
            futures={workers.submit(run_one,pid,len(group)):pid for pid in group}
            pending=set(futures)
            while pending:
                done,pending=wait(pending,timeout=BATCH_PROGRESS_INTERVAL,return_when=FIRST_COMPLETED)
                outcomes=[f.result()['result'] for f in done]
                halted=halted or any(outcome_codes(result) & BATCH_STOP_CODES for result in outcomes)
                for result in outcomes:
                    if not halted and result['status'] in {'DISCOVERY_QUEUED','FINAL_REVIEW_QUEUED'} and offset<len(pids):
                        pid=pids[offset]
                        offset+=1
                        future=workers.submit(run_one,pid,len(group))
                        futures[future]=pid
                        pending.add(future)
                if pending and not done:
                    active=', '.join(str(pid) for future,pid in futures.items() if future in pending)
                    print(f'本批已返回 {len(futures)-len(pending)}/{len(futures)} 件，仍在处理：{active}',
                          file=sys.stderr,flush=True)
            rows=[future.result() for future in futures]
            items.extend(rows)
            if halted:
                break
    not_started=pids[len(items):]
    if not_started:
        print('未启动商品：'+', '.join(map(str,not_started)),file=sys.stderr,flush=True)
    skipped=[row['pid'] for row in items if outcome_codes(row['result']) & ITEM_SKIP_CODES
             and not outcome_codes(row['result']) & BATCH_STOP_CODES]
    return {'schema':'auto-batch/v1','items':items,'halted':halted,'not_started':not_started,'skipped_ids':skipped,
            'elapsed_ms':round((perf_counter()-started)*1000,3),
            'product_concurrency':min(width,len(pids)),'write_concurrency':1}


def process_product(url,*,config_dir=None,data_dir=None,shop=None,audit_only=False,resume=None,
                    product_count=1,parallel_audit=False,expected_policy_sha256=None,
                    scheduled_account=None,on_job_created=None,batch_marker=None,watermark_sources=None,select_shop=False,_local_parent=None):
    """Run one configured product to a truthful terminal result, without prompts."""
    from mye_c_automation.automation_policy import AutomationPolicy
    from mye_c_automation.account_coordination import account_lock, execution_scope
    from mye_c_automation.configuration import load_image_options
    from mye_c_automation.download_manager import load_download_options
    from mye_c_automation.model_config import load_config
    from .watermark_discovery import needs_discovery,queue_directory,wake
    directory=config_root(config_dir);config=_load(directory/'site.local.json')
    pid=product_id_from_url(url,config.get('base'))
    policy=AutomationPolicy.load(directory/'automation.local.json')
    if expected_policy_sha256 is not None and policy.sha256!=expected_policy_sha256:
        raise ValueError('AUTOMATION_POLICY_CHANGED')
    profile=load_config(directory/'model.local.json')
    options=load_image_options(directory/'image-options.local.json')
    load_download_options(directory)
    execution=not audit_only
    # Check disabled policies/PID restrictions before creating any network session.
    if execution and not policy.config['enabled']:raise ValueError('AUTO_APPLY_DISABLED')
    if policy.config['pid_allowlist'] and pid not in policy.config['pid_allowlist']:raise ValueError('PID_NOT_AUTHORIZED')
    if shop is not None:policy.authorize(pid,shop,[],product_count=product_count,execution=execution)
    if select_shop and shop is None:raise ValueError('SHOP_SELECTION_INVALID')
    scope={'select_shop':shop} if select_shop else {}
    root=initialize_data(data_dir);manager=JobManager(root/'jobs')
    wake(queue_directory(manager.root,directory),directory)
    if execution and _local_parent is None:
        from .watermark_continuation import wake as wake_formal
        wake_formal(manager.root,directory)
    mode='audit' if audit_only else 'auto_apply'
    recorded=None
    if resume:
        job=manager.load(resume);work=manager.directory(resume)
        watermark_sources=job.get('watermark_sources',watermark_sources)
        invocation=_load(work/'process_invocation.json')
        if invocation.get('scheduled_account') != scheduled_account:raise ValueError('RESUME_SCHEDULE_SCOPE_MISMATCH')
        saved_parent=invocation.get('local_parent')
        if saved_parent:
            if _local_parent is not None and Path(_local_parent).resolve()!=Path(saved_parent).resolve():
                raise ValueError('FORMAL_PARENT_SCOPE_CHANGED')
            _local_parent=Path(saved_parent).resolve()
        preflight_resume=invocation.get('phase')=='main_count_preflight'
        if (job['pid'],job['mode'])!=(pid,mode) or not preflight_resume and (job.get('model_config'),job.get('image_options'))!=(profile,options):raise ValueError('RESUME_CONFIGURATION_OR_PRODUCT_MISMATCH')
        if shop is not None and job['shop_id']!=shop:raise ValueError('RESUME_SHOP_MISMATCH')
        if invocation['policy_sha256']!=policy.sha256 or invocation['url']!=url:raise ValueError('RESUME_POLICY_OR_URL_MISMATCH')
        if (work/'process_result.json').exists():
            recorded=_load(work/'process_result.json')
            if recorded.get('technical_status') not in {'APPLY_UNKNOWN','CONTENT_REVIEW_REQUIRED','TRANSLATION_PENDING','STATUS_TRANSITION_UNVERIFIED'}:return recorded
    require_key=(_local_parent is not None or watermark_sources is not None
                 or bool(resume and invocation.get('phase')!='local_watermarks'))
    with execution_scope(root), _runtime_environment(directory,root,require_model_key=require_key), ExitStack() as product_scope:
        from mye_c_automation.workflow_runner import advance_completed_product,run_automatic,run_main_count_preflight,resume_main_count_preflight
        reader=_reader(config,**scope);current=reader.current_shop()
        if type(current) is not int or current<=0:raise ValueError('SHOP_CONTEXT_UNVERIFIED')
        if shop is not None and shop!=current:raise ValueError('SHOP_MISMATCH')
        shop=current;policy.authorize(pid,shop,[],product_count=product_count,execution=execution)
        account=reader.account_fingerprint()
        if scheduled_account is not None and (not execution or account!=scheduled_account):
            raise ValueError('SCHEDULE_ACCOUNT_OR_MODE_MISMATCH')
        if execution:
            from mye_c_automation.execution_ledger import bind_existing_ledger
            product_scope.enter_context(account_lock(('product',account,shop,pid)))
            product_scope.enter_context(bind_existing_ledger(account,shop,pid,resume))
        preflight=None
        if resume and (job.get('account_fingerprint') not in (None,account) or job['shop_id']!=shop):
            raise ValueError('RESUME_ACCOUNT_MISMATCH')
        if _local_parent is not None:
            parent_dir=Path(_local_parent).resolve()
            if parent_dir.parent!=manager.root.resolve() or not execution:
                raise ValueError('FORMAL_PARENT_SCOPE_CHANGED')
            parent=manager.load(parent_dir.name)
            parent_invocation=_load(parent_dir/'process_invocation.json')
            if (parent['pid']!=pid or parent['shop_id']!=shop or parent.get('mode')!='auto_apply'
                    or parent.get('account_fingerprint')!=account or parent_invocation.get('policy_sha256')!=policy.sha256
                    or parent_invocation.get('phase')!='local_watermarks'
                    or parent_invocation.get('scheduled_account')!=scheduled_account):
                raise ValueError('FORMAL_PARENT_SCOPE_CHANGED')
            if not resume:
                from .product_state import canonical_state_hash
                if canonical_state_hash(reader.product(pid))!=parent['input_state_sha256']:
                    raise ValueError('STATE_DRIFT')
        if scheduled_account is not None and resume and recorded is None and invocation.get('phase')!='local_watermarks':
            if _restart_interrupted_scheduled_job(work,job,account):
                _progress(work, f'商品 {pid} · 上一次任务在写入前中断，将重新审核。')
                manager.finish_automatic(resume,'PREWRITE_FAILED')
                preflight=invocation.get('main_count_preflight')
                resume=None
        if scheduled_account is not None and not resume:
            current_product=reader.product(pid)
            if current_product.get('id')!=pid or reader.current_shop()!=shop:
                raise ValueError('SCHEDULE_PRODUCT_CONTEXT_MISMATCH')
            if current_product.get('status')!='PENDING':
                return dict(status='NO_LONGER_PENDING',pid=pid,shop=shop)
        def independent():return _reader(config,**scope)
        def finish(result, preflight):
            current_job=manager.load(job['job_id'])
            transition=None if current_job.get('watermark_sources') else advance_completed_product(work,current_job,result,policy,lambda:_writer(config,**scope),independent,
                lock_timeout=900 if parallel_audit else 30,batch_marker=batch_marker)
            if transition is not None:
                verified=transition['status']=='VERIFIED'
                result=dict(result,product_status_transition=transition,
                            technical_status=result['status'] if verified else 'STATUS_TRANSITION_UNVERIFIED')
                _progress(work,f"商品 {pid} · "+('已确认进入待生图。' if verified else '待生图状态尚未确认，请查看任务结果。'))
            if (_local_parent is not None and (work/'independent_verification.json').is_file()
                    and _load(work/'independent_verification.json').get('ok')
                    and (result.get('site_save_calls') or (transition and transition.get('status')=='VERIFIED'))):
                from .watermark_discovery import queue_published_changes
                result=dict(result,published_review=queue_published_changes(work,current_job,_local_parent,reader))
            return _summary(work,current_job,result,preflight)
        if resume and preflight_resume:
            preflight=resume_main_count_preflight(manager,resume,independent(),scheduled=scheduled_account is not None)
            if preflight['status'] not in {'AUTO_VERIFIED','NOT_NEEDED'}:
                return dict(preflight,phase='main_count_preflight',job_id=resume)
            resume=None
        if resume:
            if recorded and recorded.get('technical_status')=='STATUS_TRANSITION_UNVERIFIED':
                return finish(recorded,invocation.get('main_count_preflight'))
            if (work/'product_status_transition.json').exists():
                return finish(_load(work/'automatic_result.json'),invocation.get('main_count_preflight'))
            if (work/'local_execution.json').exists():
                from mye_c_automation.workflow_runner import resume_verification
                result=resume_verification(manager,resume,reader,independent_reader_factory=independent)
                return finish(result,invocation.get('main_count_preflight'))
        else:
            from .source_store import resolve_store
            current_product=reader.product(pid)
            if current_product.get('id')!=pid or reader.current_shop()!=shop:
                raise ValueError('SHOP_CONTEXT_UNVERIFIED')
            store=resolve_store(current_product,manager.root,account)
            limits=dict(ai_requests=policy.config['max_ai_requests_per_job'],full_resolution_images=10000,site_save=1)
            job=manager.create(pid,shop,limits,mode=mode,image_workflow='v2',image_options=options,model_config=profile,
                watermark_sources=watermark_sources,source_store=store,
                model_budget=dict(mode='RECORD_ONLY',usage_source='GATEWAY_REPORTED_UNVERIFIED'))
            local_pass=(_local_parent is None and preflight is None and watermark_sources is None and bool(store) and not needs_discovery(job))
            if execution and not local_pass and preflight is None and watermark_sources is None and not needs_discovery(job):
                preflight_job=None
                def created(value):
                    nonlocal preflight_job
                    preflight_job=value
                    atomic_json(manager.directory(value['job_id'])/'process_invocation.json',dict(url=url,pid=pid,shop=shop,mode=mode,policy_sha256=policy.sha256,phase='main_count_preflight',scheduled_account=scheduled_account,local_parent=str(_local_parent) if _local_parent else None))
                    if on_job_created is not None:on_job_created(value['job_id'])
                    _progress(manager.directory(value['job_id']),f'商品 {pid} · 正在删除原首图并核验保存结果。')
                try:preflight=run_main_count_preflight(manager,pid,shop,policy,_writer(config,**scope),independent,
                    on_job_created=created,lock_timeout=900 if parallel_audit else 30,expected_store=store,
                    required_status='PENDING' if scheduled_account is not None else None,batch_marker=batch_marker)
                except Exception:
                    manager.transition(job['job_id'],'CANCELLED')
                    if preflight_job:
                        path=manager.directory(preflight_job['job_id']);journal=_load(path/'local_execution.json') if (path/'local_execution.json').exists() else {}
                        if journal.get('state') in {'APPLY_UNKNOWN','STRUCTURE_CHECKED'}:
                            return dict(status='APPLY_UNKNOWN',technical_status='APPLY_UNKNOWN',phase='main_count_preflight',job_id=preflight_job['job_id'],pid=pid,shop=shop,retry_save_allowed=False,evidence_directory=str(path))
                    raise
                if preflight['status'] in {'REVIEW_REQUIRED','NO_LONGER_PENDING','BATCH_WRITE_BLOCKED','APPLY_UNKNOWN'}:
                    manager.transition(job['job_id'],'CANCELLED')
                    return preflight
            work=manager.directory(job['job_id'])
            atomic_json(work/'process_invocation.json',dict(url=url,pid=pid,shop=shop,mode=mode,policy_sha256=policy.sha256,
                policy_file=str(policy.path),config_directory=str(directory),main_count_preflight=preflight,
                scheduled_account=scheduled_account,phase='local_watermarks' if local_pass else 'full_product',
                local_parent=str(_local_parent) if _local_parent else None))
            if on_job_created is not None:on_job_created(job['job_id'])
        if _load(work/'process_invocation.json').get('phase')=='local_watermarks':
            from .watermark_handoff import prepare_final_review, write_report
            _progress(work,f"商品 {pid} · 正在匹配店铺 {job['watermark_store']} 的样式并进行本地修复。")
            job=manager.bind_account(job['job_id'],account)
            result=prepare_final_review(manager,job,reader,policy)
            job=manager.load(job['job_id'])
            if execution:
                from .watermark_continuation import enqueue as continue_formal
                result['formal_processing']=continue_formal(work,job,config_dir=directory,data_dir=root,
                    product_count=product_count,select_shop=select_shop,scheduled_account=scheduled_account)
            if _load(work/'state.json')['state']=='AUDITED':
                manager.transition(job['job_id'],'FINAL_REVIEW_QUEUED')
            write_report(work,pid,result)
            _progress(work,f"商品 {pid} · {result['final_review']['unique_images']} 张最终图片已交后台复审，可以处理下一个商品。")
            return _summary(work,job,result)
        if needs_discovery(job):
            reason='未确定来源店铺' if not job['watermark_store'] else f"店铺 {job['watermark_store']} 没有已确认样式"
            _progress(work,f"商品 {pid} · {reason}，正在准备后台审核的原图。")
        else:
            _progress(work,f"商品 {pid} · "+('正在只读审核商品图片。' if not execution else
                '正在自动审核、整改并核验商品图片；任务 '+job['job_id']))
        if not execution or needs_discovery(job):
            from mye_c_automation.full_product_audit import run_full_audit
            if needs_discovery(job) and (work/'full_audit_report.json').exists():
                result=_load(work/'full_audit_report.json')
            else:
                result=run_full_audit(manager.root,pid,shop,reader,manager=manager,job=job)
            if result.get('discovery'):
                _progress(work,f'商品 {pid} · 店铺未确定或没有已确认样式，{result["discovery"]["unique_images"]} 张原图交给后台审核，本轮跳过。')
                return _summary(work,manager.load(job['job_id']),result)
            from mye_c_automation.title_generation import prepare_title
            title_rows=prepare_title(work,manager.load(job['job_id']),policy)
            title_review=any(row['action']=='WEB_DEFER' for row in title_rows)
            outcome=dict(status='REVIEW_REQUIRED' if result['unresolved_count'] or title_review else 'AUDITED',audit_status=result['audit_status'],read_only=True)
            if title_rows:
                from mye_c_automation.automatic_report import write
                write(work,manager.load(job['job_id']),outcome['status'],outcome)
            return _summary(work,manager.load(job['job_id']),outcome)
        try:
            result=run_automatic(manager,job,policy,writer=_writer(config,**scope),full_audit_reader=reader,
                independent_reader_factory=independent,parallel_audit=parallel_audit,batch_marker=batch_marker)
        except Exception:
            if (work/'automatic_result.json').exists():
                return _summary(work,manager.load(job['job_id']),_load(work/'automatic_result.json'),preflight)
            raise
        return finish(result,preflight)


if __name__=='__main__':
    try:
        print(json.dumps(process_product(**json.load(sys.stdin)),ensure_ascii=False))
    except (OSError,ValueError) as exc:
        from mye_c_automation.batch_scheduler import classify_batch_exception
        result = classify_batch_exception(exc, fallback='ERROR')
        print(json.dumps(dict(result, message=str(exc)), ensure_ascii=False))
