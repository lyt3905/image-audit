"""Conservative serial batch scheduling with explicit circuit-breaker outcomes."""
from pathlib import Path
import time

UNKNOWN_WRITE_CODES = {'APPLY_UNKNOWN', 'STATUS_TRANSITION_UNVERIFIED'}
GLOBAL_STOP_CODES = {
    'SHOP_MISMATCH', 'SHOP_CONTEXT_CHANGED', 'SHOP_CONTEXT_UNVERIFIED',
    'ACCOUNT_MISMATCH', 'RESUME_ACCOUNT_MISMATCH', 'SCHEDULE_ACCOUNT_OR_MODE_MISMATCH',
    'SCHEDULE_PRODUCT_CONTEXT_MISMATCH',
    'AUTOMATION_POLICY_CHANGED', 'GLOBAL_INTEGRITY_ERROR', 'EXECUTION_LEDGER_CONFLICT', 'BLOCKED_FATAL',
}
BATCH_STOP_CODES = GLOBAL_STOP_CODES | UNKNOWN_WRITE_CODES | {'BATCH_WRITE_BLOCKED'}
ITEM_SKIP_CODES = {
    'STATE_DRIFT', 'CONTENT_REVIEW_REQUIRED', 'RESERVED', 'TRANSLATION_PENDING',
    'ERROR', 'FAILED', 'PREWRITE_FAILED','DISCOVERY_QUEUED',
}


def outcome_codes(result):
    return {result.get('status'), result.get('technical_status')}


def classify_batch_exception(error, *, fallback):
    code = str(error)
    return {'status': code if isinstance(error, ValueError) and code in BATCH_STOP_CODES else fallback,
            'error': type(error).__name__}


class BatchWriteGate:
    """Coordinate writes in one batch while the caller holds the account lock."""

    def __init__(self, marker=None):
        self.marker = Path(marker) if marker is not None else None

    def blocked(self):
        return self.marker is not None and self.marker.exists()

    def begin(self):
        if self.marker is not None:
            self.marker.touch(exist_ok=False)

    def confirm(self):
        if self.marker is not None:
            self.marker.unlink(missing_ok=True)


def run_batch(pids,shop,policy,run_one,*,execution=True):
    if not isinstance(pids,list) or not pids or len(pids)!=len(set(pids)):raise ValueError('INVALID_BATCH')
    for pid in pids:policy.authorize(pid,shop,[],product_count=len(pids),execution=execution)
    started=time.perf_counter();items=[];halted=False;skipped=[]
    for pid in pids:
        try:
            policy.verify_current()
            result=run_one(pid,shop)
        except Exception as exc:
            result=classify_batch_exception(exc,fallback='APPLY_UNKNOWN' if execution else 'ERROR')
        items.append({'pid':pid,'shop':shop,'result':result})
        codes=outcome_codes(result)
        if codes & BATCH_STOP_CODES:
            halted=True;break
        if codes & ITEM_SKIP_CODES:
            skipped.append(pid)
    return {'schema':'auto-batch/v1','items':items,'halted':halted,'skipped_ids':skipped,'not_started':pids[len(items):],
            'elapsed_ms':round((time.perf_counter()-started)*1000,3),'write_concurrency':1}
