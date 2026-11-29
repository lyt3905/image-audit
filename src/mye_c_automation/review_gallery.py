"""Render local audit evidence without contacting the site or the model."""
from base64 import b64encode
from collections import defaultdict
from html import escape
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

from PIL import Image, ImageOps

from mye_c_automation.one_command import _load


IMAGE_DECISIONS = {'KEEP': '通过', 'REVIEW': '待复核', 'REMOVE_TEXT': '建议去水印',
                   'DELETE': '建议移除', 'AI_REGENERATE': '建议重制'}
QUALITY_REASONS = {'FAIL_WATERMARK_REMAINS': '仍有水印残留', 'FAIL_IDENTITY': '商品一致性未通过',
                   'DUPLICATE_CANDIDATE_PIXELS': '与此前候选图像素相同'}
QUALITY_CHECKS = {'identity_preserved': '商品一致性', 'packaging_preserved': '包装保留',
                  'protected_print_preserved': '受保护印刷保留', 'overlay_removed': '水印去除'}
POOL_NAMES = {'main': '主图', 'detail': '详情图', 'sku': 'SKU 图', 'description': '正文图片'}


def _read_evidence(directory, name):
    try:
        return _load(directory / name)
    except ValueError:
        return {}


def _preview(directory, source, label, include_attachments):
    if source:
        path = (directory / Path(source)).resolve()
        if path.is_relative_to(directory.resolve()):
            try:
                with Image.open(path) as image:
                    extension = Image.registered_extensions()
                    suffix = next((ext for ext, image_format in extension.items() if image_format == image.format), '')
                    image = ImageOps.exif_transpose(image).convert('RGBA')
                    image.thumbnail((520, 520))
                    background = Image.new('RGB', image.size, 'white')
                    background.paste(image, mask=image.getchannel('A'))
                    buffer = BytesIO()
                    background.save(buffer, format='JPEG', quality=82)
                    encoded = b64encode(buffer.getvalue()).decode('ascii')
                    attachment = quote(f'../jobs/{directory.name}/{path.relative_to(directory.resolve()).as_posix()}')
                    filename = escape(path.stem + suffix)
                    preview = f'<img src="data:image/jpeg;base64,{encoded}" alt="{escape(label)}" loading="lazy">'
                    if include_attachments:
                        preview += f'<a href="{attachment}" download="{filename}">保存原尺寸图片</a>'
                    return preview
            except (OSError, ValueError, Image.DecompressionBombError):
                pass
    return '<div class="missing">没有可展示的本地图片</div>'


def _location(row):
    if row.get('target_type') == 'sku_reference' and isinstance(row.get('sku_row_index'), int):
        return f"SKU 规格 {row['sku_row_index'] + 1} 的图片引用"
    pool, index = row.get('pool'), row.get('index')
    if pool in POOL_NAMES and isinstance(index, int):
        return f'{POOL_NAMES[pool]} {index + 1}'
    return row.get('id') or '图片'


def _attempt(directory, row, include_attachments):
    label = '去水印尝试' if row.get('action') == 'REMOVE_TEXT' else '图片修复尝试'
    if row.get('attempt'):
        label += f" {row['attempt']}"
    repair = row.get('repair') or {}
    result = (row.get('judgement') or {}).get('results') or []
    opinion = next((value for value in result if isinstance(value, dict)), {})
    code = row.get('quality_status') or row.get('reason') or row.get('error_type')
    parts = ['候选通过复核' if row.get('ok') is True else '候选未通过或未完成复核']
    if code and code != 'PASS':
        parts.append(QUALITY_REASONS.get(code, code))
    if opinion.get('reason'):
        parts.append(opinion['reason'])
    checks = opinion.get('checks') or {}
    parts.extend(f'{label} {"通过" if checks[key] else "未通过"}' for key, label in QUALITY_CHECKS.items()
                 if type(checks.get(key)) is bool)
    notes = '<br>'.join(escape(part) for part in parts)
    return (f'<figure><figcaption>{escape(label)}</figcaption>'
            f'{_preview(directory, repair.get("output_path"), label, include_attachments)}'
            f'<p><strong>候选复核</strong><br>{notes}</p></figure>')


def _image_evidence(directory, include_attachments):
    inventory = _read_evidence(directory, 'full_inventory.json')
    judgements = _read_evidence(directory, 'full_ai_judgements.json')
    quality = _read_evidence(directory, 'v2_quality.json')
    from .global_styles import publication_results
    published = publication_results(quality.get('watermark_results', {}),
                                    _read_evidence(directory, 'independent_verification.json'))
    locations = defaultdict(list)
    attempts = defaultdict(list)
    for row in inventory.get('occurrences', []):
        locations[row.get('sha256') or ('missing', row.get('id'))].append(_location(row))
    for row in quality.get('items', []):
        if row.get('attempt') or row.get('route') == 'global_styles':
            attempts[row.get('source_sha256')].append(row)
    for digest, labels in locations.items():
        source = inventory.get('contents', {}).get(digest, {})
        judgment = judgements.get(digest, {})
        staged = (judgment.get('staged_evidence') or {}).get('result') or {}
        opinion = staged.get('reason') or (judgment.get('observation') or {}).get('reason')
        decision = staged.get('decision') or judgment.get('decision')
        summary = IMAGE_DECISIONS.get(decision, decision or '无审核结论')
        note = f'{escape(summary)}<br>{escape(opinion)}' if opinion else escape(summary)
        watermark = quality.get('watermark_results', {}).get(digest)
        if watermark:
            labels_by_status = {
                'NO_KNOWN_WATERMARK_MATCH': '未命中已知水印',
                'OVERLAY_REVIEW_REQUIRED': '有水印待人工确认',
                'REMOVED': '已去除',
                'MATCHED_NOT_REMOVED': '命中但未去除',
                'PARTIALLY_REMOVED': '部分位置已去除',
                'MATCH_FAILED': '样式匹配失败',
            }
            status = labels_by_status.get(watermark['status'], watermark['status'])
            positions = watermark['positions']
            count = sum(p['status'] == 'REMOVED' for p in positions)
            detail = f'（命中 {len(positions)} 处，已去除 {count} 处）' if positions else ''
            overlay_labels = {
                'UNCONFIRMED_WATERMARK': '发现未确认的卖家水印',
                'OVERLAY_DETECTION_UNCERTAIN': '整图水印判断需人工复核',
            }
            overlay_notes = '<br>'.join(escape(overlay_labels.get(code,code))
                                        for code in watermark.get('overlay_review_reasons',[]))
            if overlay_notes:
                detail += '<br>'+overlay_notes
            actual = {'CANDIDATE_VERIFIED': '已回读修复图', 'ORIGINAL_VERIFIED': '已回读原图',
                      'MIXED': '不同位置分别使用原图和修复图', 'UNVERIFIED': '尚未确认'}[published[digest]]
            note += f'<br><strong>候选处理结果</strong><br>{escape(status)}{detail}<br>商品用图：{actual}'
        position = '、'.join(dict.fromkeys(labels))
        original = (f'<figure><figcaption>原图</figcaption>{_preview(directory, source.get("file"), position, include_attachments)}'
                    f'<p><strong>DeepSeek 初审</strong><br>{note}</p></figure>')
        candidates = ''.join(_attempt(directory, row, include_attachments) for row in attempts[digest])
        yield f'<article><h3>{escape(position)}</h3><div class="comparison">{original}{candidates}</div></article>'


def render_gallery(entries, updated_at, *, title='图片审核待复核清单',
                   intro='显示最近一次扫描时仍在待编辑、且有未通过审核项目的商品。',
                   empty='暂无待复核商品。', include_attachments=True, watermark_review=None):
    sections = []
    for pid, status, reason, directory in entries:
        evidence = ''.join(_image_evidence(directory, include_attachments)) if directory else ''
        sections.append(f'<section><h2>商品 {escape(pid)}</h2><p>{escape(status)} · {escape(reason)}</p>'
                        f'{evidence or "<p>此任务没有可展示的图片证据。</p>"}</section>')
    body = ''.join(sections) or f'<p>{escape(empty)}</p>'
    watermark_link = (f'<p><a href="{escape(watermark_review)}">打开水印审核工作台</a></p>'
                      if watermark_review else '')
    return f'''<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title>
<style>
body {{ background:#f5f6f8; color:#20272e; margin:0; font:16px/1.55 system-ui,sans-serif; }}
main {{ max-width:1320px; margin:auto; padding:24px; }}
h1,h2,h3 {{ line-height:1.25; margin:0 0 .5rem; }}
section, article {{ margin-top:22px; }} article {{ border:1px solid #d9dfe4; border-radius:10px; background:white; padding:16px; }}
.comparison {{ display:grid; grid-auto-columns:minmax(230px,1fr); grid-auto-flow:column; gap:14px; overflow-x:auto; }}
figure {{ margin:0; min-width:0; }} figcaption {{ font-weight:650; margin-bottom:8px; }}
img,.missing {{ width:100%; height:clamp(210px,34vw,400px); background:#f0f2f4; object-fit:contain; border-radius:6px; }}
.missing {{ display:grid; place-items:center; color:#4e5762; }} p {{ overflow-wrap:anywhere; }} a {{ color:#1759a3; }}
</style>
<main><h1>{escape(title)}</h1><p>更新时间 {escape(updated_at)}（北京时间） · 共 {len(entries)} 件</p><p>{escape(intro)}</p>{watermark_link}{body}</main>
</html>'''
