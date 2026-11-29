"""Repeatable, local-product trials for a human-painted watermark reference."""
import base64
import binascii
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from PIL import Image

from .account_coordination import account_lock
from .global_styles import read, revision
from .job_manager import atomic_json
from .manual_strokes import active_row
from .watermark_library import _registry, _sample
from .watermark_review_crop import find_originals, source_path

MAX_IMAGE = 8 * 1024 * 1024
ASSETS = Path(__file__).with_name('assets')


def run_dir(root, run):
    if not isinstance(run, str) or not re.fullmatch('[a-f0-9]{64}', run):
        raise ValueError('无效复测编号')
    return root/'stroke-trials'/run


def read_run(root, run):
    return json.loads((run_dir(root, run)/'result.json').read_bytes())


def sample_pool(root, row):
    templates = {item['source_sha256'] for item in _registry(root)['items'].values()}
    entries = {}
    for path in sorted((root/'collections').glob('*.json')):
        collection = read(path, {})
        if collection.get('schema') != 'watermark-image-membership/v1':
            continue
        for sha, item in collection['images'].items():
            entry = entries.setdefault(sha, dict(pids=set(), positions=[]))
            entry['pids'].update(p for p in item['pids'] if type(p) is int and p > 0)
            entry['positions'].extend(item['positions'])
    excluded = set().union(*(item['pids'] for sha,item in entries.items() if sha in templates))
    selected = []
    used = excluded.copy()
    for sha, item in sorted(entries.items()):
        if sha in templates or not item['pids'] or item['pids'] & used:
            continue
        positions = [p for p in item['positions'] if p.get('store') == row['source_store']
                     and (p.get('reference') == row['id'] or p.get('style') == row['style'])]
        if positions and source_path(root,sha).is_file():
            selected.append(dict(pid=min(item['pids']),sha=sha,boxes=[p['bbox'] for p in positions if p.get('bbox')]))
            used.update(item['pids'])
        if len(selected) == 3:
            break
    return selected, templates, excluded, entries


def setup_page(root, row, token):
    cases, *_ = sample_pool(root, row)
    history = []
    for path in (root/'stroke-trials').glob('*/result.json'):
        report = read(path, {})
        if report.get('key') == row['id']:
            history.append(dict(run=path.parent.name,started=report['started'],status=report['status']))
    form = dict(key=row['id'], version=revision([row]), label=row['label'], token=token, cases=cases,
                eligible=bool(row.get('manual_strokes') and row.get('source_store') and not row['source_only']),
                history=sorted(history,key=lambda r:r['started'],reverse=True))
    return (ASSETS/'global-stroke-trial.html').read_text(encoding='utf-8').replace('__FORM__',json.dumps(form).replace('<',r'\u003c'))


def image_bytes(encoded):
    if not isinstance(encoded,str) or len(encoded) > (MAX_IMAGE+2)//3*4:
        raise ValueError('每张图最大 8 MiB')
    try:
        data = base64.b64decode(encoded,validate=True)
        with Image.open(BytesIO(data)) as image:
            if image.format not in ('PNG','JPEG','WEBP') or image.width * image.height > 16_000_000 or image.is_animated:
                raise ValueError('请选择 1600 万像素以内的静态 PNG、JPEG 或 WebP 原图')
            image.load()
    except (binascii.Error, OSError, Image.DecompressionBombError) as exc:
        raise ValueError('图片无法读取') from exc
    return data


def snapshot(root, target):
    target.mkdir()
    registry = _registry(root)
    atomic_json(target/'registry.json',registry)
    atomic_json(target/'global-style-decisions.json',read(root/'global-style-decisions.json',{}))
    files = set()
    sources = set()
    for item in registry['items'].values():
        if item['status'] in ('APPROVED','PENDING') and not item.get('replacement_id'):
            sample = _sample(root,item)
            files.add((sample, target/sample.relative_to(root.resolve())))
            sources.add(item['source_sha256'])
    for sha,path in find_originals(root,sources).items():
        files.add((path,source_path(target,sha)))
    for source,dest in files:
        dest.parent.mkdir(exist_ok=True, parents=True)
        try:
            os.link(source,dest)
        except OSError:
            shutil.copyfile(source,dest)


def start(root, key, version, requested):
    if not isinstance(requested,list) or not 2 <= len(requested) <= 3:
        raise ValueError('每次请选择两个或三个不同商品')
    base = root/'stroke-trials'
    base.mkdir(exist_ok=True)
    with account_lock(root,directory=root/'.locks'):
        row = active_row(root,key)
        if revision([row]) != version:
            raise ValueError('标注已变更，请刷新')
        if not row.get('manual_strokes') or not row.get('source_store') or row['source_only']:
            raise ValueError('请先保存笔画，并确认店铺和跨图使用范围')
        pool, templates, excluded, entries = sample_pool(root,row)
        known = {(r['pid'],r['sha']):r for r in pool}
        cases, inputs = [], {}
        for req in requested:
            pid = req['pid']
            if type(pid) is not int or not 1 <= pid <= 2**53-1 or pid in excluded:
                raise ValueError('请选择不同的非模板商品，并填写正确的商品编号')
            if 'data' in req:
                data = image_bytes(req['data'])
                sha = hashlib.sha256(data).hexdigest()
                info = entries.get(sha, {})
                if info.get('pids') and (pid not in info['pids'] or info['pids'] & excluded):
                    raise ValueError('商品编号与库内原图不符，或该商品已用于模板或复测')
                case = dict(pid=pid, sha=sha, source_store=row['source_store'], selection='operator',boxes=[])
            else:
                sha = req.get('sha')
                if (pid,sha) not in known:
                    raise ValueError('样本已变更，请重新选图')
                data = source_path(root,sha).read_bytes()
                if hashlib.sha256(data).hexdigest() != sha:
                    raise ValueError('原图指纹已变更')
                case = dict(known[pid,sha],source_store='',selection='collection')
            if sha in templates or sha in inputs:
                raise ValueError('模板原图或重复图片不能用于跨商品复测')
            excluded.update(entries.get(sha,{}).get('pids',set()) | {pid})
            inputs[sha] = data
            cases.append(case)
        cases.sort(key=lambda c: c['pid'])
        run = revision([key,version,cases])
        folder = run_dir(root,run)
        if not folder.exists():
            with TemporaryDirectory(dir=base) as tmp:
                staging = Path(tmp)/'run'
                staging.mkdir()
                snapshot(root, staging/'library')
                for sha,data in inputs.items():
                    (staging/sha).write_bytes(data)
                atomic_json(staging/'result.json',dict(key=key,version=version,run=run,label=row['label'],
                    started=datetime.now(timezone.utc).isoformat(timespec='seconds'),status='等待运行',cases=cases))
                staging.rename(folder)
    # A double click or restart may start another worker; the per-run OS lock admits only one.
    if read_run(root,run)['status'] != '已完成':
        launch(root,run)
    return run


def launch(root,run):
    folder = run_dir(root,run)
    with (folder/'worker.log').open('ab') as log:
        subprocess.Popen([sys.executable,'-B','-m','mye_c_automation.stroke_trials',str(root),run],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                         creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),start_new_session=os.name!='nt')


def preview(root,run,filename):
    folder = run_dir(root,run)
    if not re.fullmatch(r'[0-2]-(before|after)(-detail)?\.png', filename):
        raise ValueError('无效图片')
    return (folder/filename).read_bytes()


def result_page(root,run,*,offline=False):
    report = read_run(root,run)
    esc = lambda v: html.escape(str(v),quote=True)
    boxes = []
    for i,case in enumerate(report['cases']):
        result = case.get('result',{})
        text = result.get('outcome',case.get('error','等待处理'))
        figures = ''
        for name,label in [('before','原图'),('after','商品副本实际输出')]:
            filename = f'{i}-{name}.png'
            if (run_dir(root,run)/filename).is_file():
                url = filename if offline else f'/stroke-picture/{run}/{filename}'
                figures += f'<figure><figcaption>{label}</figcaption><a href="{url}"><img src="{url}" alt="{label}"></a></figure>'
        details = ''
        for name,label in [('before','水印原位置'),('after','回读图相同位置')]:
            filename = f'{i}-{name}-detail.png'
            if (run_dir(root,run)/filename).is_file():
                url = filename if offline else f'/stroke-picture/{run}/{filename}'
                details += f'<figure><figcaption>{label}</figcaption><img src="{url}" alt="{label}"></figure>'
        summary = ''
        if result:
            summary = (f"命中 {result['hits']} 处，盲读不可辨认 {result['blind']} 处，"
                       f"回读确认去除 {result['removed']} 处。模型请求 {result['requests']} 次，缓存命中 {result['cached']} 次。")
        if result.get('retryable'):
            text += '；模型请求出错，可从复测记录继续运行'
        note = esc(result.get('reason') or '') if result and not result['removed'] else ''
        boxes.append(f'<section><h2>商品 {case["pid"]}</h2><p>{esc(text)}</p><p>{summary} {note}</p><div>{figures}</div><div>{details}</div></section>')
    refresh = '<meta http-equiv="refresh" content="8">' if report['status'] in ('等待运行','运行中') else ''
    err = esc(report.get('error',''))
    back = '' if offline else f'<a href="/stroke-trial/{quote(report["key"],safe="")}">选图、恢复复测或查看历史</a>'
    return (f'<!doctype html><html lang="zh-CN"><meta charset="utf-8">{refresh}<title>笔画复测</title>'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><style>body{max-width:1100px;margin:auto;padding:20px;font:16px/1.6 system-ui;color:#16382e}'
            'section{border-top:1px solid #ccc}section div{display:flex;gap:10px}figure{margin:0;width:50%}img{max-width:100%}</style>'
            f'<main>{back}'
            f'<h1>{esc(report["label"])} · {esc(report["status"])}</h1><p>{err}</p>'+''.join(boxes)+'</main></html>')


def export_report(root,run):
    """Derive offline views from recorded product readbacks, without running a model."""
    report = read_run(root,run)
    folder = run_dir(root,run)
    for index,case in enumerate(report['cases']):
        boxes = case.get('boxes') or case.get('result',{}).get('boxes')
        if not boxes:
            continue
        for name in ('before','after'):
            original = folder/f'{index}-{name}.png'
            if original.is_file():
                with Image.open(original) as image:
                    bounds = tuple(round(v*n) for v,n in zip(boxes[0],image.size*2))
                    image.crop(bounds).save(folder/f'{index}-{name}-detail.png')
    page = folder/'对照.html'
    page.write_text(result_page(root,run,offline=True),encoding='utf-8')
    return page


if __name__ == '__main__':
    from .stroke_trial_worker import work
    work(Path(sys.argv[1]),sys.argv[2])
