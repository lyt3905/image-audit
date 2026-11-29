"""Durable handoff to the ordinary formal product workflow, isolated from read-only review."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import time_ns

from .account_coordination import account_lock
from .batch_scheduler import UNKNOWN_WRITE_CODES, outcome_codes
from .job_manager import JobManager, atomic_json
from .paths import config_root, data_root
from .watermark_library import library_root


def _read(path):
    return json.loads(path.read_bytes())


def _key(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def shared_gate_root():
    # A second job root or profile must observe this account's interrupted write.
    return data_root(use_environment=False) / 'ledger' / 'formal-continuation'


def _config_folder(jobs, config):
    return Path(jobs).resolve() / 'watermark-continuation' / _key(os.path.normcase(str(config_root(config))))


def enqueue(directory, job, *, config_dir, data_dir, select_shop=False, scheduled_account=None, product_count=1):
    directory = Path(directory).resolve()
    jobs = Path(data_dir).resolve() / 'jobs'
    account = job.get('account_fingerprint', '')
    if (job['mode'] != 'auto_apply' or not re.fullmatch('[0-9a-f]{64}', account)
            or not job.get('input_state_sha256') or directory.parent != jobs
            or directory.name != job['job_id'] or JobManager(jobs).load(directory.name) != job):
        raise ValueError('FORMAL_PARENT_BINDING_INVALID')
    invocation = _read(directory / 'process_invocation.json')
    config = config_root(config_dir)
    if (config != config_root(invocation['config_directory']) or scheduled_account not in (None, account)
            or scheduled_account != invocation.get('scheduled_account')):
        raise ValueError('FORMAL_SCOPE_MISMATCH')
    folder = _config_folder(jobs, config) / account
    folder.mkdir(parents=True, exist_ok=True)
    library = str(library_root())
    approved = [rule for rule in job.get('global_style_rules', [])
                if rule.get('status', 'active') in {'active', 'keep'}]
    final = directory / 'final_inventory.json'
    final_inputs = None
    if final.is_file():
        inventory = _read(final)
        final_inputs = [sorted(inventory['contents']), [(r['id'], r['sha256']) for r in inventory['occurrences']]]
    identity = _key([library, job['pid'], job['shop_id'], job['input_state_sha256'], invocation['policy_sha256'],
                     approved, final_inputs, job.get('image_options'), job.get('model_config'),
                     job.get('watermark_store'), scheduled_account, select_shop])
    path = folder / (identity + '.json')
    with account_lock('enqueue', directory=folder):
        if not path.exists():
            atomic_json(path, dict(status='QUEUED', created=time_ns(), parent_job_id=directory.name,
                                   config=str(config), data=str(jobs.parent), policy=invocation['policy_sha256'], library=library,
                                   scheduled_account=scheduled_account, product_count=product_count,
                                   select_shop=select_shop))
        parent = _read(path)['parent_job_id']
    wake(jobs, config)
    return dict(queue=str(folder), result=str(path), parent_job_id=parent)


def _work(folder):
    rows = [(row['created'], path) for path in folder.glob('*.json')
            if (row := _read(path))['status'] in {'QUEUED', 'RUNNING'}]
    return [path for _, path in sorted(rows)]


def wake(jobs, config_directory):
    scope = _config_folder(jobs, config_directory)
    if not scope.is_dir():
        return
    for folder in scope.iterdir():
        if not folder.is_dir() or not _work(folder):
            continue
        try:
            with account_lock('drain', directory=folder, timeout=0):
                pass
        except TimeoutError:
            continue
        with (folder / 'worker.log').open('ab') as log:
            try:
                subprocess.Popen([sys.executable, '-B', '-m', 'mye_c_automation.watermark_continuation', str(folder)],
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            except OSError as exc:
                log.write(f'Could not launch continuation worker: {exc}\n'.encode())


def _child_result(parent, child):
    if not child or not re.fullmatch(r'JOB_[a-zA-Z0-9]+', child):
        return None
    directory = parent.parent / child
    path = directory / 'process_result.json'
    if path.is_file():
        result = _read(path)
        if result.get('job_id') == child:
            return result
    return None


def _record(path, row, result, gate):
    status = result.get('technical_status') or result['status']
    saved = dict(row, status=status, formal_result=result)
    unknown = bool(outcome_codes(result) & UNKNOWN_WRITE_CODES)
    if unknown or (gate / 'write-in-progress').exists():
        # Persist the reason before finishing the item. An interrupted write can
        # then block another worker even if the original process disappears.
        saved['recovery_required'] = True
        atomic_json(gate / 'recovery.json', dict(ticket=str(path)))
    atomic_json(path, saved)
    (gate / 'owner.json').unlink(missing_ok=True)


def _reconciled(gate):
    owner_file = gate / 'owner.json'
    if owner_file.exists():
        # We own the account lock: the previous process terminated before it
        # published its outcome. Attribute its marker to its own task.
        owner = Path(_read(owner_file)['ticket'])
        prior = _read(owner)
        parent = Path(prior['data']) / 'jobs' / prior['parent_job_id']
        result = _child_result(parent, prior.get('child'))
        if not result and (gate / 'write-in-progress').exists():
            result = dict(status='APPLY_UNKNOWN', reason='WORKER_INTERRUPTED_DURING_WRITE')
        if result:
            _record(owner, prior, result, gate)
        else:
            owner_file.unlink()
    stop = gate / 'recovery.json'
    if not stop.exists():
        return True
    ticket = Path(_read(stop)['ticket'])
    row = _read(ticket)
    prior = row.get('formal_result') or {}
    child = prior.get('previous_job_id') or row.get('child') or prior.get('job_id')
    parent = Path(row['data']) / 'jobs' / row['parent_job_id']
    result = _child_result(parent, child)
    if not result and child and re.fullmatch(r'JOB_[a-zA-Z0-9]+', child):
        # Preflight recovery records its independent readback in its own job,
        # then starts the remainder under a different child job.
        proof = parent.parent / child / 'preflight_recovery_verification.json'
        if proof.is_file():
            checked = _read(proof)
            if checked.get('job_id') == child and checked.get('status') == 'AUTO_VERIFIED':
                result = dict(status='PREFLIGHT_WRITE_VERIFIED', job_id=child, evidence=str(proof))
    if not result or (result.get('technical_status') or result.get('status')) not in {
            'AUTO_VERIFIED', 'PARTIALLY_AUTO_FIXED', 'CLEAN', 'PREFLIGHT_WRITE_VERIFIED'}:
        return False
    atomic_json(ticket, dict(row, status=result['status'], recovery_required=False, formal_result=result))
    (gate / 'write-in-progress').unlink(missing_ok=True)
    stop.unlink()
    return True


def _execute(path, gate):
    from .one_command import process_product
    row = _read(path)
    jobs = Path(row['data']) / 'jobs'
    manager = JobManager(jobs)
    parent = manager.directory(row['parent_job_id'])
    job = manager.load(parent.name)
    invocation = _read(parent / 'process_invocation.json')
    if (job['mode'] != 'auto_apply' or path.parent != _config_folder(jobs, row['config']) / job['account_fingerprint']
            or config_root(invocation['config_directory']) != Path(row['config'])
            or invocation['policy_sha256'] != row['policy']
            or invocation.get('scheduled_account') != row['scheduled_account']):
        raise ValueError('FORMAL_SCOPE_MISMATCH')
    marker = gate / 'write-in-progress'
    if row['status'] == 'RUNNING':
        completed = _child_result(parent, row.get('child'))
        if completed:
            _record(path, row, completed, gate)
            return
    if marker.exists():
        _record(path, row, dict(status='APPLY_UNKNOWN', reason='UNRECONCILED_WRITE'), gate)
        return
    def created(child):
        row['child'] = child
        atomic_json(path, row)
    atomic_json(gate / 'owner.json', dict(ticket=str(path)))
    row['status'] = 'RUNNING'
    atomic_json(path, row)
    previous_library = os.environ.get('MYEC_WATERMARK_LIBRARY')
    try:
        os.environ['MYEC_WATERMARK_LIBRARY'] = row['library']
        result = process_product(invocation['url'], config_dir=Path(row['config']), data_dir=jobs.parent,
                                 shop=job['shop_id'], resume=row.get('child'), select_shop=row['select_shop'],
                                 scheduled_account=row['scheduled_account'], product_count=row['product_count'],
                                 expected_policy_sha256=row['policy'], on_job_created=created,
                                 _local_parent=parent, batch_marker=str(marker))
    finally:
        if previous_library is None:
            os.environ.pop('MYEC_WATERMARK_LIBRARY', None)
        else:
            os.environ['MYEC_WATERMARK_LIBRARY'] = previous_library
    _record(path, row, result, gate)


def drain(folder):
    folder = Path(folder).resolve()
    if not re.fullmatch('[0-9a-f]{64}', folder.name):
        raise ValueError('FORMAL_SCOPE_MISMATCH')
    gate = shared_gate_root() / folder.name
    # Check again after releasing the worker lock so an enqueuer cannot miss
    # the final task while observing the previous worker in shutdown.
    while _work(folder):
        try:
            with account_lock('drain', directory=folder, timeout=0):
                for path in _work(folder):
                    with account_lock('formal', directory=gate, timeout=86400):
                        if not _reconciled(gate):
                            return
                        if _read(path)['status'] not in {'RUNNING', 'QUEUED'}:
                            continue
                        try:
                            _execute(path, gate)
                        except Exception as exc:
                            _record(path, _read(path), dict(status='FAILED', error=str(exc)), gate)
        except TimeoutError:
            return


if __name__ == '__main__':
    drain(Path(sys.argv[1]))

