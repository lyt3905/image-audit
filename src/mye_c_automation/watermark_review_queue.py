"""Collect provisional watermark styles from audit evidence for human review."""
import hashlib
import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw

from mye_c_automation.account_coordination import account_lock
from mye_c_automation.ai_judge.image_action_decision import region
from mye_c_automation.candidate_quality import sha256
from mye_c_automation.job_manager import atomic_json
from mye_c_automation.watermark_library import _overlaps, _registry, _sample, library_root
from mye_c_automation.watermark_review_crop import save_original


def _signature(image,*,spatial=False):
    rgb=np.asarray(image.convert('RGB').resize((80,32),Image.Resampling.BILINEAR),dtype=np.float32)
    centered=rgb-(rgb.mean(axis=(0,1)) if spatial else rgb.mean())
    norm=np.linalg.norm(centered)
    return image.width/image.height,rgb,centered/max(norm,1)


def _same_style(first,second):
    return (abs(first[0]/second[0]-1)<.12 and
            float(np.sum(first[2]*second[2]))>=.974 and
            float(np.mean(np.abs(first[1]-second[1])))<=12)


def _thumbnail(source,points,destination):
    preview=source.copy()
    preview.thumbnail((720,720))
    x,y=preview.size
    draw=ImageDraw.Draw(preview)
    coordinates=[(round(u*x),round(v*y)) for u,v in points]
    draw.polygon(coordinates,outline='#ff5c20',width=3)
    preview.save(destination,quality=86)


def collect_candidates(images,directory=None):
    """Queue one representative per labeled design and suppress near-duplicates."""
    root=library_root(directory)
    images=list(images)
    if not images:
        return dict(added=0,pending=sum(row['status']=='PENDING' for row in _registry(root)['items'].values()),
                    unqueued=[])
    added=0;refreshed=0;unqueued=[];new_rows=[]
    pending_style_ids=set()
    official_exemptions=[]
    with account_lock(root,directory=root/'.locks'):
        registry=_registry(root)
        items=registry['items']
        existing_positions={(r['source_sha256'],tuple(r['bbox']),r.get('source_store','')):r['id']
                            for r in items.values() if r['id'].startswith('found-')}
        representatives=[]
        official_samples=[]
        official_positions={}
        owners={item.get('source_store','') for item in images}
        for row in items.values():
            if row.get('official_keep'):
                if (row['status']=='APPROVED' and row.get('action')=='KEEP' and row.get('reviewer')
                        and row.get('approved_sha256')==row['sample_sha256']
                        and not row.get('replacement_id') and not row.get('needs_box')):
                    try:
                        with Image.open(_sample(root,row)) as image:
                            official_positions[(row['source_sha256'],tuple(row['bbox']))]=row['id']
                            if row.get('match_scope')!='SOURCE_ONLY':
                                official_samples.append((row['id'],_signature(image,spatial=True)))
                    except (OSError,ValueError):
                        continue
                continue
            if row.get('source_store','') not in owners or row.get('match_scope')=='SOURCE_ONLY' or row['status']=='PENDING':
                continue
            try:
                with Image.open(_sample(root,row)) as image:
                    representatives.append((row.get('source_store',''),row['content_type'],_signature(image)))
            except (OSError,ValueError):
                continue
        folder=root/'samples'
        folder.mkdir(parents=True,exist_ok=True)
        for item in images:
            source=Path(item['source'])
            try:
                digest=sha256(source)
                if item.get('sha256',digest)!=digest:
                    raise ValueError('WATERMARK_DISCOVERY_SOURCE_CHANGED')
                with Image.open(source) as image:
                    original=image.convert('RGB')
            except (OSError,ValueError):
                unqueued.append(dict(pid=item.get('pid'),reason='原图无法校验'))
                continue
            width,height=original.size
            groups=set()
            for index,mark in enumerate(item['marks']):
                if mark.get('action') not in {'REMOVE_TEXT','REVIEW'} or str(mark.get('watermark_id','')).startswith('LIBRARY_'):
                    continue
                group=mark.get('group_id') or str(index)
                if group in groups:
                    continue
                try:
                    points=region(mark)
                    xs,ys=zip(*points)
                except ValueError:
                    points=[]
                box=None
                if points:
                    bbox=[min(xs),min(ys),max(xs),max(ys)]
                    box=[round(v*n) for v,n in zip(bbox,(width,height,width,height))]
                needs_box=not box or box[2]<=box[0] or box[3]<=box[1]
                if needs_box:
                    bbox=[0,0,1,1]
                    box=[0,0,width,height]
                    points=[[0,0],[1,0],[1,1],[0,1]]
                elif any(_overlaps(mark,hit) for hit in item.get('matches',[])):
                    continue
                crop=original.crop(box)
                if needs_box:
                    crop.thumbnail((480,480))
                source_only=(needs_box or crop.width<22 or crop.height<8 or crop.width*crop.height>.20*width*height
                             or np.asarray(crop.convert('L')).std()<10)
                store=item.get('source_store','')
                if not needs_box:
                    exempt=official_positions.get((digest,tuple(bbox)))
                    if not exempt and official_samples and not source_only:
                        signature=_signature(crop,spatial=True)
                        exempt=next((key for key,known in official_samples if _same_style(signature,known)),None)
                    if exempt:
                        official_exemptions.append(dict(sample_id=exempt,source_sha256=digest,bbox=bbox))
                        continue
                groups.add(group)
                content_type=mark.get('content_type','TEXT_AND_GRAPHIC')
                if content_type not in {'TEXT','GRAPHIC','LOGO','TEXT_AND_GRAPHIC'}:
                    content_type='TEXT_AND_GRAPHIC'
                signature=_signature(crop)
                identifier='found-'+hashlib.sha256((digest+str(box)+store).encode()).hexdigest()[:20]
                identifier=existing_positions.get((digest,tuple(bbox),store),identifier)
                if needs_box:
                    identifier='unlocated-'+hashlib.sha256(f"{digest}/{item.get('pid')}".encode()).hexdigest()[:20]
                outline=([[min(1,max(0,(u-bbox[0])/(bbox[2]-bbox[0]))),
                           min(1,max(0,(v-bbox[1])/(bbox[3]-bbox[1])))] for u,v in points]
                         if 'polygon' in mark and not needs_box else None)
                if identifier in items:
                    if items[identifier]['status']=='PENDING':
                        pending_style_ids.add(identifier)
                        if outline and not items[identifier].get('outline'):
                            items[identifier]['outline']=outline
                            _thumbnail(original,points,root/items[identifier]['context'])
                            refreshed+=1
                    continue
                if not source_only and any(owner==store and kind==content_type and _same_style(signature,known)
                                           for owner,kind,known in representatives):
                    continue
                try:
                    save_original(root,source,digest)
                except (OSError,ValueError):
                    unqueued.append(dict(pid=item.get('pid'),reason='原图无法保留'))
                    continue
                path=folder/(identifier+'.png')
                crop.save(path)
                context=folder/(identifier+'-context.jpg')
                _thumbnail(original,points,context)
                pid=item.get('pid')
                items[identifier]=dict(id=identifier,label=f'商品 {pid} · 新发现样式' if pid else '新发现样式',
                    source_store=store,content_type=content_type,status='PENDING',sample=path.relative_to(root).as_posix(),
                    sample_sha256=sha256(path),source_sha256=digest,bbox=bbox,reference_size=[width,height],
                    context=context.relative_to(root).as_posix(),origin=dict(pid=pid,decision=mark['action']))
                if needs_box:
                    items[identifier]['needs_box']=True
                if outline:
                    items[identifier]['outline']=outline
                if source_only:
                    items[identifier]['match_scope']='SOURCE_ONLY'
                new_rows.append(dict(id=identifier,source_store=store))
                pending_style_ids.add(identifier)
                added+=1
        if added or refreshed:
            atomic_json(root/'registry.json',registry)
        pending=sum(row['status']=='PENDING' for row in items.values())
    return dict(added=added,refreshed=refreshed,pending=pending,unqueued=unqueued,
                **(dict(official_exemptions=official_exemptions) if official_exemptions else {}),
                pending_style_ids=sorted(pending_style_ids),**(dict(new_styles=new_rows) if new_rows else {}))


def collect_history(data,directory=None):
    """Read historical watermark-residue deferrals without modifying their jobs."""
    from mye_c_automation.ai_judge.staged_vision import effective
    from mye_c_automation.watermark_library import load_library,match

    approved=load_library(directory)
    candidates={}
    for path in Path(data).rglob('v2_quality.json'):
        folder=path.parent
        try:
            read=lambda name:json.loads((folder/name).read_bytes())
            attempts=read('v2_quality.json')['items'];job=read('job.json')
            if job.get('model_budget',{}).get('usage_source')=='FAKE_TRANSPORT':
                continue
            pending={row.get('source',{}).get('original_sha256') or row.get('source',{}).get('sha256')
                     for row in read('auto_decisions.json')['items'] if row['decision']=='DEFERRED'
                     and 'V2_QUALITY_REJECTED' in row.get('reason_codes',[])}
            inventory=read('full_inventory.json')['contents']
            results=read('full_ai_judgements.json')
        except (OSError,ValueError,KeyError,TypeError):
            continue
        for row in attempts:
            digest=row.get('source_sha256')
            if row.get('quality_status')!='FAIL_WATERMARK_REMAINS' or digest not in pending:
                continue
            if digest not in inventory or not Path(inventory[digest]['file']).is_file():
                continue
            date=job['created_at']
            if digest in candidates and candidates[digest]['date']>=date:
                continue
            try:
                observation=effective(folder,digest,results[digest])
            except (OSError,ValueError,KeyError,TypeError):
                observation=None
            observation=observation or {}
            marks=observation.get('watermarks') or row.get('repair',{}).get('execution_observation',{}).get('watermarks',[])
            if marks:
                candidates[digest]=dict(sha256=digest,source=inventory[digest]['file'],
                    marks=marks,pid=job['pid'],date=date)
    for item in candidates.values():
        try:
            item['matches']=match(item['source'],approved)
        except (OSError,ValueError,cv2.error):
            item['matches']=[]
    return dict(historical_images=len(candidates),**collect_candidates(candidates.values(),directory))


def review_entry(directory=None):
    from .watermark_review_web import PORT
    from .global_styles import read
    from uuid import uuid4

    root=library_root(directory)
    path=root/'review.html'
    with account_lock(root,directory=root/'.locks'):
        port=read(root/'immediate'/'listener.json',{}).get('port',PORT)
        if type(port) is not int or not 1<=port<=65535:port=PORT
        url=f'http://127.0.0.1:{port}/watermarks'
        contents=(f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>水印审核工作台</title>'
                  f'<h1>水印审核工作台</h1><p><a href="{url}">打开发现与确认工作台</a></p>'
                  f'<p>如果页面无法打开，请双击「水印标注与复测.cmd」启动。</p></html>').encode('utf-8')
        if not path.is_file() or path.stat().st_size!=len(contents) or path.read_bytes()!=contents:
            temporary=path.with_name(f'{path.name}.{uuid4().hex}.tmp')
            temporary.write_bytes(contents)
            temporary.replace(path)
    return path,url


def publish_queue(report,directory=None):
    root=library_root(directory)
    if report['pending'] or (root/'review.html').exists():
        path,url=review_entry(root)
        report.update(review_table=str(path),review_url=url,
                      pending=sum(row['status']=='PENDING' for row in _registry(root)['items'].values()))
    return report


def reconcile_sources(root, evidence):
    """Bind pending samples to a named supplier only when both product and bytes match."""
    from .global_styles import source_store_name
    owners={}
    for pid,sha,name in evidence:
        owner=source_store_name({'sourceStoreName':name})
        if pid and owner:
            owners.setdefault((pid,sha),set()).add(owner)
    if not owners:
        return []
    root=library_root(root)
    with account_lock(root,directory=root/'.locks'):
        registry=_registry(root)
        decisions=root/'global-style-decisions.json'
        approved=json.loads(decisions.read_bytes()) if decisions.is_file() else {}
        changed=[]
        for row in registry['items'].values():
            saved=approved.get(row['id'],{})
            if saved.get('stamp')==row['sample_sha256'] and saved.get('status') in ('active','rejected'):
                continue
            if row['status']!='PENDING' or row.get('source_store') or row.get('replacement_id'):
                continue
            key=((row.get('origin') or {}).get('pid'),row['source_sha256'])
            found=owners.get(key,set())
            if len(found)==1:
                row['source_store']=next(iter(found))
                row['source_store_evidence']={'pid':key[0],'sha256':key[1],'type':'product_metadata'}
                changed.append(row['id'])
        if changed:
            atomic_json(root/'registry.json',registry)
    return changed


def collect_job(inventory,entries,pid,directory=None,*,source_store=''):
    refreshed=reconcile_sources(directory,((pid,sha,source_store) for sha in inventory['contents'])) if source_store else []
    images=[]
    for digest,entry in entries.items():
        marks=list(entry.get('regional_decisions') or [])
        scan=entry.get('overlay_scan') or {}
        if (scan.get('status') in ('PRESENT','UNCERTAIN') and not scan.get('regions')
                and entry.get('overlay_review_reason') in ('UNCONFIRMED_WATERMARK','OVERLAY_DETECTION_UNCERTAIN')):
            marks.append(dict(action='REVIEW',group_id='UNLOCATED'))
        if not marks:
            continue
        matches=[] if 'overlay_scan' in entry else entry.get('approved_matches',[])
        images.append(dict(sha256=digest,source=inventory['contents'][digest]['file'],pid=pid,
                           source_store=entry.get('source_store') or source_store,marks=marks,matches=matches))
    report=collect_candidates(images,directory)
    if refreshed:
        report['verified_sources']=refreshed
    return publish_queue(report,directory)
