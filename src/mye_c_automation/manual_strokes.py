"""Pixel-accurate brush annotations for already approved watermark positions."""
import base64
import json
from io import BytesIO
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from .account_coordination import account_lock
from .job_manager import atomic_json
from .watermark_review_crop import find_originals

MAX_PIXELS = 2_000_000


def crop(image, bbox):
    bounds = tuple(round(n*v) for n,v in zip(image.size*2, bbox))
    return image.crop(bounds).convert('RGB')


def read_mask(bits, size):
    w, h = size
    if w <= 0 or h <= 0 or w*h > MAX_PIXELS or not isinstance(bits, str):
        raise ValueError('笔画图尺寸无效')
    data = base64.b64decode(bits, validate=True)
    if len(data) != (w*h+7)//8:
        raise ValueError('笔画图与原图裁片尺寸不同')
    pixels = np.unpackbits(np.frombuffer(data, np.uint8), bitorder='little')
    if pixels[w*h:].any():
        raise ValueError('无效笔画数据')
    mask = pixels[:w*h].reshape(h,w)
    if not mask.any() or mask.all():
        raise ValueError('请涂出水印笔画并保留背景')
    return mask


def active_row(root, key):
    from .global_styles import inventory
    for row in inventory(root):
        if row['id'] == key and row['status'] == 'active':
            return row
    raise ValueError('请先确认该水印样式')


def original_tile(root, row):
    source = find_originals(root, {row['source']}).get(row['source'])
    if source is None:
        raise ValueError('找不到已核对的原图')
    with Image.open(source) as image:
        tile = crop(image, row['bbox'])
    if tile.width*tile.height > MAX_PIXELS:
        raise ValueError('请缩小到水印所在区域')
    return tile


def thumbnail_bytes(root, row):
    tile = original_tile(root, row)
    stream = BytesIO()
    tile.save(stream, format='PNG')
    return stream.getvalue()


def save(root, key, expected, bits):
    from .global_styles import approval_version, read, revision
    with account_lock(root, directory=root/'.locks'):
        row = active_row(root, key)
        if revision([row]) != expected:
            raise ValueError('这处样式已更新，请刷新后再标注')
        previous = row.get('approval_version')
        size = original_tile(root, row).size
        mask = read_mask(bits, size)
        decisions = root/'global-style-decisions.json'
        records = read(decisions, {})
        row['manual_strokes'] = dict(size=list(size), bits=bits)
        row['approval_version'] = approval_version(row)
        records[key] = row
        if row['approval_version']!=previous:
            from .watermark_events import prepare
            prepare(root,[row])
        atomic_json(decisions, records)
    if row['approval_version']!=previous:
        from .watermark_events import approved
        approved(root,[row])
    return int(mask.sum())


def render(row, token, version, *, draft=False):
    form = dict(key=row['id'], sample=row['sample'], label=row['label'], bbox=row['bbox'], draft=draft,
                version=version, bits=row.get('manual_strokes', {}).get('bits'), token=token)
    page = Path(__file__).with_name('assets')/'global-stroke-editor.html'
    return page.read_text(encoding='utf-8').replace('__FORM__', json.dumps(form).replace('<', r'\u003c'))


def repair(rgb, mark, *, retry=False):
    from .global_styles import digest
    ref = mark['reference']
    if digest(ref['path']) != ref['source']:
        raise ValueError('STYLE_REFERENCE_CHANGED')
    with Image.open(ref['path']) as image:
        tile = crop(image, ref['bbox'])
    annotation = ref['manual_strokes']
    if list(tile.size) != annotation['size']:
        raise ValueError('MANUAL_STROKE_GEOMETRY_CHANGED')
    ink = read_mask(annotation['bits'], tile.size)
    h,w = rgb.shape[:2]
    l,t,r,b = [round(n*v) for n,v in zip((w,h,w,h),mark['bbox'])]
    if not (0 <= l < r <= w and 0 <= t < b <= h):
        raise ValueError('MANUAL_STROKE_GEOMETRY_CHANGED')
    size = (r-l,b-t)
    target = rgb[t:b,l:r]
    template = cv2.resize(np.asarray(tile), size)
    ink = cv2.resize(ink, size, interpolation=cv2.INTER_NEAREST).astype(bool)
    # A geometric match alone cannot establish that these painted pixels still belong to the stamp.
    delta = np.abs(template.astype(np.int16) - target.astype(np.int16))
    if not ink.any() or delta.mean() > 16 or np.quantile(delta.max(axis=2)[ink], .8) > 44:
        raise ValueError('MANUAL_STROKES_NOT_ALIGNED')
    mask = np.zeros((h,w), np.uint8)
    mask[t:b,l:r] = ink.astype(np.uint8)*255
    painted = cv2.inpaint(rgb, mask, 5 if retry else 3,
                          cv2.INPAINT_NS if retry else cv2.INPAINT_TELEA)
    return mask, painted
