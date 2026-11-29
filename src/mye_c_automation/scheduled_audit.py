"""Discover and process newly pending products for one authorized account/shop."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from uuid import uuid4

from mye_c_automation.account_coordination import account_lock
from mye_c_automation.automation_policy import AutomationPolicy
from mye_c_automation.batch_scheduler import (
    BATCH_STOP_CODES, GLOBAL_STOP_CODES, ITEM_SKIP_CODES, UNKNOWN_WRITE_CODES,
    classify_batch_exception, outcome_codes,
)
from mye_c_automation.job_manager import atomic_json
from mye_c_automation.one_command import _load, _reader, process_product
from mye_c_automation.paths import config_root, initialize_data


BEIJING = timezone(timedelta(hours=8))
READBACK_REQUIRED = {'APPLY_UNKNOWN', 'CONTENT_REVIEW_REQUIRED', 'STATUS_TRANSITION_UNVERIFIED'}
REVIEW_STATUSES = {
    'DEFERRED': '待复核',
    'PARTIALLY_AUTO_FIXED': '部分整改已保存，待复核',
    'REVIEW_REQUIRED': '待复核',
    'CONTENT_REVIEW_REQUIRED': '写回内容待核验',
}
REVIEW_REASONS = {
    'TITLE_TRANSLATION_CLEARED': '新英文标题已保存，站点清空了原中文翻译',
    'LEGACY_PREFLIGHT_SKU_BACKFILL': '\u65e7\u9996\u56fe\u9884\u5904\u7406\u5199\u5165\u5df2\u6838\u5bf9\uff0c\u8865\u6302\u7684 SKU \u56fe\u7247\u9700\u590d\u6838',
    'SKU_IMAGE_POOL_EMPTY': '商品级 SKU 图片列表为空',
    'SKU_REFERENCE_MISSING': 'SKU 规格未挂图片',
    'SKU_IMAGE_PACKAGING_MISMATCH': 'SKU 图片与包装规格不符',
    'EXISTING_IMAGE_STRUCTURE_REQUIRES_REVIEW': '图片结构需复核',
    'SOURCE_UNAVAILABLE': '原图无法读取',
    'VISION_UNRESOLVED': '图片审核结果需人工确认',
}


def review_label(entry):
    return REVIEW_STATUSES.get(entry.get('technical_status')) or REVIEW_STATUSES.get(entry.get('status'))


def inside_window(now):
    local = now.astimezone(BEIJING)
    return (9, 30) <= (local.hour, local.minute) <= (21, 0)


def pending_product_ids(reader, shop, *, page_size=50):
    if reader.current_shop() != shop:
        raise ValueError('SHOP_MISMATCH')
    seen = set()
    total = None
    page = 1
    while total is None or len(seen) < total:
        data = reader.call(f'/api/admin/products?status=PENDING&size={page_size}&page={page}')['data']
        if total is None:
            total = data['total']
        rows = data['items']
        if (type(total) is not int or total < 0 or data['total'] != total
                or data['page'] != page or data['size'] != page_size
                or len(rows) != min(page_size, total - len(seen))):
            raise ValueError('PENDING_LIST_DRIFT')
        for row in rows:
            pid = row['id']
            if type(pid) is not int or pid <= 0 or pid in seen or row['status'] != 'PENDING':
                raise ValueError('PENDING_LIST_DRIFT')
            seen.add(pid)
        page += 1
    if reader.current_shop() != shop:
        raise ValueError('SHOP_MISMATCH')
    return sorted(seen)


def process_scheduled_item(path, state, pid, resume, run_product, on_result=None):
    """Persist the original Job before writes and keep the outcome in the same ledger."""
    key = str(pid)
    products = state['products']
    started_job = resume

    def created(job):
        nonlocal started_job
        started_job = job
        products[key] = dict(status='STARTED', job_id=job, resume=True)
        atomic_json(path, state)

    try:
        result = run_product(pid, resume, created)
    except Exception as exc:
        result = classify_batch_exception(exc, fallback='APPLY_UNKNOWN' if started_job else 'ERROR')
    statuses = outcome_codes(result)
    job = products.get(key, {}).get('job_id')
    if job:
        result.setdefault('job_id', job)
    if not statuses & GLOBAL_STOP_CODES:
        products[key] = dict(status=result['status'], technical_status=result.get('technical_status'), job_id=job,
                             resume=bool(job and statuses & (READBACK_REQUIRED | {'ERROR', 'TRANSLATION_PENDING'})),
                             retry_before_job=not job and 'ERROR' in statuses)
    if result.get('formal_processing'):
        products[key]['formal_processing']=result['formal_processing']
    item = dict(pid=pid, recovery=bool(resume), **{k: v for k, v in result.items() if k != 'pid'})
    if on_result is not None:
        on_result(item, products.get(key, {}))
    atomic_json(path, state)
    return item


def sync_formal_results(path, state):
    changed=False
    for pid, product in state['products'].items():
        ticket=product.get('formal_processing')
        if not ticket or product.get('status')!='FINAL_REVIEW_QUEUED':
            continue
        receipt=_load(Path(ticket['result']))
        result=receipt.get('formal_result')
        if not result:
            continue
        if (ticket['parent_job_id']!=receipt['parent_job_id']
                or str(result.get('pid',pid))!=pid or result.get('shop',state['shop'])!=state['shop']):
            raise ValueError('FORMAL_SCOPE_MISMATCH')
        child=result.get('job_id') or receipt.get('child')
        product.update(status=result['status'], technical_status=result.get('technical_status'),
                       job_id=child or product['job_id'],
                       resume=bool(child and outcome_codes(result) & (READBACK_REQUIRED | {'TRANSLATION_PENDING'})))
        changed=True
    if changed:
        atomic_json(path,state)


def scheduled_item_runner(config, directory, root, shop, account, policy):
    def run_product(pid, resume, created, *, watermark_sources=None):
        policy.verify_current()
        return process_product(f"{config['base'].rstrip('/')}/products/{pid}", config_dir=directory,
                               data_dir=root, shop=shop, resume=resume, expected_policy_sha256=policy.sha256,
                               scheduled_account=account, on_job_created=created, watermark_sources=watermark_sources)
    return run_product


def poll(path, reader, shop, run_product, *, limit, allowlist=(), baseline_only=False, product_ids=(), approval_versions=None, skip_rechecked=()):
    account = reader.account_fingerprint()
    allowed = set(allowlist)
    requested = set(product_ids)
    if len(requested) != len(product_ids) or len(requested) > limit or any(pid <= 0 for pid in requested):
        raise ValueError('INVALID_SCHEDULED_PRODUCT_SELECTION')
    if allowed and requested - allowed:
        raise ValueError('PID_NOT_AUTHORIZED')

    def scan():
        ids = pending_product_ids(reader, shop)
        if reader.account_fingerprint() != account:
            raise ValueError('SCHEDULE_ACCOUNT_CHANGED')
        return [pid for pid in ids if not allowed or pid in allowed]

    if approval_versions is not None and not path.exists():
        # A standalone auto-apply job can predate the scheduled baseline.
        path = path.with_name('watermark-immediate-audit.json')
        if not path.exists():
            atomic_json(path,dict(account=account,shop=shop,products={}))
    if not path.exists():
        if requested:
            raise ValueError('SCHEDULE_BASELINE_REQUIRED')
        ids = scan()
        atomic_json(path, dict(account=account, shop=shop, products={str(pid): {'status': 'BASELINE'} for pid in ids}))
        return dict(status='BASELINE_CREATED', shop=shop, baseline_count=len(ids), items=[])

    state = _load(path)
    if (state['account'], state['shop']) != (account, shop):
        raise ValueError('SCHEDULE_BASELINE_CONTEXT_MISMATCH')
    if reader.current_shop() != shop:
        raise ValueError('SHOP_MISMATCH')
    sync_formal_results(path,state)
    products = state['products']
    browser_reserved = set(state.get('browser_batch', {}).get('items', []))
    browser_unknown = any(outcome_codes(row) & UNKNOWN_WRITE_CODES
                          for row in state.get('browser_batch', {}).get('results', {}).values())
    if browser_unknown and not baseline_only:
        return dict(status='RECOVERY_REQUIRED', shop=shop, halted=True, skipped_ids=[], items=[])
    if requested & browser_reserved:
        raise ValueError('PRODUCT_RESERVED_BY_BROWSER_AUDIT')

    def sync_review_membership(ids):
        pending = set(ids)
        changed = False
        for key, row in products.items():
            pid = int(key)
            if review_label(row) and (not allowed or pid in allowed):
                left_pending = pid not in pending
                if bool(row.get('left_pending')) != left_pending:
                    row['left_pending'] = left_pending
                    changed = True
        if changed:
            atomic_json(path, state)

    if baseline_only:
        ids = scan()
        sync_review_membership(ids)
        return dict(status='BASELINE_EXISTS', shop=shop, pending_count=len(ids), items=[])
    recovery = sorted(int(pid) for pid, row in products.items()
                      if row.get('resume') and int(pid) not in browser_reserved
                      and (not allowed or int(pid) in allowed)
                      and (not requested or int(pid) in requested))
    items = []
    halted = False
    skipped = []
    recovery_skips=[]

    def handle(pid, resume, sources=None):
        runner = run_product
        if sources is not None:
            from functools import partial
            runner = partial(run_product, watermark_sources=sources)
        result = process_scheduled_item(path, state, pid, resume, runner)
        items.append(result)
        codes = outcome_codes(result)
        if codes & ITEM_SKIP_CODES and not codes & BATCH_STOP_CODES:
            skipped.append(pid)
            if 'DISCOVERY_QUEUED' not in codes:
                recovery_skips.append(pid)
        return codes

    if approval_versions is not None:
        if recovery:
            return dict(status='RECOVERY_REQUIRED',shop=shop,halted=True,items=[])
        from .watermark_rechecks import ready
        eligible = [pid for pid in scan() if pid not in browser_reserved and pid not in skip_rechecked]
        by_version={}
        multi=len(approval_versions)>1
        rechecks = ready(path.parent.parent,account,shop,products,eligible,limit,approval_versions=approval_versions,
                         **(dict(version_sources=by_version) if multi else {}))
        if not multi and approval_versions:
            by_version[approval_versions[0]]={str(pid):sources for pid,sources in rechecks.items()}
        for pid,sources in rechecks.items():
            if handle(pid,None,sources) & BATCH_STOP_CODES:
                halted = True
                break
        return dict(status='RECOVERY_REQUIRED' if halted or recovery_skips else 'OK',shop=shop,items=items,
                    trigger='watermark_approval',approval_sources=by_version,watermark_rechecks={str(i['pid']):rechecks[i['pid']] for i in items})

    # Start new work only after interrupted writes have a known outcome.
    for pid in recovery:
        if handle(pid, products[str(pid)]['job_id']) & BATCH_STOP_CODES:
            return dict(status='RECOVERY_REQUIRED', shop=shop, halted=True, skipped_ids=skipped, items=items)
    try:
        ids = scan()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return dict(status='ERROR', shop=shop, reason='PENDING_SCAN_FAILED', error=type(exc).__name__, items=items)
    new = [pid for pid in ids if pid not in browser_reserved and str(pid) not in products]
    retry = [pid for pid in ids if pid not in browser_reserved and products.get(str(pid), {}).get('retry_before_job')]
    rechecks = {}
    if requested:
        pending = set(ids)
        queue = [pid for pid in product_ids if pid in pending and pid not in recovery]
    else:
        from .watermark_rechecks import ready
        eligible = [pid for pid in ids if pid not in browser_reserved and pid not in recovery
                    and not products.get(str(pid),{}).get('resume')]
        rechecks = ready(path.parent.parent,account,shop,products,eligible,limit)
        queue = list(dict.fromkeys([*rechecks, *new, *retry]))[:limit]
    for pid in queue:
        if handle(pid, None, rechecks.get(pid)) & BATCH_STOP_CODES:
            halted = True
            break
    sync_review_membership(ids)
    unresolved = any(row.get('resume') and int(pid) not in browser_reserved
                     and (not requested or int(pid) in requested) for pid, row in products.items())
    result = dict(status='RECOVERY_REQUIRED' if halted or unresolved or recovery_skips else 'OK',
                  shop=shop, pending_count=len(ids), new_count=len(new), items=items,
                  halted=halted, skipped_ids=skipped)
    if rechecks:
        result['watermark_rechecks'] = {str(pid):rechecks[pid] for pid in rechecks if any(i['pid']==pid for i in items)}
    if browser_reserved:
        result['browser_reserved_count'] = len(browser_reserved)
    if requested:
        result.update(requested_product_ids=list(product_ids), not_pending_ids=sorted(requested-pending-set(recovery)))
    return result


def write_review_report(root, ledger_path, updated_at):
    from mye_c_automation.review_gallery import render_gallery
    from mye_c_automation.watermark_library import library_root

    state = _load(ledger_path) if ledger_path.is_file() else {'products': {}}
    entries = []
    gallery_entries = []
    for pid, entry in sorted(state['products'].items(), key=lambda item: int(item[0])):
        status = review_label(entry)
        if not status or entry.get('left_pending'):
            continue
        reasons = []
        report_link = ''
        directory = None
        job = entry.get('job_id')
        if isinstance(job, str) and re.fullmatch(r'JOB_[0-9a-f]{32}', job):
            directory = root / 'jobs' / job
            try:
                summary = _load(directory / 'process_result.json')
                if (summary.get('pid'), summary.get('shop')) == (int(pid), state['shop']):
                    codes = dict.fromkeys(code for item in summary.get('deferred_items', [])
                                          for code in item.get('reasons') or [])
                    if ('SKU_IMAGE_POOL_EMPTY' in codes and summary.get('independent_verification', {}).get('ok') is True
                            and entry.get('technical_status') in {None, 'DEFERRED', 'PARTIALLY_AUTO_FIXED'}
                            and entry.get('status') in {'DEFERRED', 'PARTIALLY_AUTO_FIXED'}):
                        codes.pop('SKU_IMAGE_POOL_EMPTY')
                        if not codes:
                            continue
                    reasons = [REVIEW_REASONS.get(code, code) for code in codes]
                    if codes.keys() & {'SKU_IMAGE_POOL_EMPTY', 'EXISTING_IMAGE_STRUCTURE_REQUIRES_REVIEW'}:
                        snapshot = _load(directory / 'audit_product.json')
                        images = snapshot.get('images') or {}
                        if 'SKU_IMAGE_POOL_EMPTY' in codes:
                            skus = snapshot.get('skus') or []
                            references = sum(bool(sku.get('skuImageUrl') or sku.get('imageUrl') or sku.get('image'))
                                             for sku in skus)
                            if skus:
                                reasons.append(f'{references}/{len(skus)} 个 SKU 规格有图片引用')
                        if 'EXISTING_IMAGE_STRUCTURE_REQUIRES_REVIEW' in codes:
                            if images.get('detail') == []:
                                reasons.append('缺少详情图')
            except ValueError:
                pass
            if (directory / 'report.md').is_file():
                report_link = f'。 [审核报告](../jobs/{job}/report.md)'
        reason_text = '、'.join(reasons) if reasons else '请查看审核报告或对应的运行日志'
        entries.append(f'- **商品 {pid}** · {status} · {reason_text}{report_link}')
        gallery_entries.append((pid, status, reason_text, directory))

    path = root / 'reports' / 'scheduled-review.md'
    gallery = path.with_suffix('.html')
    timestamp = updated_at.astimezone(BEIJING).strftime('%Y-%m-%d %H:%M:%S')
    from .watermark_review_queue import review_entry
    watermark_table,_=review_entry(library_root())
    watermark_link=watermark_table.as_uri() if watermark_table.is_file() else None
    lines = ['# 定时图片审核待复核清单', '',
             f'更新时间 {timestamp}（北京时间）', '',
             '[查看图片和 DeepSeek 审核意见](scheduled-review.html)', '',
             *([f'[打开水印审核工作台]({watermark_link})',''] if watermark_link else []),
             f'店铺 {state.get("shop", "未登记")} · 共 {len(entries)} 件', '',
             *(entries or ['暂无待复核商品。']), '']
    for output, content in ((gallery, render_gallery(gallery_entries, timestamp,watermark_review=watermark_link)),
                            (path, '\n'.join(lines))):
        temp = output.with_name(f'{output.name}.{uuid4().hex}.tmp')
        temp.write_text(content, encoding='utf-8')
        temp.replace(output)
    result=dict(review_report=str(path), review_gallery=str(gallery), review_count=len(entries))
    if watermark_link:
        result['watermark_review_table']=str(watermark_table)
    return result


def run_scheduled_audit(*, config_dir=None, data_dir=None, baseline_only=False, run_now=False,
                        product_ids=(), review_report_only=False, approval_versions=None, skip_rechecked=()):
    if product_ids and not run_now:
        raise ValueError('PRODUCT_SELECTION_REQUIRES_RUN_NOW')
    started = datetime.now(timezone.utc)
    if not (baseline_only or run_now or review_report_only or inside_window(started)):
        return dict(status='OUTSIDE_WINDOW')
    root = initialize_data(data_dir)
    ledger_path = root / 'ledger' / 'scheduled-image-audit.json'
    with ExitStack() as scope:
        try:
            scope.enter_context(account_lock('scheduled-image-audit', directory=root / 'ledger', timeout=0))
        except TimeoutError:
            return dict(status='ALREADY_RUNNING')
        if review_report_only:
            return dict(status='REVIEW_REPORT_UPDATED', **write_review_report(root, ledger_path, started))
        directory = config_root(config_dir)
        config = _load(directory / 'site.local.json')
        policy = AutomationPolicy.load(directory / 'automation.local.json')
        if not policy.config['enabled']:
            raise ValueError('AUTO_APPLY_DISABLED')
        try:
            reader = _reader(config)
            shop = reader.current_shop()
            if type(shop) is not int or shop not in policy.config['shop_allowlist']:
                raise ValueError('SHOP_NOT_AUTHORIZED')
            account = reader.account_fingerprint()
            run_product = scheduled_item_runner(config, directory, root, shop, account, policy)

            result = poll(ledger_path, reader, shop, run_product,
                          limit=policy.config['max_products_per_run'], allowlist=policy.config['pid_allowlist'],
                          baseline_only=baseline_only, product_ids=product_ids,
                          **(dict(approval_versions=approval_versions,skip_rechecked=skip_rechecked) if approval_versions is not None else {}))
        except Exception as exc:
            result = dict(status='ERROR', error=type(exc).__name__)
            if isinstance(exc, ValueError):
                result['reason'] = str(exc)
        result['started_at'] = started.astimezone(BEIJING).isoformat()
        if run_now:
            result['trigger'] = 'watermark_approval' if approval_versions is not None else 'manual'
        try:
            result.update(write_review_report(root, ledger_path, datetime.now(timezone.utc)))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            result['review_report_error'] = type(exc).__name__
        atomic_json(root / 'logs' / f'scheduled-image-audit-{started:%Y%m%dT%H%M%S%fZ}.json', result)
        return result
