"""Regenerate review crops using fingerprint-verified original images."""
import hashlib
import json
import re
from io import BytesIO
from pathlib import Path
from shutil import copyfile
from uuid import uuid4

import numpy as np
from PIL import Image

from mye_c_automation.ai_judge.image_action_decision import region
from mye_c_automation.candidate_quality import sha256
from mye_c_automation.paths import data_root


def source_path(root, digest):
    if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError('WATERMARK_SAMPLE_SOURCE_INVALID')
    return root / 'originals' / digest


def save_original(root, source, digest):
    destination = source_path(root, digest)
    if destination.is_file() and sha256(destination) == digest:
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f'{digest}.{uuid4().hex}.tmp')
    try:
        copyfile(source, temporary)
        if sha256(temporary) != digest:
            raise ValueError('WATERMARK_SAMPLE_SOURCE_CHANGED')
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def find_originals(root, digests):
    """Fall back to local audit inventories for samples created before archiving."""
    found = {}
    missing = set(digests)
    for digest in tuple(missing):
        source = source_path(root, digest)
        if source.is_file() and sha256(source) == digest:
            found[digest] = source
            missing.remove(digest)
    if not missing:
        return found
    for path in data_root().rglob('full_inventory.json'):
        try:
            contents = json.loads(path.read_bytes())['contents']
            for digest in missing.intersection(contents):
                source = Path(contents[digest]['file'])
                if source.is_file() and sha256(source) == digest:
                    found[digest] = source
                    missing.remove(digest)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not missing:
            break
    return found


def recrop(root, entry, source, bbox=None):
    from mye_c_automation.watermark_review_queue import _thumbnail

    original = save_original(root, source, entry['source_sha256'])
    with Image.open(original) as image:
        image = image.convert('RGB')
    width, height = image.size
    if bbox is None:
        left, top, right, bottom = entry['bbox']
        pad_x = max(6 / width, (right - left) * .18)
        pad_y = max(4 / height, (bottom - top) * .45)
        bbox = [max(0, left - pad_x), max(0, top - pad_y),
                min(1, right + pad_x), min(1, bottom + pad_y)]
    points = region({'bbox': bbox})
    coordinates = tuple(round(v * n) for v, n in zip(bbox, (width, height, width, height)))
    old_coordinates = tuple(round(v * n) for v, n in zip(entry['bbox'], (width, height, width, height)))
    crop = image.crop(coordinates)
    if crop.width < 2 or crop.height < 2 or coordinates == old_coordinates:
        raise ValueError('WATERMARK_RECROP_BOX_UNCHANGED')
    buffer = BytesIO()
    crop.save(buffer, format='PNG')
    encoded = buffer.getvalue()
    digest = hashlib.sha256(encoded).hexdigest()
    if digest == entry['sample_sha256']:
        raise ValueError('WATERMARK_RECROP_BOX_UNCHANGED')
    version = uuid4().hex
    identifier = 'recrop-' + version if entry['status'] == 'APPROVED' else entry['id']
    sample = root / 'samples' / f'{version}.png'
    context = root / 'samples' / f'{version}-context.jpg'
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_bytes(encoded)
    _thumbnail(image, points, context)
    result = {
        key: value for key, value in entry.items()
        if key not in {'needs_box','outline', 'match_scope', 'scope_reason', 'approved_sha256',
                       'approved_at', 'action', 'reviewer', 'replacement_id'}
    }
    label = entry['label']
    if not label.startswith('裁图复核'):
        label = '裁图复核 · ' + label
    result.update(id=identifier, label=label, status='PENDING', bbox=bbox,
                  reference_size=[width, height], sample=sample.relative_to(root).as_posix(),
                  context=context.relative_to(root).as_posix(), sample_sha256=digest, recropped=True)
    if entry['status'] == 'APPROVED':
        result.update(replaces=entry['id'], previous_review={
            key: entry[key] for key in ('id','action','sample_sha256','approved_at','reviewer')
        })
    if (crop.width < 22 or crop.height < 8 or crop.width * crop.height > .20 * width * height
            or np.asarray(crop.convert('L')).std() < 10):
        result['match_scope'] = 'SOURCE_ONLY'
    return result
