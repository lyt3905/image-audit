"""Reopen deferred images when a newly approved shop template covers them."""
import hashlib
import re
from pathlib import Path

from .global_styles import digest, frozen, matches, read
from .job_manager import atomic_json
from .watermark_library import library_root

WAIT_REASONS = {'UNCONFIRMED_WATERMARK', 'OVERLAY_DETECTION_UNCERTAIN',
                'WATERMARK_STORE_AMBIGUOUS','KNOWN_WATERMARK_REMAINS'}


def _versions(job):
    return {rule['approval_version'] for rule in job.get('global_style_rules',[]) if rule.get('approval_version')}


def _waiting_file(data, account, shop, pid):
    scope = hashlib.sha256(account.encode()).hexdigest()
    return data / 'ledger' / 'watermark-waiting' / scope / str(shop) / f'{pid}.json'


def record_result(directory, job, result):
    account = job.get('account_fingerprint')
    if job['mode'] != 'auto_apply' or not account:
        return
    path = _waiting_file(directory.parent.parent, account, job['shop_id'], job['pid'])
    waiting = any(WAIT_REASONS.intersection(item.get('reasons') or [])
                  for item in result['deferred_items'])
    if waiting or path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(path, dict(job_id=job['job_id'], waiting=waiting))
    if waiting:
        invocation = read(directory/'process_invocation.json',{})
        if invocation.get('config_directory'):
            from .watermark_events import waiting as notify_waiter
            notify_waiter(library_root(), directory.parent.parent, invocation['config_directory'], job)


def previous_readings(directory, job, excluded):
    """Reuse sealed observations only for unchanged, non-writable images."""
    if not excluded:
        return {}
    account = job['account_fingerprint']
    pointer = _waiting_file(directory.parent.parent,account,job['shop_id'],job['pid'])
    prior_id = read(pointer,{}).get('job_id','')
    readings = {}
    if re.fullmatch(r'JOB_[0-9a-f]{32}',prior_id) and prior_id!=job['job_id']:
        prior = directory.parent/prior_id
        snapshot = read(prior/'job.json',{})
        identity = ('account_fingerprint','shop_id','pid','model_config')
        if all(snapshot.get(k)==job.get(k) for k in identity):
            manifest = read(prior/'full_audit_evidence_manifest.json',{})
            judgement = prior/'full_ai_judgements.json'
            if (judgement.is_file() and manifest.get('source_sha256')==snapshot.get('input_state_sha256')
                    and any(f['path']==judgement.name and f['sha256']==digest(judgement)
                            for f in manifest.get('files',[]))):
                for sha,row in read(judgement,{}).items():
                    if sha in excluded and (row.get('observation') or {}).get('image_sha256')==sha:
                        readings[sha]=dict(row,reused_from_job=prior_id,
                            assessed_approval_versions=row.get('assessed_approval_versions',sorted(_versions(snapshot))))
    for sha in excluded-readings.keys():
        readings[sha]=dict(decision='REVIEW',observation=None,results=[],models=[],
                           reason_codes=['OUTSIDE_WATERMARK_RECHECK'],excluded_from_recheck=True)
    return readings


def affected_sources(directory, approved):
    previous = read(directory / 'job.json', {})
    seen = _versions(previous)
    by_version = {rule['approval_version']:rule for rule in approved if rule.get('approval_version')}
    scoped = bool(previous.get('watermark_sources'))
    if not by_version or not scoped and by_version.keys()<=seen:
        return []
    judgements = read(directory/'full_ai_judgements.json',{}) if scoped else {}
    entries = read(directory / 'watermark_preflight.json', {}).get('items', {})
    inventory = read(directory / 'full_inventory.json', {}).get('contents', {})
    quality = read(directory / 'v2_quality.json', {}).get('watermark_results', {})
    publication = read(directory/'process_result.json',{}).get('watermark_publication',{})
    affected = set()
    for sha, entry in entries.items():
        carried = judgements.get(sha,{}).get('assessed_approval_versions')
        new_versions = by_version.keys() - (seen if carried is None else set(carried))
        pending = quality.get(sha,{}).get('status') in {'PARTIALLY_REMOVED','MATCHED_NOT_REMOVED'}
        if not new_versions or sha not in inventory or not (pending or entry.get('overlay_review_reason') in WAIT_REASONS):
            continue
        source = Path(inventory[sha]['file'])
        if not source.is_file() or digest(source) != sha:
            continue
        hits = matches(source, [by_version[v] for v in sorted(new_versions)], source_store=entry.get('source_store',''))
        if publication.get(sha)=='CANDIDATE_VERIFIED':
            cleared = {r['id'] for r in quality.get(sha,{}).get('positions',[]) if r['status']=='REMOVED'}
            old = [h for h in entry.get('approved_matches',[]) if 'LIBRARY_'+h['sample_id'] in cleared]
            from .ai_judge.staged_vision import overlay_covered
            def already_cleared(hit):
                return any(h['style']==hit['style'] and h.get('source_store')==hit.get('source_store')
                           and h.get('content_type','TEXT')==hit.get('content_type','TEXT')
                           and overlay_covered(dict(hit,content_type=hit.get('content_type','TEXT')),[h])
                           and overlay_covered(dict(h,content_type=h.get('content_type','TEXT')),[hit]) for h in old)
            hits = [h for h in hits if not already_cleared(h)]
        regions = [m for m in entry.get('regional_decisions',[]) if m['action']=='REVIEW']
        if regions:
            from .ai_judge.staged_vision import overlay_covered
            # A reviewer can narrow a mixed text/graphic crop to a logo. Queue by
            # geometry; the frozen human approval still authorizes the actual repair.
            boxes = [dict(bbox=region['bbox']) for region in regions if 'bbox' in region]
            hits = [hit for hit in hits if any(
                overlay_covered(dict(bbox=hit['bbox'],content_type='TEXT'), [box])
                or overlay_covered(dict(box,content_type='TEXT'), [dict(bbox=hit['bbox'])])
                for box in boxes)]
        if hits:
            affected.add(sha)
            candidate = quality.get(sha,{}).get('candidate_sha256')
            if candidate:
                affected.add(candidate)
    return sorted(affected)


def ready(data, account, shop, products, eligible, limit, *, approval_versions=None, version_sources=None):
    """Only read a prior job belonging to the same authorized account, shop and PID."""
    if not eligible or limit <= 0:
        return {}
    root = library_root()
    decisions = read(root/'global-style-decisions.json',{})
    if not any(r.get('status')=='active' and r.get('approval_version') for r in decisions.values()):
        return {}
    approved_by_store = {}
    queued = {}
    for pid in eligible:
        row = products.get(str(pid), {})
        waiting = read(_waiting_file(data,account,shop,pid),{})
        if waiting:
            job_id = waiting.get('job_id') if waiting['waiting'] else None
        else:
            deferred = {'DEFERRED','PARTIALLY_AUTO_FIXED','REVIEW_REQUIRED'}
            job_id = row.get('job_id') if deferred.intersection((row.get('status'),row.get('technical_status'))) else None
        if not isinstance(job_id,str) or not re.fullmatch(r'JOB_[0-9a-f]{32}',job_id):
            continue
        directory = data/'jobs'/job_id
        job = read(directory/'job.json',{})
        if (job.get('account_fingerprint'),job.get('shop_id'),job.get('pid'),job.get('mode')) != (account,shop,pid,'auto_apply'):
            continue
        store=job.get('watermark_store')
        if store is None:
            from .source_store import resolve_store
            store=resolve_store(read(directory/'audit_product.json',{}),directory.parent,account)
        if not store:
            continue
        if store not in approved_by_store:
            approved_by_store[store]=[r for r in frozen(root,source_store=store) if r.get('source_store')==store
                                      and r.get('approval_version') and r.get('status')=='active'
                                      and (approval_versions is None or r['approval_version'] in approval_versions)]
        approved=approved_by_store[store]
        if version_sources is None:
            scope = affected_sources(directory,approved)
        else:
            scope_union=set()
            for rule in approved:
                matched=affected_sources(directory,[rule])
                if matched:
                    scope_union.update(matched)
                    version_sources.setdefault(rule['approval_version'],{})[str(pid)]=matched
            scope=sorted(scope_union)
        if scope:
            if not waiting:
                pointer = _waiting_file(data,account,shop,pid)
                pointer.parent.mkdir(parents=True,exist_ok=True)
                atomic_json(pointer,dict(job_id=job_id,waiting=True))
            queued[pid] = scope
            if len(queued) == limit:
                break
    return queued
