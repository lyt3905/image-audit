"""v2 read-only workflow. Unresolved judgement always stops for review."""
import argparse
from contextlib import ExitStack
import os
import json
from pathlib import Path
from mye_c_automation.job_manager import JobManager, atomic_json
from mye_c_automation.configuration import load_image_options

BUDGET_CONFIG = json.loads((Path(__file__).parent / 'config' / 'budget.v2.json').read_text(encoding='utf-8-sig'))
def configured_limits(config):
    limits = dict(config['limits'])
    token_limit = config.get('token_limit')
    if token_limit is not None:
        if type(token_limit) is not int or token_limit <= 0:
            raise ValueError('positive token_limit required')
        limits['total_tokens'] = token_limit
    return limits

LIMITS = configured_limits(BUDGET_CONFIG)


def validate_partial_followup(proof_path):
    """Recognize a known applied write with only unchanged unread references pending."""
    from mye_c_automation.plan_v2 import plan_hash
    from mye_c_automation.product_state import canonical_state_hash
    from mye_c_automation.v2_remediation import protected_snapshot
    from mye_c_automation.execution_ledger import operation_digest
    import hashlib
    proof=json.loads(Path(proof_path).read_text(encoding='utf-8'));root=Path(proof['evidence_root']).resolve()
    required={'job.json','plan.v2.json','expected_after.json','independent_after.json','apply_receipt.json','full_inventory.json','content_validation.json'}
    if proof.get('schema')!='partial-write-followup/v1' or not required<=set(proof['files']):raise ValueError('FOLLOWUP_EVIDENCE_MISSING')
    for name,digest in proof['files'].items():
        path=(root/name).resolve()
        if not path.is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest()!=digest:raise ValueError('FOLLOWUP_EVIDENCE_CHANGED')
    source=Path(proof['source_directory']).resolve()
    for name,digest in proof.get('source_files',{}).items():
        path=(source/name).resolve()
        if not path.is_relative_to(source) or hashlib.sha256(path.read_bytes()).hexdigest()!=digest:raise ValueError('FOLLOWUP_SOURCE_CHANGED')
    read=lambda n:json.loads((root/n).read_text(encoding='utf-8'))
    job=read('job.json');plan=read('plan.v2.json');receipt=read('apply_receipt.json');expected=read('expected_after.json');observed=read('independent_after.json');checked=read('content_validation.json')
    if ((plan['job_id'],plan['pid'],str(plan['shop']))!=(job['job_id'],job['pid'],str(job['shop_id'])) or
        receipt.get('job_id')!=job['job_id'] or receipt.get('account_fingerprint')!=job.get('account_fingerprint') or receipt.get('plan_sha256')!=plan_hash(plan) or
        receipt.get('apply_status')!='APPLY_MATCHED' or receipt.get('verification_ok') is not True or receipt.get('site_save_calls')!=1 or receipt.get('dry_run') is not False):raise ValueError('FOLLOWUP_PREVIOUS_WRITE_NOT_KNOWN')
    if canonical_state_hash(expected)!=canonical_state_hash(observed) or protected_snapshot(expected)!=protected_snapshot(observed):raise ValueError('FOLLOWUP_CURRENT_STATE_MISMATCH')
    if not checked.get('structure',{}).get('ok') or any(checked.get(k) is not True for k in ('description_exact','protected_fields_exact','sku_references_exact')) or not checked.get('items') or not all(r.get('ok') is True for r in checked['items']):raise ValueError('FOLLOWUP_APPLIED_SCOPE_NOT_VERIFIED')
    failures=[r for r in checked['image_readback'] if not r.get('ok')]
    unread={r['url'] for r in read('full_inventory.json')['occurrences'] if r.get('sha256') is None}
    if not failures or any(r.get('expected_sha256') is not None or r.get('url') not in unread for r in failures):raise ValueError('FOLLOWUP_KNOWN_REFERENCE_FAILED')
    return dict(account=job['account_fingerprint'],shop=job['shop_id'],pid=job['pid'],previous_job_id=job['job_id'],current_state_sha256=canonical_state_hash(observed),previous_operation=operation_digest(plan),unread_reference_count=len(failures),previous_business_status='INCOMPLETE')


def prepare_partial_followup(source_directory,verification_directory,reader):
    """Independent read-only reconciliation; preserve the source Job and failed audit."""
    import shutil,hashlib
    from mye_c_automation.v2_remediation import verify_content
    source=Path(source_directory).resolve();target=Path(verification_directory).resolve()
    if source==target or target.is_relative_to(source):raise ValueError('FOLLOWUP_MUST_NOT_REWRITE_SOURCE')
    target.mkdir()
    names=['job.json','plan.v2.json','audit_product.json','expected_after.json','apply_receipt.json','full_inventory.json','auto_decisions.json']
    if (source/'upload_receipts.json').exists():names.append('upload_receipts.json')
    job=json.loads((source/'job.json').read_text(encoding='utf-8'))
    if reader.account_fingerprint()!=job['account_fingerprint'] or str(reader.current_shop())!=str(job['shop_id']):raise ValueError('FOLLOWUP_CONTEXT_MISMATCH')
    source_files={n:hashlib.sha256((source/n).read_bytes()).hexdigest() for n in names}
    for name in names:shutil.copy2(source/name,target/name)
    verify_content(target,json.loads((source/'plan.v2.json').read_text(encoding='utf-8')),reader)
    names+=['independent_after.json','content_validation.json']
    proof=target/'followup-proof.json'
    atomic_json(proof,dict(schema='partial-write-followup/v1',evidence_root=str(target),source_directory=str(source),source_files=source_files,files={n:hashlib.sha256((target/n).read_bytes()).hexdigest() for n in names}))
    validate_partial_followup(proof)
    return proof


def run_main_count_preflight(manager,pid,shop,policy,writer,independent_reader_factory,*,execution_ledger=None,on_job_created=None,lock_timeout=30,downloader=None,required_status=None,batch_marker=None,expected_store=None):
    """Remove the first main image and matching references before AI review."""
    if policy.config.get('trim_seven_main_before_audit') is not True:return {'status':'NOT_NEEDED','model_requests':0}
    from mye_c_automation.account_coordination import account_lock
    from mye_c_automation.batch_scheduler import BatchWriteGate
    from mye_c_automation.execution_ledger import ExecutionLedger,operation_digest
    from mye_c_automation.executor.local import LocalExecutor
    from mye_c_automation.main_preprocessing import can_remove_first_main,collect_reference_content,preflight_readback_matches
    from mye_c_automation.plan_compiler import compile_main_count_preflight
    policy.authorize(pid,shop,[],execution=True)
    account=writer.account_fingerprint()
    batch = BatchWriteGate(batch_marker)
    with account_lock(account,timeout=lock_timeout):
        if batch.blocked():
            return dict(status='BATCH_WRITE_BLOCKED',pid=pid,shop=shop,model_requests=0)
        ledger=execution_ledger or ExecutionLedger()
        try:
            prior=ledger.latest(account,shop,pid)
            if prior and prior['state']=='APPLY_UNKNOWN':
                batch.begin()
                return dict(status='APPLY_UNKNOWN',technical_status='APPLY_UNKNOWN',pid=pid,shop=shop,
                            previous_job_id=prior['job_id'],retry_save_allowed=False,model_requests=0)
            if required_status is not None and ledger.scheduled_first_main_done(account,shop,pid):
                return dict(status='NOT_NEEDED',reason='SCHEDULED_FIRST_MAIN_ALREADY_REMOVED',model_requests=0)
        finally:
            if execution_ledger is None:ledger.close()
        if str(writer.current_shop())!=str(shop):raise ValueError('SHOP_CONTEXT_UNVERIFIED')
        product=writer.product(pid)
        if required_status is not None and product.get('status')!=required_status:
            return dict(status='NO_LONGER_PENDING',pid=pid,shop=shop,model_requests=0)
        if product.get('sourcePlatform') == 'xianyu':
            return dict(status='NOT_NEEDED',reason='XIANYU_FIRST_MAIN_PRESERVED',model_requests=0)
        if not can_remove_first_main(product):return {'status':'NOT_NEEDED','model_requests':0}
        if expected_store is not None:
            from .source_store import resolve_store
            if resolve_store(product,manager.root,account)!=expected_store:
                return dict(status='REVIEW_REQUIRED',reason='WATERMARK_SOURCE_STORE_CHANGED',model_requests=0)
        policy.authorize(pid,shop,['DELETE'],execution=True)
        job=manager.create(pid,shop,{'site_save':1,'uploads':0,'translate_title':0},mode='auto_apply')
        job=manager.bind_account(job['job_id'],account);job=manager.bind_input(job['job_id'],product)
        root=manager.directory(job['job_id'])
        if on_job_created is not None:on_job_created(job)
        atomic_json(root/'audit_account.json',{'account_fingerprint':account,'status':'VERIFIED'})
        config_dir=policy.path.parent if hasattr(policy,'path') else None
        content=collect_reference_content(root,product,downloader=downloader,config_dir=config_dir)
        source=product['images']['main'][0]
        matches=content['matched_sha256']
        if source not in matches or not can_remove_first_main(product,matches):
            unread_source=source not in matches
            result=dict(status='REVIEW_REQUIRED' if unread_source else 'NOT_NEEDED',
                reason='FIRST_MAIN_UNREADABLE' if unread_source else 'NO_DISTINCT_MAIN_REMAINS',
                phase='main_count_preflight',job_id=job['job_id'],pid=pid,shop=shop,
                model_requests=0,site_save_calls=0,upload_calls=0,
                unread_reference_urls=content['unread_urls'],evidence_directory=str(root))
            atomic_json(root/'main_preflight_result.json',result)
            manager.finish_automatic(job['job_id'],'DEFERRED')
            return result
        plan,compiled=compile_main_count_preflight(root,job,product,policy,content=content)
        manager.transition(job['job_id'],'NEEDS_REVIEW');manager.automatic_plan_ready(job['job_id'],compiled)
        live_dry_run(manager,job['job_id'],writer)
        ledger=execution_ledger or ExecutionLedger();owned=execution_ledger is None
        try:
            claim=ledger.claim(account,shop,pid,job['job_id'],job['input_state_sha256'],operation_digest(plan))
            atomic_json(root/'execution_reservation.json',claim)
            if not claim['ok']:raise ValueError('MAIN_PREFLIGHT_LEDGER_BLOCKED:'+claim['status'])
            ledger.register_job(job['job_id'],root)
            def before_remote_write():
                batch.begin()
                ledger.begin_side_effect(account,shop,pid,job['job_id'])
            LocalExecutor(writer,root,before_remote_write=before_remote_write).execute_auto(plan,policy)
            reader=independent_reader_factory()
            if reader.account_fingerprint()!=account or str(reader.current_shop())!=str(shop):raise ValueError('INDEPENDENT_ACCOUNT_MISMATCH')
            after=reader.product(pid);expected=json.loads((root/'expected_after.json').read_text(encoding='utf-8'))
            ok=preflight_readback_matches(expected,after,plan)
            atomic_json(root/'independent_after.json',after)
            atomic_json(root/'independent_preflight_verification.json',{'ok':ok,'model_requests':0,'scope':'FIRST_MAIN_MATCHING_PRODUCT_REFERENCES_REMOVED_OTHER_FIELDS_PRESERVED'})
            if not ok:raise ValueError('MAIN_PREFLIGHT_INDEPENDENT_READBACK_MISMATCH')
            if required_status is not None:ledger.record_scheduled_first_main(account,shop,pid,job['job_id'])
            ledger.finish(account,shop,pid,job['job_id'],'AUTO_VERIFIED');manager.finish_automatic(job['job_id'],'AUTO_VERIFIED')
            batch.confirm()
            return dict(status='AUTO_VERIFIED',job_id=job['job_id'],model_requests=0,site_save_calls=1,upload_calls=0,
                main_count_before=len(product['images']['main']),main_count_after=len(after['images']['main']),removed_url=source,
                removed_reference_urls=list(matches),unread_reference_urls=content['unread_urls'])
        except Exception:
            state=ledger.state(account,shop,pid,job['job_id'])
            if state=='RESERVED':ledger.prewrite_failed(account,shop,pid,job['job_id'])
            elif state=='APPLY_UNKNOWN':ledger.finish(account,shop,pid,job['job_id'],'CONTENT_REVIEW_REQUIRED')
            raise
        finally:
            if owned:ledger.close()


def _save_response_recorded(root, expected):
    from mye_c_automation.product_state import canonical_state_hash
    path = root / 'save_attempt.json'
    if not path.is_file():
        return False
    attempt = json.loads(path.read_text(encoding='utf-8'))
    return (attempt.get('state') == 'SAVED_RESPONSE_RECEIVED' and attempt.get('site_save_calls') == 1
            and attempt.get('expected_state_sha256') == canonical_state_hash(expected))


def resume_main_count_preflight(manager,job_id,reader,*,scheduled=False):
    """Reconcile the bound preflight save with no repeat PUT or model call."""
    from mye_c_automation.account_coordination import account_lock
    from mye_c_automation.execution_ledger import ExecutionLedger
    from mye_c_automation.executor.local import LocalExecutor
    from mye_c_automation.main_preprocessing import preflight_readback_matches, retained_main_sku_backfills
    job=manager.load(job_id);root=manager.directory(job_id)
    if reader.account_fingerprint()!=job['account_fingerprint'] or str(reader.current_shop())!=str(job['shop_id']):raise ValueError('INDEPENDENT_CONTEXT_MISMATCH')
    with account_lock(job['account_fingerprint']):
        skipped=root/'main_preflight_result.json'
        if skipped.exists():
            return json.loads(skipped.read_text(encoding='utf-8'))
        plan=json.loads((root/'plan.v2.json').read_text(encoding='utf-8'))
        result=LocalExecutor(reader,root).recover_readback(plan)
        if result['write_outcome'] == 'NOT_OBSERVED':
            return result
        after = json.loads((root / 'recovery_after.json').read_text(encoding='utf-8'))
        expected_path = root / 'expected_after.json'
        if not expected_path.is_file():
            return result
        expected = json.loads(expected_path.read_text(encoding='utf-8'))
        if result['write_outcome'] == 'DRIFT':
            if not _save_response_recorded(root, expected):
                return result
            backfills = retained_main_sku_backfills(expected, after, plan)
            if not backfills:
                return result
            # The former save is accounted for, while the added SKU image still needs review.
            ledger = ExecutionLedger()
            try:
                if scheduled:
                    ledger.record_scheduled_first_main(job['account_fingerprint'], job['shop_id'], job['pid'], job_id)
                ledger.finish(job['account_fingerprint'], job['shop_id'], job['pid'], job_id, 'PARTIALLY_AUTO_FIXED')
            finally:
                ledger.close()
            manager.finish_automatic(job_id, 'PARTIALLY_AUTO_FIXED')
            result.update(
                job_id=job_id, phase='main_count_preflight', status='REVIEW_REQUIRED',
                write_outcome='MAIN_REMOVAL_MATCHED_SKU_BACKFILL', model_requests=0,
                deferred_items=[dict(target={'sku_row_index': index},
                                     reasons=['LEGACY_PREFLIGHT_SKU_BACKFILL']) for index in backfills],
                deferred_count=len(backfills),
            )
            atomic_json(root / 'preflight_recovery_verification.json', result)
            return result
        if not preflight_readback_matches(expected,after,plan):raise ValueError('MAIN_PREFLIGHT_INDEPENDENT_READBACK_MISMATCH')
        ledger=ExecutionLedger()
        try:
            if scheduled:ledger.record_scheduled_first_main(job['account_fingerprint'],job['shop_id'],job['pid'],job_id)
            ledger.finish(job['account_fingerprint'],job['shop_id'],job['pid'],job_id,'AUTO_VERIFIED')
        finally:ledger.close()
        manager.finish_automatic(job_id,'AUTO_VERIFIED')
        proof=json.loads((root/'main_count_user_rule.json').read_text(encoding='utf-8'))
        result.update(status='AUTO_VERIFIED',job_id=job_id,model_requests=0,main_count_before=proof['before_count'],main_count_after=proof['after_count'],removed_url=proof['removed_url'])
        if 'content' in proof:
            result.update(removed_reference_urls=proof['recipe']['reference_urls'],unread_reference_urls=proof['content']['unread_urls'])
        atomic_json(root/'preflight_recovery_verification.json',result)
        return result

def _title_translation_cleared_on_readback(plan, before, expected, observed):
    from mye_c_automation.product_state import saved_state_matches
    previous_translation = before.get('titleTranslationZh')
    return ('TITLE_REWRITE' in plan.get('automation', {}).get('actions', [])
            and expected.get('titleEn') == plan['desired'].get('titleEn')
            and expected.get('titleEn') != before.get('titleEn')
            and isinstance(previous_translation, str) and bool(previous_translation.strip())
            and expected.get('titleTranslationZh') == previous_translation
            and 'titleTranslationZh' in observed and observed['titleTranslationZh'] is None
            and saved_state_matches(expected, dict(observed, titleTranslationZh=previous_translation), source=before))


def resume_verification(manager,job_id,reader,quality_gate=None,independent_reader_factory=None):
    """Re-read and recheck a saved job. Never upload, save or translate."""
    from mye_c_automation.executor.local import LocalExecutor
    from mye_c_automation.account_coordination import account_lock, account_key
    from mye_c_automation.auto_workflow import verify_content, report
    from mye_c_automation.candidate_quality import CandidateQualityGate
    from mye_c_automation.execution_ledger import ExecutionLedger
    import time,uuid
    started=time.perf_counter()
    root=manager.directory(job_id);job=manager.load(job_id)
    plan=json.loads((root/'plan.v2.json').read_text(encoding='utf-8'))
    if (plan['job_id'],plan['pid'],plan['shop'])!=(job_id,job['pid'],job['shop_id']):raise ValueError('RECOVERY_BINDING_MISMATCH')
    owned=None;account=account_key(reader,manager.root)
    with account_lock(account):
        observed=LocalExecutor(reader,root).recover_readback(plan)
        if observed['write_outcome'] != 'MATCHED':
            if observed['write_outcome'] == 'DRIFT' and (root / 'expected_after.json').is_file():
                def read(name):
                    return json.loads((root / name).read_text(encoding='utf-8'))
                expected = read('expected_after.json')
                if _save_response_recorded(root, expected) and _title_translation_cleared_on_readback(
                        plan, read('audit_product.json'), expected, read('recovery_after.json')):
                    result = dict(observed, status='REVIEW_REQUIRED',
                                  write_outcome='TITLE_REWRITE_MATCHED_TRANSLATION_CLEARED',
                                  recovery_review_items=[dict(target={'field': 'titleTranslationZh'},
                                                              reason_codes=['TITLE_TRANSLATION_CLEARED'])])
                    atomic_json(root / 'recovery_review.json', result)
                    return result
            return observed
        try:
            if quality_gate is None:
                from mye_c_automation.visual_quality import VisualQualityInspector
                owned=VisualQualityInspector(root,job);quality_gate=CandidateQualityGate(owned)
            checked=verify_content(root,plan,reader,quality_gate)
            if independent_reader_factory is not None:
                checked=independent_content_check(root,plan,job,independent_reader_factory())
            compiled=json.loads((root/'compiled_plan.json').read_text(encoding='utf-8'))
            partial=bool(compiled.get('deferred_count')) or compiled.get('whole_product_verified') is False
            status=('PARTIALLY_AUTO_FIXED' if partial else 'AUTO_VERIFIED') if checked['ok'] else 'CONTENT_REVIEW_REQUIRED'
            if checked['ok'] and observed.get('translation_status') == 'TRANSLATION_PENDING':
                status = 'TRANSLATION_PENDING'
            result=dict(observed,status=status,content_validation=checked)
            result.update(run_id=uuid.uuid4().hex,total_elapsed_ms=round((time.perf_counter()-started)*1000,3))
            manager.finish_automatic(job_id,status);report(root,job,status,result,writer=reader,inspector=quality_gate.inspector)
            ledger=ExecutionLedger()
            try:ledger.finish(account,job['shop_id'],job['pid'],job_id,status)
            finally:ledger.close()
            return result
        finally:
            if owned:owned.close()

def run_automatic(manager,job,policy,*,writer=None,auditor=None,judge=None,quality_gate=None,full_audit_reader=None,independent_reader_factory=None,parallel_audit=False,batch_marker=None):
    """Apply authorized plans serially per account, with optional overlapping audits."""
    from mye_c_automation.auto_workflow import prepare, verify_content, report
    from mye_c_automation.batch_scheduler import BatchWriteGate, UNKNOWN_WRITE_CODES
    from mye_c_automation.candidate_quality import CandidateQualityGate
    from mye_c_automation.executor.local import LocalExecutor
    import time,uuid
    started=time.perf_counter();run_id=uuid.uuid4().hex
    policy.authorize(job['pid'],job['shop_id'],[],execution=job['mode']=='auto_apply')
    root=manager.directory(job['job_id'])
    def observed_account(client):
        try:return client.account_fingerprint()
        except ValueError as exc:
            if job['mode']=='audit' and str(exc)=='ACCOUNT_PRINCIPAL_UNVERIFIED':return None
            raise
    def emit(status,result):
        result.update(run_id=run_id,total_elapsed_ms=round((time.perf_counter()-started)*1000,3))
        return report(root,job,status,result,writer=writer,inspector=quality_gate.inspector if quality_gate else None)
    if manager.load(job['job_id'])!=job:raise ValueError('job binding mismatch')
    use_full_audit=job.get('image_workflow')=='v2' or auditor is None or full_audit_reader is not None
    if job.get('image_workflow')=='v2' and auditor is not None and full_audit_reader is None:
        readonly=getattr(writer,'readonly_client',None)
        full_audit_reader=readonly() if callable(readonly) else writer
        if full_audit_reader is None:raise ValueError('V2_EXPLICIT_READER_REQUIRED')
    if auditor is None:
        if writer is None:
            from mye_c_automation.site_client import ReadOnlySiteClient
            config_path=os.environ.get('AE_READONLY_SITE_CFG')
            if not config_path:raise ValueError('EXPLICIT_SITE_CONFIG_REQUIRED')
            writer=ReadOnlySiteClient(json.loads(Path(config_path).read_text(encoding='utf-8-sig')))
        readonly=getattr(writer,'readonly_client',None)
        if not callable(readonly):raise ValueError('EXPLICIT_READONLY_CLIENT_REQUIRED')
        audit_reader=readonly()
        full_audit_reader=audit_reader
        from mye_c_automation.audit_one import audit
        if job.get('image_workflow')=='v2':
            from mye_c_automation.full_product_audit import download_only as audit
        def auditor(pid,shop,output_dir):
            before=observed_account(audit_reader)
            if before!=observed_account(writer):raise ValueError('ACCOUNT_MISMATCH')
            result=audit(pid,shop,output_dir=output_dir,site=audit_reader)
            if observed_account(audit_reader)!=before:raise ValueError('ACCOUNT_CONTEXT_CHANGED')
            atomic_json(Path(output_dir)/'audit_account.json',{'account_fingerprint':before,'status':'VERIFIED' if before else 'UNVERIFIED'})
            return result
    previous=json.loads((root/'state.json').read_text(encoding='utf-8'))['state']
    completed={'CLEAN','DEFERRED','PREWRITE_FAILED','BLOCKED_FATAL','AUTO_VERIFIED','PARTIALLY_AUTO_FIXED','TRANSLATION_PENDING','CONTENT_REVIEW_REQUIRED'}
    if previous in completed:
        result_path=root/'automatic_result.json'
        if not result_path.exists():raise ValueError('AUTOMATIC_RESULT_MISSING')
        return json.loads(result_path.read_text(encoding='utf-8'))
    if previous=='APPLY_UNKNOWN' or (root/'local_execution.json').exists():
        if writer is not None and (root/'local_execution.json').exists():
            plan=json.loads((root/'plan.v2.json').read_text(encoding='utf-8'))
            return LocalExecutor(writer,root).recover_readback(plan)
        return {'status':'APPLY_UNKNOWN','job_id':job['job_id'],'read_only_recovery_required':True,'retry_save_allowed':False}
    owned_inspector=None
    from mye_c_automation.account_coordination import account_lock, account_key
    has_account_probe=callable(getattr(type(writer),'account_fingerprint',None))
    bound_account=observed_account(writer) if has_account_probe else None
    account=bound_account if bound_account else 'readonly-unverified:'+str(getattr(writer,'coordination_key',manager.root)) if has_account_probe else account_key(writer,manager.root)
    ledger=None
    followup_proof=None
    lock_timeout=900 if parallel_audit else 30
    batch = BatchWriteGate(batch_marker)
    with ExitStack() as account_scope:
        account_scope.enter_context(account_lock(account,timeout=lock_timeout))
        try:
            if has_account_probe:
                if observed_account(writer)!=bound_account:raise ValueError('ACCOUNT_CONTEXT_CHANGED')
                if bound_account:job=manager.bind_account(job['job_id'],bound_account)
            if job['mode']=='auto_apply' and independent_reader_factory is not None:
                from mye_c_automation.execution_ledger import ExecutionLedger
                ledger=ExecutionLedger()
                prior=ledger.latest(account,job['shop_id'],job['pid'])
                if prior and prior['state'] in {'RESERVED','APPLY_UNKNOWN','TRANSLATION_PENDING','CONTENT_REVIEW_REQUIRED'}:
                    if prior['job_id']==job['job_id'] or prior['state']!='CONTENT_REVIEW_REQUIRED':
                        status=prior['state'];manager.finish_automatic(job['job_id'],status)
                        if status in UNKNOWN_WRITE_CODES and not batch.blocked():batch.begin()
                        return emit(status,dict(status=status,previous_job_id=prior['job_id'],retry_save_allowed=False,read_only_recovery_required=True))
                    source=Path(prior['directory']) if prior['directory'] else manager.directory(prior['job_id'])
                    if not (source/'job.json').is_file():
                        manager.finish_automatic(job['job_id'],'CONTENT_REVIEW_REQUIRED')
                        return emit('CONTENT_REVIEW_REQUIRED',dict(previous_job_id=prior['job_id'],reason='PREVIOUS_JOB_EVIDENCE_REQUIRED',retry_save_allowed=False))
                    followup_proof=prepare_partial_followup(source,root/'previous-write-verification',independent_reader_factory())
            if parallel_audit:
                # Audit and candidate preparation work on job-local evidence.
                # Reacquire before the live state check and all write operations.
                account_scope.close()
            if use_full_audit:
                from mye_c_automation.full_product_audit import run_full_audit
                # The existing full-audit implementation owns this same Job's
                # machine/semantic stages; no narrower second model queue.
                if not (root/'full_audit_report.json').exists():
                    def full_machine(pid,shop,output_dir,site):
                        if full_audit_reader is not None and auditor is not None:
                            # Explicit injected full-audit fixtures support site=.
                            import inspect
                            if 'site' in inspect.signature(auditor).parameters:
                                return auditor(pid,shop,output_dir=output_dir,site=site)
                        return auditor(pid,shop,output_dir=output_dir)
                    run_full_audit(manager.root,job['pid'],job['shop_id'],full_audit_reader,
                                   manager=manager,job=job,auditor=full_machine,judge=judge)
                audit_report=json.loads((root/'full_audit_report.json').read_bytes())
                if audit_report.get('status')=='DISCOVERY_QUEUED':
                    return audit_report
            else:run(manager,job,auditor=auditor,judge=judge)
            job=manager.load(job['job_id'])
            if quality_gate is None:
                from mye_c_automation.visual_quality import VisualQualityInspector
                owned_inspector=VisualQualityInspector(root,job)
                quality_gate=CandidateQualityGate(owned_inspector)
            phase=time.perf_counter();compiled=prepare(root,job,policy,quality_gate)
            update_metrics(root,'remedy_plan_ms',round((time.perf_counter()-phase)*1000,3))
            status=compiled['status']; result=compiled
            if not compiled['ok'] or compiled['read_only']:
                if compiled['ok'] and compiled['read_only'] and job.get('image_workflow')=='v2':
                    from mye_c_automation.v2_remediation import verify_content as verify_v2
                    plan=json.loads((root/'plan.v2.json').read_text(encoding='utf-8'))
                    atomic_json(root/'expected_after.json',json.loads((root/'audit_product.json').read_text(encoding='utf-8')))
                    checked=verify_v2(root,plan,writer)
                    if independent_reader_factory is not None:
                        checked=independent_content_check(root,plan,job,independent_reader_factory())
                    if not checked['ok']:status='CONTENT_REVIEW_REQUIRED'
                    result.update(site_save_calls=0,upload_calls=0,translate_calls=0,status_calls=0,verification_ok=checked['ok'],content_validation=checked)
                if status=='CLEAN' and job.get('image_workflow')!='v2':
                    from mye_c_automation.audit_coverage import complete_readonly
                    content=complete_readonly(root,job,writer)
                    result.update(site_save_calls=0,upload_calls=0,translate_calls=0,status_calls=0,verification_ok=True,content_validation=content)
                manager.finish_automatic(job['job_id'],status)
                emit(status,result)
                return dict(result,status=status)
            manager.automatic_plan_ready(job['job_id'],compiled)
            if job['mode']=='audit':
                emit(status,result)
                return result
            if writer is None: raise ValueError('EXPLICIT_WRITER_REQUIRED')
            if parallel_audit:
                account_scope.enter_context(account_lock(account,timeout=lock_timeout))
            if batch.blocked():
                manager.finish_automatic(job['job_id'],'PREWRITE_FAILED')
                result=dict(status='BATCH_WRITE_BLOCKED',retry_save_allowed=False)
                emit('BATCH_WRITE_BLOCKED',result)
                return result
            dry=live_dry_run(manager,job['job_id'],writer)
            if job['mode']=='dry_run':
                emit('DRY_RUN_PASSED',dry)
                return dict(dry,status=dry.get('status','DRY_RUN_PASSED'))
            atomic_json(root/'auto_authorization.json',{'policy_sha256':policy.sha256,'plan_sha256':dry['plan_sha256'],'job_id':job['job_id'],'pid':job['pid'],'shop':job['shop_id']})
            plan=json.loads((root/'plan.v2.json').read_text(encoding='utf-8'))
            from mye_c_automation.execution_ledger import ExecutionLedger, operation_digest
            if ledger is None:ledger=ExecutionLedger()
            if followup_proof:
                reservation=ledger.claim_followup(account,job['shop_id'],job['pid'],job['job_id'],plan['precondition']['state_sha256'],operation_digest(plan),proof_path=followup_proof,authorization_id=str(root/'auto_authorization.json'))
            else:reservation=ledger.claim(account,job['shop_id'],job['pid'],job['job_id'],plan['precondition']['state_sha256'],operation_digest(plan))
            atomic_json(root/'execution_reservation.json',reservation)
            if not reservation['ok']:
                status=reservation['status']
                if status in UNKNOWN_WRITE_CODES and not batch.blocked():batch.begin()
                manager.finish_automatic(job['job_id'],status);emit(status,reservation)
                return reservation
            ledger.register_job(job['job_id'],root)
            def before_remote_write():
                if followup_proof:validate_partial_followup(followup_proof)
                batch.begin()
                ledger.begin_side_effect(account,job['shop_id'],job['pid'],job['job_id'])
            phase=time.perf_counter();result=LocalExecutor(writer,root,before_remote_write=before_remote_write).execute_auto(plan,policy)
            update_metrics(root,'apply_ms',round((time.perf_counter()-phase)*1000,3))
            phase=time.perf_counter();checked=verify_content(root,plan,writer,quality_gate or CandidateQualityGate())
            if independent_reader_factory is not None:
                checked=independent_content_check(root,plan,job,independent_reader_factory())
            update_metrics(root,'verify_ms',round((time.perf_counter()-phase)*1000,3))
            status=('PARTIALLY_AUTO_FIXED' if compiled['deferred_count'] else 'AUTO_VERIFIED') if checked['ok'] else 'CONTENT_REVIEW_REQUIRED'
            if checked['ok'] and result.get('translation_status')=='TRANSLATION_PENDING':status='TRANSLATION_PENDING'
            ledger.finish(account,job['shop_id'],job['pid'],job['job_id'],status)
            batch.confirm()
            result.update(status=status,content_validation=checked)
            manager.finish_automatic(job['job_id'],status)
            emit(status,result)
            return result
        except Exception as exc:
            ledger_state=ledger.state(account,job['shop_id'],job['pid'],job['job_id']) if ledger else None
            if ledger_state=='RESERVED':
                ledger.prewrite_failed(account,job['shop_id'],job['pid'],job['job_id'])
                status='PREWRITE_FAILED'
            else:
                journal=json.loads((root/'local_execution.json').read_text(encoding='utf-8')) if (root/'local_execution.json').exists() else {}
                status='APPLY_UNKNOWN' if ledger_state=='APPLY_UNKNOWN' or journal.get('state')=='APPLY_UNKNOWN' else 'PREWRITE_FAILED' if journal.get('state')=='PREWRITE_FAILED' else 'FAILED'
            if status!='FAILED':manager.finish_automatic(job['job_id'],status)
            emit(status,{'ok':False,'error':type(exc).__name__+': '+str(exc)})
            raise
        finally:
            if ledger:ledger.close()
            if owned_inspector: owned_inspector.close()


def independent_content_check(root,plan,job,reader):
    """Fresh-login V2 readback in separate evidence, never rewriting initial audit."""
    import shutil,uuid
    from mye_c_automation.v2_remediation import verify_content
    root=Path(root)
    if reader.account_fingerprint()!=job['account_fingerprint'] or str(reader.current_shop())!=str(job['shop_id']):raise ValueError('INDEPENDENT_CONTEXT_MISMATCH')
    target=root/('independent-verification-'+uuid.uuid4().hex)
    target.mkdir()
    for name in ('audit_product.json','expected_after.json','auto_decisions.json','full_inventory.json','upload_receipts.json','title_generation.json','title_generation.prompt.md'):
        if (root/name).exists():shutil.copy2(root/name,target/name)
    result=verify_content(target,plan,reader)
    atomic_json(root/'independent_verification.json',dict(result,evidence_directory=str(target)))
    return dict(result,evidence_directory=str(target))

def _exclude_generated_cover(expected, observed):
    original = expected['images']
    current = observed['images']
    main = current['main']
    if (not main or main[1:] != original['main'] or main[0] in original['main']
            or main[0] not in current['ai'] or main[0] in original['ai']
            or any(not set(original.get(pool, [])) <= set(current[pool]) for pool in ('ai', 'scene'))):
        return observed
    old_cutouts = expected['mainImageCutouts']
    new_cutouts = observed['mainImageCutouts']
    if (not old_cutouts.items() <= new_cutouts.items()
            or not (new_cutouts.keys() - old_cutouts.keys()) <= set(original['main'])):
        return observed
    return dict(observed, status='EDITING', mainImageCutouts=old_cutouts,
                images=dict(current, main=original['main'], ai=original['ai'], scene=original['scene']))


def _matches_status_readback(expected, observed, reader):
    if expected.get('status') == 'EDITING' and observed.get('status') == 'READY_TO_PUBLISH':
        observed = _exclude_generated_cover(expected, observed)
    if expected == observed:
        return True
    if {k: v for k, v in expected.items() if k != 'descriptionJson'} != {
        k: v for k, v in observed.items() if k != 'descriptionJson'
    }:
        return False
    old_blocks = json.loads(expected['descriptionJson'])
    new_blocks = json.loads(observed['descriptionJson'])
    if not isinstance(old_blocks, list) or not isinstance(new_blocks, list) or len(old_blocks) != len(new_blocks):
        return False
    for old, new in zip(old_blocks, new_blocks):
        if old == new:
            continue
        if not (isinstance(old, dict) and isinstance(new, dict)
                and old.get('shopFooter') is True
                and old.get('generatedBy') == 'INGEST_POST_PROCESS'
                and old.get('generatedRole') == 'SHOP_FOOTER'):
            return False
        old_images, new_images = old.get('images'), new.get('images')
        if not isinstance(old_images, list) or not isinstance(new_images, list) or len(old_images) != len(new_images):
            return False
        for prior, current in zip(old_images, new_images):
            if prior == current:
                continue
            if not isinstance(prior, dict) or not isinstance(current, dict):
                return False
            source, target = prior.get('url'), current.get('url')
            if not isinstance(source, str) or not isinstance(target, str) or source == target:
                return False
            if dict(prior, url=target) != current or reader.fetch_image(source) != reader.fetch_image(target):
                return False
            prior['url'] = target
    return old_blocks == new_blocks


def advance_completed_product(root, job, result, policy, writer_factory, reader_factory, *, lock_timeout=30, batch_marker=None):
    """Advance only the exact independently verified product snapshot."""
    from mye_c_automation.account_coordination import account_lock
    from mye_c_automation.batch_scheduler import BatchWriteGate
    from mye_c_automation.candidate_quality import sha256

    if job['mode'] != 'auto_apply' or result.get('status') not in {'CLEAN', 'AUTO_VERIFIED'}:
        return None
    root = Path(root)

    def read(path):
        return json.loads(path.read_text(encoding='utf-8'))

    deferred = root / 'deferred_items.json'
    verification_path = root / 'independent_verification.json'
    if not deferred.exists() or read(deferred)['items'] or not verification_path.exists():
        return None
    if job.get('watermark_policy') == 'confirmed_styles_v1':
        quality_path = root / 'v2_quality.json'
        reports = read(quality_path).get('watermark_results') if quality_path.exists() else None
        if reports is None or any(row['status'] in {'MATCHED_NOT_REMOVED','PARTIALLY_REMOVED','MATCH_FAILED','OVERLAY_REVIEW_REQUIRED'}
                                  or row.get('overlay_review_reasons') for row in reports.values()):
            return None
    verification = read(verification_path)
    if verification['ok'] is not True:
        return None

    pid, shop, account = job['pid'], job['shop_id'], job['account_fingerprint']
    journal = root / 'product_status_transition.json'
    receipt = dict(status='UNVERIFIED', target_status='EDITING', status_calls=0)
    batch = BatchWriteGate(batch_marker)

    def snapshot(client):
        product = client.product(pid)
        if (client.account_fingerprint() != account or client.current_shop() != shop
                or product.get('id') != pid or any(
                    str(product[key]) != str(shop) for key in ('shopId', 'shop_id', 'shop') if key in product)):
            raise ValueError('STATUS_TRANSITION_CONTEXT_MISMATCH')
        return {key: value for key, value in product.items() if key != 'updatedAt'}

    try:
        evidence = Path(verification['evidence_directory']).resolve() / 'independent_after.json'
        if (not evidence.is_relative_to(root.resolve())
                or sha256(evidence) != verification['independent_snapshot_sha256']):
            raise ValueError('STATUS_TRANSITION_EVIDENCE_MISMATCH')
        before = read(evidence)
        before.pop('updatedAt', None)
        if before['status'] != 'PENDING':
            return None
        expected = dict(before, status='EDITING')
        with account_lock(account, timeout=lock_timeout):
            if batch.blocked():
                return dict(receipt, error='BATCH_WRITE_BLOCKED')
            reader = reader_factory()
            observed = snapshot(reader)
            receipt['observed_status'] = observed['status']
            if journal.exists():
                receipt = read(journal)
            elif observed == before:
                policy.authorize(pid, shop, [])
                writer = writer_factory()
                if snapshot(writer) != before:
                    raise ValueError('STATUS_TRANSITION_STATE_DRIFT')
                receipt.update(status_calls=1, before_status='PENDING')
                atomic_json(journal, receipt)
                batch.begin()
                try:
                    writer.advance_to_image_generation(pid, 'EDITING')
                except Exception as exc:
                    receipt['write_error'] = type(exc).__name__
                reader = reader_factory()
                observed = snapshot(reader)
            verified = observed == expected or (
                receipt['status_calls'] == 1 and _matches_status_readback(expected, observed, reader)
            )
            receipt.update(observed_status=observed['status'], status='VERIFIED' if verified else 'UNVERIFIED')
            if verified or journal.exists():
                atomic_json(journal, receipt)
            if verified:
                batch.confirm()
    except Exception as exc:
        receipt.update(status='UNVERIFIED', error=type(exc).__name__)
    return receipt

def run(manager, job, auditor=None, judge=None, reader=None):
    if job.get('image_workflow')=='v2':
        directory=manager.directory(job['job_id'])
        if (directory/'full_audit_report.json').exists():
            return json.loads((directory/'full_audit_report.json').read_text(encoding='utf-8'))
        if reader is None:
            from mye_c_automation.site_client import ReadOnlySiteClient
            config=os.environ.get('AE_READONLY_SITE_CFG')
            if not config:raise ValueError('V2_EXPLICIT_READER_REQUIRED')
            reader=ReadOnlySiteClient(json.loads(Path(config).read_text(encoding='utf-8-sig')))
        from mye_c_automation.full_product_audit import run_full_audit
        return run_full_audit(manager.root,job['pid'],job['shop_id'],reader,manager=manager,job=job,judge=judge,auditor=auditor)
    if auditor is None:
        from mye_c_automation.audit_one import audit
        auditor = audit
    if manager.load(job['job_id']) != job:
        raise ValueError('job binding mismatch')
    directory = manager.directory(job['job_id'])
    checkpoint = json.loads((directory / 'state.json').read_text(encoding='utf-8'))['state']
    if checkpoint in {'PLAN_READY','VALIDATED','DRY_RUN_PASSED','NEEDS_REVIEW','STRUCTURE_CHECKED','CONTENT_REVIEWED','VERIFIED'}:
        return json.loads((directory / 'review.json').read_text(encoding='utf-8'))
    lock = manager.root / ('pid_' + str(job['pid']) + '.lock')
    with lock.open('x') as handle:
        json.dump({'job_id':job['job_id'], 'pid':os.getpid()}, handle)
        handle.flush()
        os.fsync(handle.fileno())
        try:
            state = json.loads((directory / 'state.json').read_text())['state']
            if state == 'CREATED':
                manager.transition(job['job_id'], 'PREFLIGHT')
                state = 'PREFLIGHT'
            if state == 'PREFLIGHT':
                auditor(job['pid'], job['shop_id'], output_dir=directory)
                manager.transition(job['job_id'], 'AUDITED')
                state = 'AUDITED'
            if state == 'AUDITED':
                manager.transition(job['job_id'], 'AI_PENDING')
            elif state != 'AI_PENDING':
                raise ValueError('unsupported checkpoint')
            product_path = directory / 'audit_product.json'
            if job.get('account_fingerprint'):
                account_path=directory/'audit_account.json'
                if not account_path.exists():raise ValueError('AUDIT_ACCOUNT_UNVERIFIED')
                observed_account=json.loads(account_path.read_text(encoding='utf-8')).get('account_fingerprint')
                if observed_account!=job['account_fingerprint']:raise ValueError('ACCOUNT_MISMATCH')
            if product_path.exists():
                job = manager.bind_input(job['job_id'], json.loads(product_path.read_text(encoding='utf-8')))
            from mye_c_automation.workflow_v2_pipeline import pipeline
            review = pipeline(directory, job, judge=judge)
            atomic_json(directory / 'review.json', review)
            if review.get('plan_validation', {}).get('ok'):
                for target in ('AI_RESOLVED','PLAN_READY'):
                    manager.transition(job['job_id'], target)
            else:
                manager.transition(job['job_id'], 'NEEDS_REVIEW')
        except Exception:
            state = json.loads((directory / 'state.json').read_text(encoding='utf-8'))['state']
            if state not in {'NEEDS_REVIEW', 'FAILED'}:
                manager.transition(job['job_id'], 'FAILED')
            raise
        finally:
            handle.close()
            lock.unlink(missing_ok=True)

def main(argv=None):
    parser = argparse.ArgumentParser()
    from mye_c_automation.paths import initialize_data
    parser.add_argument('--root', type=Path, default=initialize_data()/'jobs')
    sub = parser.add_subparsers(dest='command', required=True)
    full=sub.add_parser('full-audit',help='Read-only semantic audit of every image and SKU reference')
    full.add_argument('--pid',type=int,required=True)
    full.add_argument('--shop',type=int,required=True)
    full.add_argument('--site-config',type=Path,required=True)
    full.add_argument('--model-config',type=Path,required=True)
    full.add_argument('--template-config',type=Path,help='Template configuration for explicit legacy audits')
    full.add_argument('--image-workflow',choices=['v2','legacy'],default='v2')
    full.add_argument('--image-options',type=Path)
    start = sub.add_parser('run')
    selection=start.add_mutually_exclusive_group(required=True)
    selection.add_argument('--pid', type=int)
    selection.add_argument('--batch',help='Comma-separated PID list')
    selection.add_argument('--pending',type=int,help='Read-only selection of pending products')
    start.add_argument('--shop', type=int, required=True)
    start.add_argument('--mode', choices=['read_only','audit','dry_run','apply','auto_apply'], default='audit')
    start.add_argument('--model-budget-config',type=Path,help='Explicit new-Job read-only model budget; disabled by default')
    full.add_argument('--model-budget-config',type=Path)
    start.add_argument('--automation-config',type=Path,default=Path('local/automation.v1.json'))
    start.add_argument('--site-config',type=Path)
    start.add_argument('--template-config',type=Path,help='Explicit template applicability and template paths')
    start.add_argument('--model-config',type=Path,help='Secret-free gateway/model/output profile, frozen into this Job')
    start.add_argument('--image-workflow',choices=['v2','legacy'],default='v2',help='V2 unified vision strategy; legacy only for explicit compatibility')
    start.add_argument('--image-options',type=Path,help='Program rights, mask limit and optional local LaMa model')
    apply_parser=sub.add_parser('apply')
    apply_parser.add_argument('--job',required=True)
    apply_parser.add_argument('--site-config',type=Path,required=True)
    apply_parser.add_argument('--confirmation',type=Path,required=True)
    live_parser=sub.add_parser('live-dry-run')
    live_parser.add_argument('--job',required=True)
    live_parser.add_argument('--site-config',type=Path,required=True)
    recovery_parser=sub.add_parser('recover-readback')
    recovery_parser.add_argument('--job',required=True)
    recovery_parser.add_argument('--site-config',type=Path,required=True)
    verify_parser=sub.add_parser('verify-saved')
    verify_parser.add_argument('--job',required=True)
    verify_parser.add_argument('--site-config',type=Path,required=True)
    retry_parser=sub.add_parser('retry-translation')
    retry_parser.add_argument('--job',required=True)
    retry_parser.add_argument('--site-config',type=Path,required=True)
    retry_parser.add_argument('--automation-config',type=Path,required=True)
    for rollback_command in ('rollback-preview','rollback-apply','rollback-readback'):
        child=sub.add_parser(rollback_command)
        child.add_argument('--job',required=True);child.add_argument('--site-config',type=Path,required=True)
        if rollback_command=='rollback-apply':child.add_argument('--confirmation',type=Path,required=True)
    review_parser=sub.add_parser('review-submit')
    review_parser.add_argument('--job',required=True)
    review_parser.add_argument('--review',type=Path,required=True)
    for name in ['status', 'resume','report']:
        child = sub.add_parser(name)
        child.add_argument('--job', required=True)
    execute = sub.add_parser('executor-request')
    execute.add_argument('--job', required=True)
    execute.add_argument('--address', required=True)
    execute.add_argument('--expected-server-sid', required=True)
    execute.add_argument('--request', required=True, type=Path)
    for child in sub.choices.values():
        child.add_argument('--root',type=Path,default=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.command=='full-audit':
        from mye_c_automation.model_config import load_config
        from mye_c_automation.site_client import ReadOnlySiteClient
        from mye_c_automation.full_product_audit import run_full_audit
        profile=load_config(args.model_config)
        reader=ReadOnlySiteClient(json.loads(args.site_config.read_text(encoding='utf-8-sig')))
        options={'model_budget':json.loads(args.model_budget_config.read_text(encoding='utf-8-sig'))} if args.model_budget_config else {'model_budget':{'mode':'RECORD_ONLY','usage_source':'GATEWAY_REPORTED_UNVERIFIED'}}
        if args.image_workflow=='v2':options.update(image_workflow='v2',image_options=load_image_options(args.image_options) if args.image_options else None)
        else:options['image_workflow']='legacy'
        result=run_full_audit(args.root,args.pid,args.shop,reader,model_config=profile,template_config=args.template_config,**options)
        print(json.dumps({key:result.get(key) for key in ('job_id','audit_complete','audit_status','compliance_status','unresolved_count')},ensure_ascii=False))
        return
    if args.command == 'executor-request':
        from mye_c_automation.executor.ipc import request
        from mye_c_automation.plan_v2 import plan_hash
        manager=JobManager(args.root)
        job=manager.load(args.job); directory=manager.directory(args.job)
        plan=json.loads((directory/'plan.v2.json').read_text(encoding='utf-8'))
        body=json.loads(args.request.read_text(encoding='utf-8-sig'))
        if body.get('plan')!=plan or body.get('dry_run') is not False:
            raise ValueError('request must bind current plan and explicit apply')
        state=json.loads((directory/'state.json').read_text(encoding='utf-8'))['state']
        dry=json.loads((directory/'dry_run.json').read_text(encoding='utf-8'))
        if state!='DRY_RUN_PASSED' or not dry.get('live') or dry.get('plan_sha256')!=plan_hash(plan):
            raise ValueError('live dry run required')
        response=request(args.address,body,expected_server_sid=args.expected_server_sid)
        atomic_json(directory/'executor_response.json',response)
        if not response.get('ok'):
            manager.transition(args.job,'FAILED')
            raise SystemExit(1)
        receipt=dict(response['result'],ok=True)
        record_executor_receipt(manager,args.job,receipt)
        print(json.dumps(receipt))
        return
    manager = JobManager(args.root)
    if args.command in {'rollback-preview','rollback-apply','rollback-readback'}:
        from mye_c_automation.controlled_rollback import prepare_rollback, apply_rollback, rollback_readback
        root=manager.directory(args.job);manager.load(args.job)
        config=json.loads(args.site_config.read_text(encoding='utf-8-sig'))
        if args.command=='rollback-apply':
            from mye_c_automation.site_client import _SiteTransport
            from mye_c_automation.executor.site_write_client import SiteWriteClient
            writer=SiteWriteClient(_SiteTransport(cfg=config,verify_tls=True))
            result=apply_rollback(root,writer,json.loads(args.confirmation.read_text(encoding='utf-8-sig')))
        else:
            from mye_c_automation.site_client import ReadOnlySiteClient
            reader=ReadOnlySiteClient(config)
            result=prepare_rollback(root,reader) if args.command=='rollback-preview' else rollback_readback(root,reader)
        print(json.dumps(result,ensure_ascii=False));return
    if args.command=='verify-saved':
        from mye_c_automation.site_client import ReadOnlySiteClient
        reader=ReadOnlySiteClient(json.loads(args.site_config.read_text(encoding='utf-8-sig')))
        print(json.dumps(resume_verification(manager,args.job,reader),ensure_ascii=False));return
    if args.command=='retry-translation':
        from mye_c_automation.automation_policy import AutomationPolicy
        from mye_c_automation.executor.local import LocalExecutor
        from mye_c_automation.executor.site_write_client import SiteWriteClient
        from mye_c_automation.site_client import _SiteTransport
        policy=AutomationPolicy.load(args.automation_config);job=manager.load(args.job);root=manager.directory(args.job)
        plan=json.loads((root/'plan.v2.json').read_text(encoding='utf-8'))
        if (plan['job_id'],plan['pid'],plan['shop'])!=(job['job_id'],job['pid'],job['shop_id']):raise ValueError('RECOVERY_BINDING_MISMATCH')
        writer=SiteWriteClient(_SiteTransport(cfg=json.loads(args.site_config.read_text(encoding='utf-8-sig')),verify_tls=True))
        result=LocalExecutor(writer,root).retry_translation(plan,policy)
        if result['translation_status'] == 'TRANSLATED':
            try:
                result = {**resume_verification(manager, args.job, writer), **result}
            except Exception as exc:
                result['verification_error'] = type(exc).__name__
        print(json.dumps(result,ensure_ascii=False));return
    if args.command=='recover-readback':
        from mye_c_automation.executor.local import LocalExecutor
        from mye_c_automation.site_client import ReadOnlySiteClient
        job=manager.load(args.job);root=manager.directory(args.job)
        plan=json.loads((root/'plan.v2.json').read_text(encoding='utf-8'))
        if (plan['job_id'],plan['pid'],plan['shop'])!=(job['job_id'],job['pid'],job['shop_id']):raise ValueError('RECOVERY_BINDING_MISMATCH')
        reader=ReadOnlySiteClient(json.loads(args.site_config.read_text(encoding='utf-8-sig')))
        print(json.dumps(LocalExecutor(reader,root).recover_readback(plan),ensure_ascii=False))
        return
    if args.command == 'apply':
        from mye_c_automation.site_client import _SiteTransport
        from mye_c_automation.executor.site_write_client import SiteWriteClient
        confirmation=json.loads(args.confirmation.read_text(encoding='utf-8-sig'))
        writer=SiteWriteClient(_SiteTransport(cfg=json.loads(args.site_config.read_text(encoding='utf-8-sig')),verify_tls=True))
        print(json.dumps(local_apply(manager,args.job,writer,confirmation)))
        return
    if args.command == 'live-dry-run':
        from mye_c_automation.site_client import ReadOnlySiteClient
        reader=ReadOnlySiteClient(json.loads(args.site_config.read_text(encoding='utf-8-sig')))
        print(json.dumps(live_dry_run(manager,args.job,reader)))
        return
    if args.command == 'review-submit':
        from mye_c_automation.manual_review import submit
        print(json.dumps(submit(manager,args.job,json.loads(args.review.read_text(encoding='utf-8-sig')))))
        return
    if args.command == 'run':
        # New V2 apply jobs use the same policy-authorized writer as auto_apply.
        # The standalone apply subcommand still consumes an explicit confirmation.
        if args.image_workflow=='v2' and args.mode=='apply':args.mode='auto_apply'
        model_options={}
        if args.model_config:
            from mye_c_automation.model_config import load_config
            model_options['model_config']=load_config(args.model_config)
        model_options['model_budget']=json.loads(args.model_budget_config.read_text(encoding='utf-8-sig')) if args.model_budget_config else {'mode':'RECORD_ONLY','usage_source':'GATEWAY_REPORTED_UNVERIFIED'}
        limits=dict(LIMITS)
        pids=[args.pid] if args.pid is not None else [int(v.strip()) for v in args.batch.split(',')] if args.batch else []
        if args.pending is not None:
            if args.pending<=0 or args.site_config is None:raise ValueError('positive --pending and --site-config required')
            from mye_c_automation.site_client import ReadOnlySiteClient
            reader=ReadOnlySiteClient(json.loads(args.site_config.read_text(encoding='utf-8-sig')))
            pids=select_pending_products(reader,args.shop,args.pending)
            if not pids:print(json.dumps({'status':'NO_PRODUCTS','read_only':True}));return
        if args.image_workflow=='v2' and args.mode=='read_only':
            from mye_c_automation.site_client import ReadOnlySiteClient
            from mye_c_automation.full_product_audit import run_full_audit
            config_path=args.site_config or os.environ.get('AE_READONLY_SITE_CFG')
            if not config_path:raise ValueError('--site-config required for V2 read_only')
            reader=ReadOnlySiteClient(json.loads(Path(config_path).read_text(encoding='utf-8-sig')))
            options=load_image_options(args.image_options) if args.image_options else None
            for pid in pids:
                job=manager.create(pid,args.shop,limits,'read_only',image_workflow='v2',image_options=options,**model_options)
                result=run_full_audit(args.root,pid,args.shop,reader,manager=manager,job=job)
                print(json.dumps(result,ensure_ascii=False))
            return
        if args.mode in {'audit','dry_run','auto_apply'}:
            from mye_c_automation.automation_policy import AutomationPolicy
            policy_path=args.automation_config
            if args.mode!='auto_apply' and not policy_path.exists():
                policy_path=Path(__file__).parent/'config'/('automation.v2.example.json' if args.image_workflow=='v2' else 'automation.v1.example.json')
            policy=AutomationPolicy.load(policy_path)
            for pid in pids:policy.authorize(pid,args.shop,[],product_count=len(pids),execution=args.mode=='auto_apply')
            limits['ai_requests']=min(limits.get('ai_requests',45),policy.config['max_ai_requests_per_job'])
        if args.mode in {'audit','dry_run','auto_apply'}:
            transport=None;reader=None
            if args.mode in {'audit','dry_run','auto_apply'}:
                config_path=args.site_config
                if config_path is None and args.mode=='audit' and os.environ.get('AE_READONLY_SITE_CFG'):config_path=Path(os.environ['AE_READONLY_SITE_CFG'])
                if config_path is None:raise ValueError('--site-config required for a bound account session')
                config=json.loads(config_path.read_text(encoding='utf-8-sig'))
                if args.mode in {'audit','dry_run'}:
                    from mye_c_automation.site_client import ReadOnlySiteClient
                    reader=ReadOnlySiteClient(config)
                else:
                    from mye_c_automation.site_client import _SiteTransport
                    from mye_c_automation.executor.site_write_client import SiteWriteClient
                    transport=_SiteTransport(cfg=config,verify_tls=True)
            def run_one(pid,shop):
                writer=SiteWriteClient(transport) if transport is not None else reader
                preflight=None
                if args.image_workflow=='v2' and args.mode=='auto_apply' and policy.config.get('trim_seven_main_before_audit') is True:
                    from mye_c_automation.site_client import ReadOnlySiteClient
                    preflight=run_main_count_preflight(manager,pid,shop,policy,writer,lambda:ReadOnlySiteClient(config))
                    if preflight['status']=='REVIEW_REQUIRED':return preflight
                    # Each stage has its own one-save writer and fresh Job.
                    writer=SiteWriteClient(transport)
                image_options=load_image_options(args.image_options) if args.image_options else None
                image_kwargs={'image_workflow':'v2','image_options':image_options} if args.image_workflow=='v2' else {}
                job=manager.create(pid,shop,limits,args.mode,templates_required=args.image_workflow=='legacy',**model_options,**image_kwargs)
                if preflight:
                    atomic_json(manager.directory(job['job_id'])/'process_invocation.json',
                        dict(main_count_preflight=preflight,policy_sha256=policy.sha256,pid=pid,shop=shop))
                if args.template_config:
                    from mye_c_automation.template_applicability import snapshot
                    snapshot(args.template_config,manager.directory(job['job_id']))
                print(job['job_id'],flush=True)
                result=run_automatic(manager,job,policy,writer=writer)
                if preflight:result['main_count_preflight']=preflight
                return result
            if len(pids)>1:
                from mye_c_automation.batch_scheduler import run_batch
                result=run_batch(pids,args.shop,policy,run_one,execution=args.mode=='auto_apply')
                atomic_json(manager.root/'batch_report.json',result)
            else:result=run_one(pids[0],args.shop)
            print(json.dumps(result,ensure_ascii=False))
        else:
            if len(pids)!=1:raise ValueError('batch requires audit/dry_run/auto_apply')
            job=manager.create(pids[0],args.shop,limits,args.mode,templates_required=True,**model_options)
            print(job['job_id'],flush=True);run(manager,job)
    else:
        directory = manager.directory(args.job)
        if args.command=='report':
            print((directory/'report.md').read_text(encoding='utf-8'))
            return
        state = json.loads((directory / 'state.json').read_text(encoding='utf-8'))
        if args.command == 'resume':
            manager.recover(args.job)
            run(manager, manager.load(args.job))
            return
        print(json.dumps(state))






def select_pending_products(reader, shop, count):
    """Select pending IDs using a read bracketed by current-shop checks."""
    if type(count) is not int or count <= 0:
        raise ValueError('positive pending count required')
    if str(reader.current_shop()) != str(shop):
        raise ValueError('SHOP_MISMATCH')
    data = reader.call('/api/admin/products?status=PENDING&size='+str(count)+'&page=1')
    if str(reader.current_shop()) != str(shop):
        raise ValueError('SHOP_MISMATCH')
    rows = data['data']['items']
    if any(row.get('status') != 'PENDING' for row in rows):
        raise ValueError('PENDING_STATUS_MISMATCH')
    return [int(row['id']) for row in rows][:count]


def live_dry_run(manager,job_id,reader):
    """Read current state under an injected read-only client; never mutate shop."""
    import time
    started=time.perf_counter()
    from mye_c_automation.plan_v2 import validate_plan, plan_hash
    from mye_c_automation.product_state import canonical_state_hash
    from mye_c_automation.executor.service import ExecutorService
    job=manager.load(job_id); root=manager.directory(job_id)
    plan=validate_plan(json.loads((root/'plan.v2.json').read_text(encoding='utf-8')))
    if (plan['job_id'],plan['pid'],plan['shop']) != (job_id,job['pid'],job['shop_id']):
        raise ValueError('plan binding mismatch')
    compiled=json.loads((root/'compiled_plan.json').read_text(encoding='utf-8'))
    if compiled.get('plan_sha256')!=plan_hash(plan): raise ValueError('plan hash changed')
    state=json.loads((root/'state.json').read_text(encoding='utf-8'))['state']
    if state not in {'PLAN_READY','VALIDATED'}: raise ValueError('plan not ready')
    ExecutorService(None,None,root).execute(plan,dry_run=True)
    current=reader.product(job['pid'])
    if plan['desired'] or plan['post_actions'] or plan['schema']=='token-opt-plan/v3':
        ExecutorService(None,reader,root)._identity(current,plan)
    if canonical_state_hash(current)!=plan['precondition']['state_sha256']:
        manager.transition(job_id,'STATE_DRIFT'); raise ValueError('STATE_DRIFT')
    from copy import deepcopy
    from mye_c_automation.product_state import diff_state
    from mye_c_automation.final_state import simulate_final_snapshot, pre_apply_validate, upload_placeholders
    uploads=(plan.get('post_actions') or {}).get('uploads',[])
    validation=pre_apply_validate(current,plan)
    # Legacy no-op previews can inspect incomplete snapshots, but never write them.
    if (plan['desired'] or uploads) and not validation['ok']:
        raise ValueError('PRE_APPLY_VALIDATION: '+repr(validation['errors']))
    desired=simulate_final_snapshot(current,plan,upload_placeholders(plan,'UPLOAD_TOKEN:ASSET_'))
    changes=diff_state(current,desired)
    result={'changes':changes,'ok':True,'live':True,'plan_sha256':plan_hash(plan),'site_get_calls':1,'site_save_calls':0,'upload_calls':0}
    if job.get('account_fingerprint'):
        if plan['precondition'].get('account_fingerprint')!=job['account_fingerprint']:raise ValueError('ACCOUNT_BINDING_MISMATCH')
        result['account_fingerprint']=job['account_fingerprint']
    from mye_c_automation.plan_v2 import planned_upload_count
    result.update(planned_upload_count=planned_upload_count(plan),status_calls=0,read_only=True,validation=validation)
    result['elapsed_ms']=round((time.perf_counter()-started)*1000,3)
    atomic_json(root/'dry_run.json',result)
    atomic_json(root/'live_dry_run_report.json',result)
    update_metrics(root,'dry_run_ms',result['elapsed_ms'])
    if state=='PLAN_READY': manager.transition(job_id,'VALIDATED')
    manager.transition(job_id,'DRY_RUN_PASSED')
    return result


def local_apply(manager, job_id, writer, confirmation):
    """Explicit local confirmation follows a fresh read-only comparison."""
    from mye_c_automation.executor.local import LocalExecutor
    from mye_c_automation.plan_v2 import plan_hash
    root=manager.directory(job_id); job=manager.load(job_id)
    plan=json.loads((root/'plan.v2.json').read_text(encoding='utf-8'))
    state=json.loads((root/'state.json').read_text(encoding='utf-8'))['state']
    dry=json.loads((root/'dry_run.json').read_text(encoding='utf-8'))
    if state != 'DRY_RUN_PASSED' or not dry.get('live') or dry.get('plan_sha256')!=plan_hash(plan):
        raise ValueError('live dry run required')
    if (plan['job_id'],plan['pid'],plan['shop'])!=(job_id,job['pid'],job['shop_id']):
        raise ValueError('plan binding mismatch')
    if job.get('image_workflow')=='v2':
        expected=dict(confirmed=True,job_id=job_id,pid=job['pid'],shop=job['shop_id'],plan_sha256=plan_hash(plan))
        if confirmation!=expected:raise ValueError('explicit confirmation required')
        from mye_c_automation.automation_policy import AutomationPolicy
        from mye_c_automation.v2_remediation import verify_content
        from mye_c_automation.auto_workflow import report
        policy=AutomationPolicy(json.loads((root/'automation_policy_summary.json').read_text(encoding='utf-8'))['config'])
        if policy.sha256!=plan['automation']['policy_sha256']:raise ValueError('AUTOMATION_POLICY_CHANGED_OR_MISSING')
        try:
            receipt=LocalExecutor(writer,root).execute_auto(plan,policy)
            checked=verify_content(root,plan,writer)
            compiled=json.loads((root/'compiled_plan.json').read_text(encoding='utf-8'))
            status=('PARTIALLY_AUTO_FIXED' if compiled.get('deferred_count') else 'AUTO_VERIFIED') if checked['ok'] else 'CONTENT_REVIEW_REQUIRED'
            receipt.update(status=status,content_validation=checked,content_review_status='CONTENT_REVIEWED' if checked['ok'] else 'NOT_VERIFIED')
            manager.finish_automatic(job_id,status)
            atomic_json(root/'executor_receipt.json',receipt)
            report(root,job,status,receipt,writer=writer)
            return receipt
        except Exception as exc:
            journal=json.loads((root/'local_execution.json').read_text(encoding='utf-8')) if (root/'local_execution.json').exists() else {}
            status='APPLY_UNKNOWN' if journal.get('state')=='APPLY_UNKNOWN' else 'PREWRITE_FAILED'
            manager.finish_automatic(job_id,status);report(root,job,status,dict(ok=False,error_type=type(exc).__name__),writer=writer)
            raise
    receipt=LocalExecutor(writer,root).execute(plan,confirmation,dry_run=False)
    receipt=dict(receipt,job_id=job_id,plan_sha256=plan_hash(plan),ok=True)
    atomic_json(root/'apply_receipt.json',receipt)
    return record_executor_receipt(manager,job_id,receipt)


def record_executor_receipt(manager,job_id,receipt):
    """Called only with an identity-verified IPC response, never a user JSON file."""
    from mye_c_automation.plan_v2 import plan_hash
    job=manager.load(job_id); root=manager.directory(job_id)
    plan=json.loads((root/'plan.v2.json').read_text(encoding='utf-8'))
    if receipt.get('plan_sha256')!=plan_hash(plan) or receipt.get('job_id')!=job_id:
        raise ValueError('receipt binding mismatch')
    if receipt.get('dry_run') is not False or not receipt.get('ok') or receipt.get('verification_ok') is not True:
        raise ValueError('execution not verified')
    state=json.loads((root/'state.json').read_text(encoding='utf-8'))['state']
    if state!='DRY_RUN_PASSED': raise ValueError('live dry run required')
    dry=json.loads((root/'dry_run.json').read_text(encoding='utf-8'))
    if not dry.get('live') or dry.get('plan_sha256')!=plan_hash(plan): raise ValueError('stale dry run')
    atomic_json(root/'executor_receipt.json',receipt)
    update_metrics(root,'apply_ms',receipt.get('elapsed_ms'),receipt)
    for target in ('APPLY_AUTHORIZED','APPLIED','APPLY_MATCHED','STRUCTURE_CHECKED'): manager.transition(job_id,target)
    if receipt.get('content_review_status')=='CONTENT_REVIEWED':
        for target in ('CONTENT_REVIEWED','VERIFIED'): manager.transition(job_id,target)
    from mye_c_automation.render_token_report import render
    (root/'report.md').write_text(render(root,job['pid']),encoding='utf-8')
    return receipt

def update_metrics(root,timing_key,value,receipt=None):
    path=root/'run_metrics.json'
    metrics=json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    metrics.setdefault('timing',{})[timing_key]=value
    if receipt:
        metrics.setdefault('executor',{}).update({key:receipt.get(key) for key in ('site_save_calls','upload_calls','verification_ok')})
    atomic_json(path,metrics)

if __name__ == '__main__':
    main()
