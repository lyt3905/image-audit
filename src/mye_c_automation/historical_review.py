"""Evaluate fingerprint-bound historical repair candidates through the V2 quality gate."""

import csv
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .account_coordination import account_lock
from .ai_judge.image_quality_v2 import CHECKS
from .ai_judge.staged_vision import fingerprint, phase_prompt
from .configuration import model_api_key
from .image_repairs_v2 import deterministic_quality
from .job_manager import atomic_json
from .model_config import fingerprint as model_fingerprint, load_config, review_models
from .paths import config_root
from .visual_quality import VisualQualityInspector, pending_review_inputs


def _review_packets(manifest, profile):
    seen = set()
    profile_hash = model_fingerprint(profile)
    with manifest.open(encoding='utf-8-sig', newline='') as file:
        reader = csv.DictReader(file)
        if not {'source', 'candidate', 'mask', 'receipt'} <= set(reader.fieldnames or []):
            raise ValueError('REVIEW_MANIFEST_COLUMNS_REQUIRED')
        packets = []
        for row in reader:
            receipt = (manifest.parent / row['receipt']).resolve()
            entry, images = pending_review_inputs(receipt)
            if any(entry[key] != row[key] for key in images) or images['mask'] is None:
                raise ValueError('REVIEW_MANIFEST_BINDING_CHANGED')
            if entry['source'] in seen:
                raise ValueError('REVIEW_MANIFEST_DUPLICATE_SOURCE')
            if (entry['model_config_sha256'] != profile_hash or entry['action'] != 'REMOVE_TEXT'
                    or entry['watermark_policy'] != 'confirmed_styles_v1'
                    or (entry['observation'] or {}).get('local_style_crop')):
                raise ValueError('REVIEW_MANIFEST_POLICY_MISMATCH')
            seen.add(entry['source'])
            packets.append((receipt, entry, images))
    if not packets:
        raise ValueError('REVIEW_MANIFEST_EMPTY')
    return packets


def _candidate_state(packet, run_dir, prompt_hash):
    receipt, entry, images = packet
    result_path = run_dir / entry['source'] / 'result.json'
    binding = dict(receipt=receipt.stem, prompt=prompt_hash,
                   source=entry['source'], candidate=entry['candidate'], mask=entry['mask'])
    previous = json.loads(result_path.read_bytes()) if result_path.is_file() else None
    if previous and previous['binding'] != binding:
        raise ValueError('REVIEW_OUTPUT_BINDING_CHANGED')
    return result_path, binding, previous


def _review_candidate(packet, state, profile):
    receipt, entry, images = packet
    result_path, binding, previous = state
    folder = result_path.parent
    folder.mkdir(parents=True, exist_ok=True)
    policy = dict(model_config=profile, budget={}, watermark_policy=entry['watermark_policy'],
                  watermark_coverage='whole_image_v1')
    inspector = VisualQualityInspector(folder, policy)
    try:
        inspector.budget.configure_model_budget(dict(mode='RECORD_ONLY', usage_source='GATEWAY_REPORTED_UNVERIFIED'),
                                                receipt.stem)
        checked = inspector.inspect_v2(images['source'], images['candidate'], entry['context'], entry['action'],
                                       images['mask'], observation=entry['observation'])
        verdicts = checked.get('judgement', {}).get('results', [])
        verdict = verdicts[0] if verdicts else None
        scan = checked.get('overlay_scan')
        deepseek_pass = bool(verdict and verdict['decision'] == 'MATCH' and not verdict['abstain']
                             and all(verdict['checks'].get(key) is True for key in CHECKS)
                             and scan and scan['status'] == 'NONE')
        status = checked['quality_status']
        if verdict:
            status = 'PASS' if deepseek_pass and checked['ok'] else 'MODEL_REVIEWED'
        elif 'judgement' not in checked and status == 'FAIL_UNKNOWN':
            status = 'LOCAL_REJECTED'
        metrics = inspector.judge.metrics
        row = dict(binding=binding, status=status, quality_status=checked['quality_status'],
                   deepseek_pass=deepseek_pass, verdict=verdict, overlay_scan=scan,
                   transport_error=checked.get('transport_error'),
                   review_error=checked.get('judgement', {}).get('error') or checked.get('reason'),
                   model_requests=(previous or {}).get('model_requests', 0) + metrics['requests'],
                   cache_hits=(previous or {}).get('cache_hits', 0) + metrics['cache_hits'])
        atomic_json(result_path, row)
        return row
    finally:
        inspector.close()


def review_candidates(manifest, output, directory=None, *, verify_only=False):
    """Run an isolated review, reusing only finished rows from the same input and prompt."""
    manifest = Path(manifest).resolve()
    directory = config_root(directory)
    profile = load_config(directory / 'model.local.json')
    models = review_models(profile['models'])
    packets = _review_packets(manifest, profile)
    if verify_only:
        eligible = sum(deterministic_quality(images['source'], images['candidate'], images['mask'])['ok']
                       for _, _, images in packets)
        return dict(status='VERIFIED_INPUTS', images=len(packets), locally_eligible=eligible, model_requests=0)

    key = model_api_key(directory)
    if not key:
        raise ValueError('VLM_API_KEY required')
    prompt_hash = fingerprint(phase_prompt('quality', confirmed_only=True, whole_image_overlay_scan=True))
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    with account_lock('historical-review', directory=output / 'ledger'):
        finished = {'PASS', 'MODEL_REVIEWED', 'LOCAL_REJECTED'}
        rows = {}
        waiting = []
        for packet in packets:
            state = _candidate_state(packet, output, prompt_hash)
            previous = state[2]
            if previous and previous['status'] in finished:
                rows[packet[1]['source']] = previous
            else:
                waiting.append((packet, state))

        gateway_error = None
        old_key = os.environ.get('VLM_API_KEY')
        os.environ['VLM_API_KEY'] = key
        try:
            def review(work):
                return _review_candidate(*work, profile)

            while waiting:
                packet, state = waiting.pop(0)
                row = review((packet, state))
                rows[packet[1]['source']] = row
                if row['status'] != 'LOCAL_REJECTED':
                    if row['status'] == 'MODEL_REVIEW_PENDING':
                        gateway_error = row['transport_error']
                    break
            if gateway_error is None and waiting:
                with ThreadPoolExecutor(max_workers=min(4, profile.get('image_concurrency', 1))) as pool:
                    for (packet, _), row in zip(waiting, pool.map(review, waiting)):
                        rows[packet[1]['source']] = row
        finally:
            if old_key is None:
                os.environ.pop('VLM_API_KEY', None)
            else:
                os.environ['VLM_API_KEY'] = old_key

        reported = [rows[entry['source']] for _, entry, _ in packets if entry['source'] in rows]
        reviewed = sum(row['verdict'] is not None for row in reported)
        locally_rejected = sum(row['status'] == 'LOCAL_REJECTED' for row in reported)
        summary = dict(status='GATEWAY_UNREACHABLE' if gateway_error else
                       'COMPLETE' if reviewed + locally_rejected == len(packets) else 'PARTIAL',
                       model=models[0], images=len(packets), reviewed=reviewed,
                       deepseek_pass=sum(row['deepseek_pass'] for row in reported),
                       passed=sum(row['status'] == 'PASS' for row in reported),
                       locally_rejected=locally_rejected, unreviewed=len(packets) - reviewed - locally_rejected,
                       request_attempts=sum(row['model_requests'] for row in reported),
                       cache_hits=sum(row['cache_hits'] for row in reported),
                       transport_error=gateway_error,
                       results=str(output / 'summary.json'))
        atomic_json(output / 'summary.json', dict(summary, items=reported))
        return summary
