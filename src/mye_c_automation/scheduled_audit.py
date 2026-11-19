"""Discover and process newly pending products for one authorized account/shop."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from uuid import uuid4

from mye_c_automation.account_coordination import account_lock
from mye_c_automation.automation_policy import AutomationPolicy
from mye_c_automation.batch_scheduler import HALT
from mye_c_automation.job_manager import atomic_json
from mye_c_automation.one_command import _load, _reader, process_product
from mye_c_automation.paths import config_root, initialize_data


BEIJING = timezone(timedelta(hours=8))
READBACK_REQUIRED = {'APPLY_UNKNOWN', 'CONTENT_REVIEW_REQUIRED', 'STATUS_TRANSITION_UNVERIFIED'}
HALT_ROUND = HALT | {'ERROR', 'FAILED', 'PREWRITE_FAILED'}
REVIEW_STATUSES = {
    'DEFERRED': '待复核',
    'PARTIALLY_AUTO_FIXED': '部分整改已保存，待复核',
    'REVIEW_REQUIRED': '待复核',
    'CONTENT_REVIEW_REQUIRED': '写回内容待核验',
}
REVIEW_REASONS = {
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


def poll(path, reader, shop, run_product, *, limit, allowlist=(), baseline_only=False, product_ids=()):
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
    products = state['products']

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
                      if row.get('resume') and (not allowed or int(pid) in allowed)
                      and (not requested or int(pid) in requested))
    items = []
    halted = False

    def handle(pid, resume):
        key = str(pid)

        def created(job):
            products[key] = dict(status='STARTED', job_id=job, resume=True)
            atomic_json(path, state)

        try:
            result = run_product(pid, resume, created)
        except Exception as exc:
            result = dict(status='ERROR', error=type(exc).__name__)
        statuses = {result['status'], result.get('technical_status')}
        job = products.get(key, {}).get('job_id')
        if job:
            result.setdefault('job_id', job)
        products[key] = dict(status=result['status'], technical_status=result.get('technical_status'), job_id=job,
                             resume=bool(job and statuses & (READBACK_REQUIRED | {'ERROR'})),
                             retry_before_job=not job and 'ERROR' in statuses)
        atomic_json(path, state)
        items.append(dict(pid=pid, recovery=bool(resume), **{k: v for k, v in result.items() if k != 'pid'}))
        return statuses

    # An earlier uncertain save gets read back without blocking unrelated new products.
    for pid in recovery:
        handle(pid, products[str(pid)]['job_id'])
    try:
        ids = scan()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return dict(status='ERROR', shop=shop, reason='PENDING_SCAN_FAILED', error=type(exc).__name__, items=items)
    new = [pid for pid in ids if str(pid) not in products]
    retry = [pid for pid in ids if products.get(str(pid), {}).get('retry_before_job')]
    if requested:
        pending = set(ids)
        queue = [pid for pid in product_ids if pid in pending and pid not in recovery]
    else:
        queue = (new + retry)[:limit]
    for pid in queue:
        if handle(pid, None) & HALT_ROUND:
            halted = True
            break
    sync_review_membership(ids)
    unresolved = any(row.get('resume') and (not requested or int(pid) in requested) for pid, row in products.items())
    result = dict(status='RECOVERY_REQUIRED' if halted or unresolved else 'OK',
                  shop=shop, pending_count=len(ids), new_count=len(new), items=items)
    if requested:
        result.update(requested_product_ids=list(product_ids), not_pending_ids=sorted(requested-pending-set(recovery)))
    return result


def write_review_report(root, ledger_path, updated_at):
    from mye_c_automation.review_gallery import render_gallery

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
                            if len(images.get('main') or []) > 6:
                                reasons.append('主图数量超过 6 张')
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
    lines = ['# 定时图片审核待复核清单', '',
             f'更新时间 {timestamp}（北京时间）', '',
             '[查看图片和 DeepSeek 审核意见](scheduled-review.html)', '',
             f'店铺 {state.get("shop", "未登记")} · 共 {len(entries)} 件', '',
             *(entries or ['暂无待复核商品。']), '']
    for output, content in ((gallery, render_gallery(gallery_entries, timestamp)), (path, '\n'.join(lines))):
        temp = output.with_name(f'{output.name}.{uuid4().hex}.tmp')
        temp.write_text(content, encoding='utf-8')
        temp.replace(output)
    return dict(review_report=str(path), review_gallery=str(gallery), review_count=len(entries))


def run_scheduled_audit(*, config_dir=None, data_dir=None, baseline_only=False, run_now=False,
                        product_ids=(), review_report_only=False):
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

            def run_product(pid, resume, created):
                return process_product(f"{config['base'].rstrip('/')}/products/{pid}", config_dir=directory,
                                       data_dir=root, shop=shop, resume=resume, expected_policy_sha256=policy.sha256,
                                       scheduled_account=account, on_job_created=created)

            result = poll(ledger_path, reader, shop, run_product,
                          limit=policy.config['max_products_per_run'], allowlist=policy.config['pid_allowlist'],
                          baseline_only=baseline_only, product_ids=product_ids)
        except Exception as exc:
            result = dict(status='ERROR', error=type(exc).__name__)
            if isinstance(exc, ValueError):
                result['reason'] = str(exc)
        result['started_at'] = started.astimezone(BEIJING).isoformat()
        if run_now:
            result['trigger'] = 'manual'
        try:
            result.update(write_review_report(root, ledger_path, datetime.now(timezone.utc)))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            result['review_report_error'] = type(exc).__name__
        atomic_json(root / 'logs' / f'scheduled-image-audit-{started:%Y%m%dT%H%M%S%fZ}.json', result)
        return result
