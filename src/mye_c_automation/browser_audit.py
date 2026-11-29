"""Persist and run one browser-requested snapshot using the scheduled audit ledger."""
from contextlib import ExitStack
from datetime import datetime
import os
from pathlib import Path
import re
from uuid import uuid4

from mye_c_automation.account_coordination import account_lock
from mye_c_automation.automation_policy import AutomationPolicy
from mye_c_automation.batch_scheduler import BATCH_STOP_CODES, ITEM_SKIP_CODES, UNKNOWN_WRITE_CODES, outcome_codes
from mye_c_automation.job_manager import atomic_json
from mye_c_automation.one_command import _load
from mye_c_automation.paths import config_root, initialize_data
from mye_c_automation import scheduled_audit as scheduled


REPORT_NAME = 'index.html'
LOCK_NAME = 'scheduled-image-audit'
RECOVERY_CODES = scheduled.READBACK_REQUIRED | {'TRANSLATION_PENDING'}
FAILURE_CODES = {'ERROR', 'FAILED', 'PREWRITE_FAILED', 'BLOCKED_FATAL', 'STATE_DRIFT'}
ITEM_LABELS = {
    'AUTO_VERIFIED': '审核通过', 'CLEAN': '审核通过',
    'NO_LONGER_PENDING': '已不在待编辑，跳过',
    'APPLY_UNKNOWN': '写入结果待核验', 'TRANSLATION_PENDING': '标题翻译待确认',
    'STATUS_TRANSITION_UNVERIFIED': '商品状态更新待核验',
    'FAILED': '审核失败', 'ERROR': '运行失败', 'PREWRITE_FAILED': '写入前失败',
}


class PauseAudit(Exception):
    """A batch cannot proceed until state or local configuration is resolved."""

    def __init__(self, message, *, retryable=True):
        super().__init__(message)
        self.retryable = retryable


def _is_review(row):
    return bool(scheduled.review_label(row) or
                {row.get('status'), row.get('technical_status')} & RECOVERY_CODES)


def _processed_count(results):
    return sum(row.get('skipped') or not ({row.get('status'), row.get('technical_status')} & RECOVERY_CODES)
               for row in results.values())


def _publish(job, shop, journal, state, message, *, retryable=False, round_no=0, active_pid=None):
    batch = journal.get('batch', {})
    items = batch.get('items', [])
    results = batch.get('results', {})
    report = REPORT_NAME if (job / REPORT_NAME).is_file() else None
    finished = bool(report and 'complete' in journal and state in {'done', 'error'} and not retryable)
    status = dict(state=state, shop=shop, total=len(items), processed=_processed_count(results),
                  review=sum(_is_review(row) for row in results.values()), message=message,
                  retryable=retryable, finished=finished, round=round_no, active_pid=active_pid,
                  total_rounds=(len(items) + batch.get('limit', 1) - 1) // batch.get('limit', 1),
                  report=report,
                  updated_at=datetime.now(scheduled.BEIJING).isoformat(timespec='seconds'))
    atomic_json(job / 'status.json', status)
    return status


def _evidence_dir(root, shop, pid, row):
    job_id = row.get('job_id')
    if isinstance(job_id, str) and re.fullmatch(r'JOB_[0-9a-f]{32}', job_id):
        folder = root / 'jobs' / job_id
        if not folder.resolve().is_relative_to((root / 'jobs').resolve()):
            return None
        try:
            job = _load(folder / 'job.json')
        except ValueError:
            return None
        if (job.get('shop_id'), job.get('pid')) == (shop, pid):
            return folder
    return None


def _write_report(job, root, shop, journal, state, message):
    from mye_c_automation.review_gallery import render_gallery
    from mye_c_automation.watermark_library import library_root

    titles = {'done': '已完成', 'paused': '已暂停', 'error': '运行失败'}
    batch = journal.get('batch', {})
    results = batch.get('results', {})
    entries = []
    for pid in batch.get('items', []):
        row = results.get(str(pid))
        if row is None:
            entries.append((str(pid), '尚未处理', '保留在本次审核队列。', None))
            continue
        code = row.get('technical_status') or row['status']
        label = scheduled.review_label(row) or ITEM_LABELS.get(code, '请查看结果')
        reasons = [scheduled.REVIEW_REASONS.get(reason, reason) for reason in row.get('reasons', [])]
        if row.get('skipped'):
            label = '\u5df2\u8df3\u8fc7\uff0c' + label
        details = '、'.join([code, *reasons])
        entries.append((str(pid), label, details, _evidence_dir(root, shop, pid, row)))
    timestamp = datetime.now(scheduled.BEIJING).strftime('%Y-%m-%d %H:%M:%S')
    from .watermark_review_queue import review_entry
    watermark_table,_=review_entry(library_root())
    text = render_gallery(entries, timestamp, title='商品审核报告',
                          intro=f"店铺 {shop} · {titles[state]} · {message} 已处理 {_processed_count(results)} / {len(entries)} 件。",
                          empty='无新商品或未能建立审核队列。', include_attachments=False,
                          watermark_review=watermark_table.as_uri() if watermark_table.is_file() else None)
    temporary = job / f'.index-{uuid4().hex}.tmp'
    temporary.write_text(text, encoding='utf-8')
    os.replace(temporary, job / REPORT_NAME)


def _finish(job, root, shop, journal, state, message, *, retryable=False):
    try:
        _write_report(job, root, shop, journal, state, message)
    except (OSError, ValueError, KeyError, TypeError):
        state, message, retryable = 'error', f'{message} 生成报告失败，可从本次任务重试生成。', True
    return _publish(job, shop, journal, state, message, retryable=retryable)


def _check_site(reader, shop, account=None):
    if reader.current_shop() != shop:
        raise PauseAudit('网页与本机审核程序的当前店铺不一致，请切回该店铺后继续。')
    if account is not None and reader.account_fingerprint() != account:
        raise PauseAudit('本机审核账号已改变，请恢复原账号后继续。')


def _snapshot(ledger_path, state, reader, shop, account, policy, journal):
    allowed = set(policy.config['pid_allowlist'])
    pending = [pid for pid in scheduled.pending_product_ids(reader, shop) if not allowed or pid in allowed]
    _check_site(reader, shop, account)
    baseline_created = state is None
    if baseline_created:
        state = dict(account=account, shop=shop, products={str(pid): {'status': 'BASELINE'} for pid in pending})
    products = state['products']
    recover = sorted(int(pid) for pid, row in products.items()
                     if row.get('resume') and (not allowed or int(pid) in allowed))
    new = [pid for pid in pending if str(pid) not in products]
    retry = [pid for pid in pending if products.get(str(pid), {}).get('retry_before_job')]
    batch = dict(id=journal['id'], scope=journal['scope'], policy=policy.sha256, items=list(dict.fromkeys([*recover, *new, *retry])),
                 results={}, limit=min(5, policy.config['max_products_per_run']),
                 baseline_created=baseline_created)
    state['browser_batch'] = batch
    atomic_json(ledger_path, state)
    return state


def _result_row(item):
    reasons = dict.fromkeys(reason for value in item.get('deferred_items') or []
                            for reason in value.get('reasons') or []
                            if isinstance(reason, str) and re.fullmatch(r'[A-Z0-9_]+', reason))
    statuses = outcome_codes(item)
    return dict(status=item['status'], technical_status=item.get('technical_status'),
                job_id=item.get('job_id'), reasons=list(reasons),
                skipped=bool(statuses & ITEM_SKIP_CODES and not statuses & BATCH_STOP_CODES))


def _try_batch(job, root, directory, shop, journal, ledger_path, *, journal_missing):
    config = _load(directory / 'site.local.json')
    policy = AutomationPolicy.load(directory / 'automation.local.json')
    if not policy.config['enabled'] or shop not in policy.config['shop_allowlist']:
        raise PauseAudit('该店铺未获本机正式审核授权。', retryable=False)
    reader = scheduled._reader(config)
    _check_site(reader, shop)
    account = reader.account_fingerprint()
    if not isinstance(account, str) or not account:
        raise PauseAudit('无法核对本机审核账号，请检查配置。')
    if journal.get('account', account) != account or journal.get('policy', policy.sha256) != policy.sha256:
        raise PauseAudit('账号或审核策略已改变，请恢复本次任务开始时的配置。')

    state = _load(ledger_path) if ledger_path.is_file() else None
    if state is not None and (state.get('account'), state.get('shop')) != (account, shop):
        raise PauseAudit('定时审核账本属于其他账号或店铺，请检查本机配置。', retryable=False)
    active = state.get('browser_batch') if state is not None else None
    if active is not None and active['id'] != journal['id']:
        if journal_missing and active.get('scope') == journal['scope']:
            if active.get('policy') != policy.sha256:
                raise PauseAudit('审核策略已改变，请恢复本次任务开始时的配置。')
            journal['id'] = active['id']
        else:
            raise PauseAudit('已有另一批网页审核未结束，请先从原任务目录继续。')
    journal.update(account=account, policy=policy.sha256)
    atomic_json(job / 'queue.json', journal)
    if active is None:
        if 'batch' in journal:
            raise PauseAudit('找不到原批次账本，请核对本机数据目录。', retryable=False)
        state = _snapshot(ledger_path, state, reader, shop, account, policy, journal)
    batch = state['browser_batch']
    journal['batch'] = batch
    atomic_json(job / 'queue.json', journal)
    worker = scheduled.scheduled_item_runner(config, directory, root, shop, account, policy)

    for position, pid in enumerate(batch['items']):
        key = str(pid)
        saved = batch['results'].get(key)
        shared = state['products'].get(key, {})
        if saved and not outcome_codes(saved) & BATCH_STOP_CODES and (
            saved.get('skipped') or not (shared.get('resume') or shared.get('retry_before_job'))
        ):
            continue
        _check_site(reader, shop, account)
        round_no = position // batch['limit'] + 1
        _publish(job, shop, journal, 'running', f'第 {round_no} 批，正在审核商品 {pid}…',
                 round_no=round_no, active_pid=pid)

        def record(item, _shared_entry):
            batch['results'][key] = _result_row(item)

        item = scheduled.process_scheduled_item(ledger_path, state, pid,
                                                shared.get('job_id') if shared.get('resume') else None,
                                                worker, record)
        atomic_json(job / 'queue.json', journal)
        codes = outcome_codes(item)
        if codes & UNKNOWN_WRITE_CODES:
            raise PauseAudit(f'商品 {pid} 的写入结果待回读核验，本批后续商品已暂停。')
        if codes & BATCH_STOP_CODES:
            raise PauseAudit(f'\u5546\u54c1 {pid} \u89e6\u53d1\u5e97\u94fa\u6216\u5168\u5c40\u6838\u9a8c\uff0c\u8bf7\u68c0\u67e5\u62a5\u544a\u540e\u7ee7\u7eed\u3002')

    skipped = sum(bool(row.get('skipped') or {row['status'], row.get('technical_status')} & FAILURE_CODES)
                  for row in batch['results'].values())
    message = (f'\u672c\u6b21\u961f\u5217\u5df2\u7ed3\u675f\uff0c\u5176\u4e2d {skipped} \u4ef6\u56e0\u5f02\u5e38\u8df3\u8fc7\uff0c\u8bf7\u67e5\u770b\u62a5\u544a\u3002'
               if skipped else '\u672c\u6b21\u5ba1\u6838\u961f\u5217\u5df2\u5904\u7406\u3002')
    if batch['baseline_created']:
        message = '已登记现有待编辑商品作为基线，下一次将从新商品开始审核。'
    elif not batch['items']:
        message = '无新商品需要审核。'
    journal['complete'] = dict(state='error' if skipped else 'done', message=message)
    atomic_json(job / 'queue.json', journal)
    return journal['complete']


def run_browser_audit(*, expected_shop, job_dir, config_dir=None, data_dir=None):
    if type(expected_shop) is not int or expected_shop <= 0:
        raise ValueError('INVALID_EXPECTED_SHOP')
    job = Path(job_dir).resolve()
    job.mkdir(parents=True, exist_ok=True)
    root = initialize_data(data_dir)
    directory = config_root(config_dir)
    ledger_path = root / 'ledger' / 'scheduled-image-audit.json'
    scope = dict(shop=expected_shop, job_dir=str(job), data_dir=str(root), config_dir=str(directory))
    with account_lock('browser-audit', directory=job, timeout=0):
        journal_path = job / 'queue.json'
        journal_missing = not journal_path.is_file()
        journal = dict(scope=scope, id=uuid4().hex) if journal_missing else _load(journal_path)
        if journal.get('scope') != scope:
            raise ValueError('BROWSER_AUDIT_JOB_SCOPE_MISMATCH')
        if 'complete' in journal and (job / 'status.json').is_file():
            status = _load(job / 'status.json')
            if status.get('state') == journal['complete']['state'] and not status.get('retryable') and (
                    job / REPORT_NAME).is_file():
                return status
        try:
            with ExitStack() as locks:
                try:
                    locks.enter_context(account_lock(LOCK_NAME, directory=ledger_path.parent, timeout=0))
                except TimeoutError:
                    return _finish(job, root, expected_shop, journal, 'paused',
                                   '本机定时审核正在运行，结束后可继续。', retryable=True)
                complete = journal.get('complete')
                if complete is None:
                    _publish(job, expected_shop, journal, 'queued', '正在核对店铺并准备本次审核…')
                    complete = _try_batch(job, root, directory, expected_shop, journal, ledger_path,
                                         journal_missing=journal_missing)
                state = _load(ledger_path)
                active = state.get('browser_batch') or {}
                if active.get('id') == journal['id']:
                    del state['browser_batch']
                    atomic_json(ledger_path, state)
                return _finish(job, root, expected_shop, journal, **complete)
        except PauseAudit as exc:
            return _finish(job, root, expected_shop, journal, 'paused', str(exc), retryable=exc.retryable)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            code = str(exc) if re.fullmatch(r'[A-Z0-9_]+(?:: [A-Za-z0-9_.-]+)?', str(exc)) else type(exc).__name__
            return _finish(job, root, expected_shop, journal, 'error', f'本机审核未完成（{code}）。', retryable=True)

