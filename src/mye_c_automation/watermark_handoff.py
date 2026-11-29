"""Hand the immutable results of the foreground watermark pass to background workers."""
from pathlib import Path

from .full_product_audit import build_inventory, download_only, read_state
from .global_styles import read
from .job_manager import atomic_json
from .local_watermark_pass import prepare_local_watermarks
from .product_state import canonical_state_hash
from .watermark_discovery import enqueue


def prepare_final_review(manager, job, reader, policy):
    directory = manager.directory(job['job_id']).resolve()
    state = read_state(directory)
    if state == 'CREATED':
        manager.transition(job['job_id'], 'PREFLIGHT')
    if state in ('CREATED', 'PREFLIGHT'):
        download_only(job['pid'], job['shop_id'], output_dir=directory, site=reader)
        product = read(directory/'audit_product.json', {})
        job = manager.bind_input(job['job_id'], product)
        raw = read(directory/'audit_raw.json', {})
        inventory = build_inventory(product, raw['images'], include_description=True)
        atomic_json(directory/'full_inventory.json', inventory)
        manager.transition(job['job_id'], 'AUDITED')
    if not (directory/'final_inventory.json').is_file():
        inventory = read(directory/'full_inventory.json', {})
        local_job = job
        if not policy.permits('REMOVE_TEXT'):
            local_job = dict(job, image_options=dict(job['image_options'], rights='RIGHTS_UNKNOWN'))
        final, manifest = prepare_local_watermarks(directory, local_job, inventory)
        atomic_json(directory/'local_watermarks.json', manifest)
        atomic_json(directory/'final_inventory.json', final)
    else:
        final = read(directory/'final_inventory.json', {})
        manifest = read(directory/'local_watermarks.json', {})
    if (canonical_state_hash(reader.product(job['pid'])) != job['input_state_sha256']
            or reader.current_shop() != job['shop_id']
            or reader.account_fingerprint() != job['account_fingerprint']):
        raise ValueError('STATE_DRIFT')
    ticket = enqueue(directory, job, final, final_images=True)
    images = manifest['images'].values()
    local = dict(source_images=len(images), matched_images=sum(bool(r['matches']) for r in images),
                 changed_images=sum(r['final_sha256'] != sha for sha,r in manifest['images'].items()),
                 match_seconds=manifest['match_seconds'], repair_seconds=manifest['repair_seconds'])
    return dict(status='FINAL_REVIEW_QUEUED', final_review=ticket, local_watermarks=local)


def write_report(directory, pid, result):
    local = result['local_watermarks']
    lines = [f'# 商品 {pid} · 本地水印处理',
             f"共 {local['source_images']} 张原图，{local['matched_images']} 张命中，{local['changed_images']} 张生成本地修复图。",
             f"最终图片的后台复审记录位于 {result['final_review']['result']}。"]
    if result.get('formal_processing'):
        lines.append(f"正式处理结果位于 {result['formal_processing']['result']}。")
    (Path(directory)/'report.md').write_text('\n\n'.join(lines)+'\n', encoding='utf-8')
