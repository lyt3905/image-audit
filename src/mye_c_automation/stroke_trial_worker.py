"""Execute a normal v2 audit against an in-memory product copy in a private worker."""
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import traceback

from PIL import Image

from .account_coordination import account_lock
from .ai_judge.client import JudgeClient
from .automation_policy import AutomationPolicy
from .budget_manager import BudgetManager
from .candidate_quality import CandidateQualityGate
from .configuration import load_image_options
from .fake import FakeWriter
from .full_product_audit import download_only
from .global_styles import digest, read, revision
from .job_manager import JobManager, atomic_json
from .manual_strokes import active_row
from .model_config import load_config
from .one_command import _runtime_environment
from .paths import config_root
from .resources import resource_path
from .stroke_trials import read_run, run_dir
from .visual_quality import VisualQualityInspector
from .workflow_runner import run_automatic


def save_picture(data, path):
    with Image.open(BytesIO(data)) as image:
        tmp = path.with_suffix('.tmp')
        image.convert('RGBA').save(tmp,format='PNG')
        tmp.replace(path)


def score(directory, case, row, verification, output_digest):
    sha = case['sha']
    entry = read(directory/'watermark_preflight.json',{}).get('items',{}).get(sha,{})
    targets = set()
    boxes = []
    for hit in entry.get('approved_matches',[]):
        ref = hit.get('reference') or {}
        if (hit.get('style') == row['style'] and ref.get('source') == row['source']
                and ref.get('bbox') == row['bbox'] and ref.get('manual_strokes') == row['manual_strokes']):
            targets.add('LIBRARY_'+hit['sample_id'])
            boxes.append(hit['bbox'])
    quality = read(directory/'v2_quality.json',{})
    wm = quality.get('watermark_results',{}).get(sha,{})
    receipt = next((q['repair'] for q in quality.get('items',[]) if q.get('ok') and q.get('source_sha256') == sha
                    and q.get('candidate_sha256') == wm.get('candidate_sha256') and q.get('repair')), {})
    records = receipt.get('positions',[])
    if not records:
        records = [p for file in directory.rglob('global-styles/positions.json') for p in read(file,[])]
    blind = {p['id'] for p in records if p['id'] in targets and p.get('ok')
             and (p.get('final_read') or {}).get('status') == 'UNREADABLE'}
    from .global_styles import publication_results
    verified = (publication_results({sha:wm},verification).get(sha) == 'CANDIDATE_VERIFIED'
                and output_digest == wm.get('candidate_sha256') and output_digest != sha)
    removed = {p['id'] for p in wm.get('positions',[]) if p['status'] == 'REMOVED' and p['id'] in blind} if verified else set()
    if removed:
        outcome = '已回读确认去除' if removed == targets else '部分位置已回读确认去除'
    elif blind:
        outcome = '局部盲读通过，最终去除未获回读确认'
    elif targets:
        outcome = '已匹配，去除未通过验证'
    elif 'approved_matches' in entry:
        outcome = '未命中本次标注'
    else:
        outcome = '审核未得出匹配结果'
    return dict(hits=len(targets),blind=len(blind),removed=len(removed),outcome=outcome,boxes=boxes,
                reason=wm.get('reason') or entry.get('reason'),output_sha256=output_digest)


def run_case(folder, case, index, row, model, options, manager):
    pid = case['pid']
    source = folder/case['sha']
    if digest(source) != case['sha']:
        raise ValueError('留出原图已变更')
    data = source.read_bytes()
    save_picture(data,folder/f'{index}-before.png')
    # FakeWriter exposes shop 7 and never connects to a management system.
    url = f'https://trial.invalid/{pid}'
    assets = {url:data}
    product = dict(id=pid,shopId=7,status='READY_TO_PUBLISH',title=f'Product {pid}',sourceShopName=case['source_store'],
                   images=dict(main=[url],detail=[url],sku=[]),skus=[],descriptionJson='[]')
    counters = dict(saves=0,uploads=0,independent_reads=0,independent_readbacks=0)
    writer = FakeWriter(product,assets,counters)
    defaults = read(resource_path('config/automation.v2.example.json'),{})
    allow = dict.fromkeys(defaults['allow_actions'],False)
    allow['REMOVE_TEXT'] = True
    policy = AutomationPolicy(dict(defaults,enabled=True,pid_allowlist=[pid],max_products_per_run=1,allow_actions=allow))
    job = manager.create(pid,7,dict(ai_requests=40,full_resolution_images=40,total_tokens=500000),
                         mode='auto_apply',image_workflow='v2',image_options=options,model_config=model,
                         model_budget=dict(mode='RECORD_ONLY',usage_source='GATEWAY_REPORTED_UNVERIFIED'))
    directory = manager.directory(job['job_id'])
    budget = BudgetManager(job['budget'],directory/'budget.sqlite')
    try:
        judge = JudgeClient(budget,folder/'model-cache',config=model,continue_model_errors=True)
        inspector = VisualQualityInspector(directory,job,judge=judge)
        def auditor(pid,shop,output_dir,site):
            return download_only(pid,shop,output_dir=output_dir,site=site,
                                 downloader=lambda url,path: Path(path).write_bytes(assets[url]))
        result = run_automatic(manager,job,policy,writer=writer,judge=judge,auditor=auditor,
                    full_audit_reader=writer.readonly_client(),independent_reader_factory=writer.readonly_client,
                    quality_gate=CandidateQualityGate(inspector),parallel_audit=True)
        reader = writer.readonly_client()
        final_image = reader.fetch_image(reader.product(pid)['images']['main'][0])
        save_picture(final_image,folder/f'{index}-after.png')
        receipt = score(directory,case,row,result.get('content_validation') or {},sha256(final_image).hexdigest())
        initial = read(directory/'full_ai_judgements.json',{}).get(case['sha'],{})
        transport_failed = any(event.get('status') == 'ERROR' for event in judge.metrics['calls'])
        retryable = not receipt['removed'] and (bool(initial.get('error')) or transport_failed)
        return dict(receipt,job_id=job['job_id'],workflow=result.get('status'),requests=judge.metrics['requests'],
                    cached=judge.metrics['cache_hits'],retryable=retryable,usage=budget.model_snapshot(),model=model['models'])
    finally:
        budget.close()


def work(root,run):
    folder = run_dir(root,run)
    try:
        with account_lock(run,directory=folder/'.locks',timeout=0):
            run_locked(root,run,folder)
    except TimeoutError:
        return


def run_locked(root,run,folder):
    report = read_run(root,run)
    if report['status'] == '已完成':
        return
    report.update(status='运行中')
    report.pop('error',None)
    atomic_json(folder/'result.json',report)
    try:
        cfg = config_root()
        os.environ['MYEC_WATERMARK_LIBRARY'] = str(folder/'library')
        row = active_row(folder/'library',report['key'])
        if revision([row]) != report['version']:
            raise ValueError('标注快照已变更')
        with _runtime_environment(cfg,folder/'work'):
            model = load_config(cfg/'model.local.json')
            options = load_image_options(cfg/'image-options.local.json')
            manager = JobManager(folder/'work'/'jobs')
            for i,case in enumerate(report['cases']):
                if 'result' in case and not case['result'].get('retryable'):
                    continue
                case.pop('result',None)
                case.pop('error',None)
                try:
                    case['result'] = run_case(folder,case,i,row,model,options,manager)
                except Exception as exc:
                    case['error'] = f'{type(exc).__name__}: {exc}'
                    traceback.print_exc()
                atomic_json(folder/'result.json',report)
        complete = all('result' in c and not c['result'].get('retryable') for c in report['cases'])
        report['status'] = '已完成' if complete else '运行出错，可重试'
    except Exception as exc:
        report.update(status='运行出错，可重试',error=f'{type(exc).__name__}: {exc}')
        traceback.print_exc()
    atomic_json(folder/'result.json',report)
    from .stroke_trials import export_report
    export_report(root,run)
