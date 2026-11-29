"""Durable, read-only discovery on original or locally processed final images."""
from contextlib import closing,ExitStack
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from .account_coordination import account_lock
from .job_manager import JobManager, atomic_json
from .paths import config_root
from .watermark_library import library_root


def needs_discovery(job):
    return (job.get('watermark_routing')=='source_store_v1' and 'watermark_store' in job
            and not any(r.get('status','active')=='active' for r in job['global_style_rules']))


def fingerprint(values):
    return hashlib.sha256(json.dumps(values,sort_keys=True).encode()).hexdigest()


def queue_directory(jobs,config_directory=None):
    scope=fingerprint([str(config_root(config_directory)),str(library_root())])
    return Path(jobs).resolve()/'watermark-discovery'/scope


def task_identity(job,inventory,final_images):
    missing=[r['id'] for r in inventory['occurrences'] if not r['sha256']]
    identity=[job['account_fingerprint'],job['shop_id'],job['pid'],job['watermark_store'],
              job.get('model_config'),sorted(inventory['contents']),missing]
    if final_images:
        approved=[rule for rule in job['global_style_rules'] if rule.get('status','active') in ('active','keep')]
        identity.extend(['final-images/v1',approved,
                         [(r['id'],r['sha256']) for r in inventory['occurrences']]])
    return fingerprint(identity),missing


def enqueue(directory,job,inventory,*,final_images=False):
    folder=queue_directory(directory.parent)
    folder.mkdir(parents=True,exist_ok=True)
    identity,missing=task_identity(job,inventory,final_images)
    result=folder/(identity+'.json')
    with closing(sqlite3.connect(folder/'queue.sqlite',timeout=30)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, directory TEXT, library TEXT, done INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0)')
        new=db.execute('INSERT OR IGNORE INTO tasks(id,directory,library) VALUES(?,?,?)',
                       (identity,str(directory),str(library_root()))).rowcount
        if new:
            atomic_json(result,dict(status='QUEUED',unique_images=len(inventory['contents']),missing=missing))
    wake(folder)
    return dict(queue=str(folder),result=str(result),unique_images=len(inventory['contents']),
                missing_references=missing,reason='FINAL_IMAGES' if final_images else
                ('NO_APPROVED_STYLE' if job['watermark_store'] else 'UNKNOWN_STORE'))


def queue_published_changes(directory,job,parent_directory,reader):
    """Queue only newly published bytes proven by independent post-save readback.

    Result failures concern the optional review only; the caller's verified
    product-save result is independent. Parent and initial audit files are immutable.
    """
    from io import BytesIO
    from PIL import Image
    from .full_product_audit import build_inventory

    directory=Path(directory).resolve()
    parent=Path(parent_directory).resolve()
    read=lambda path:json.loads(path.read_bytes())
    try:
        if (directory==parent or directory.parent!=parent.parent or reader.current_shop()!=job['shop_id']
                or reader.account_fingerprint()!=job['account_fingerprint']):
            raise ValueError('PUBLISHED_REVIEW_SCOPE_CHANGED')
        proof=read(directory/'independent_verification.json')
        evidence=Path(proof['evidence_directory']).resolve()
        snapshot=evidence/'independent_after.json'
        if (not proof['ok'] or evidence.parent!=directory or
                hashlib.sha256(snapshot.read_bytes()).hexdigest()!=proof['independent_snapshot_sha256']):
            raise ValueError('PUBLISHED_READBACK_UNVERIFIED')
        product=read(snapshot)
        if product['id']!=job['pid']:
            raise ValueError('PUBLISHED_PRODUCT_CHANGED')
        verified={}
        for row in proof['image_readback']:
            digest=row['observed_sha256']
            if (not row['ok'] or row['expected_sha256']!=digest or
                    verified.setdefault(row['url'],digest)!=digest):
                raise ValueError('PUBLISHED_BYTES_UNVERIFIED')
        prior=read(parent/'final_inventory.json')['contents']
        originals=read(directory/'full_inventory.json')['contents']
        contents={}
        occurrences=[]
        for row in build_inventory(product,[],include_description=True)['occurrences']:
            url=row['url']
            if not url:
                continue
            data=None
            digest=verified.get(url)
            if not digest:
                # Some older content verifications skipped unchanged description
                # nodes. Read their actual bytes before concluding they're known.
                data=reader.fetch_image(url)
                digest=hashlib.sha256(data).hexdigest()
                verified[url]=digest
            if digest in prior:
                continue
            if digest not in contents:
                local=originals.get(digest,{}).get('file')
                if local and Path(local).is_file():
                    archive=Path(local).read_bytes()
                    if hashlib.sha256(archive).hexdigest()==digest:
                        data=archive
                if data is None:
                    data=reader.fetch_image(url)
                if hashlib.sha256(data).hexdigest()!=digest:
                    raise ValueError('PUBLISHED_IMAGE_CHANGED_SINCE_READBACK')
                with Image.open(BytesIO(data)) as image:
                    image.load()
                    width,height=image.size
                folder=directory/'published_images'
                folder.mkdir(exist_ok=True)
                path=folder/digest
                if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=digest:
                    from uuid import uuid4
                    temporary=path.with_suffix('.'+uuid4().hex+'.tmp')
                    temporary.write_bytes(data)
                    temporary.replace(path)
                contents[digest]=dict(sha256=digest,file=str(path),width=width,height=height)
            occurrences.append(dict(row,sha256=digest,source_status='VERIFIED_BYTES'))
        if not contents:
            return dict(status='UNCHANGED',changed_images=0)
        inventory=dict(contents=contents,occurrences=occurrences)
        manifest=parent/'local_watermarks.json'
        originals=read(manifest)['images'] if manifest.is_file() else {}
        images={sha:dict(final_sha256=sha,matches=originals.get(sha,{}).get('matches',[])) for sha in contents}
        atomic_json(directory/'published_watermarks.json',dict(images=images))
        atomic_json(directory/'published_inventory.json',inventory)
        ticket=enqueue(directory,job,inventory,final_images=True)
        return dict(status='QUEUED',changed_images=len(contents),ticket=ticket)
    except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,RuntimeError) as exc:
        return dict(status='FAILED',error=type(exc).__name__+': '+str(exc))


def wake(folder,config_directory=None):
    """Start at most one active reviewer for this data/config/library scope."""
    if not (folder/'queue.sqlite').is_file():
        return
    with closing(sqlite3.connect(folder/'queue.sqlite',timeout=30)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone():
            return
        if not db.execute('SELECT 1 FROM tasks WHERE done=0 LIMIT 1').fetchone():
            return
    try:
        with account_lock('discovery',directory=folder,timeout=0):
            pass
    except TimeoutError:
        return
    with (folder/'worker.log').open('ab') as log:
        try:
            subprocess.Popen([sys.executable,'-B','-m','mye_c_automation.watermark_discovery',str(folder)],
                             stdin=subprocess.DEVNULL,stdout=log,stderr=log,
                             env=dict(os.environ,MYEC_CONFIG_DIR=str(config_root(config_directory))),
                             creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        except OSError as exc:
            log.write(f'Worker launch failed: {exc}\n'.encode())


def final_items(inventory):
    pools={}
    for row in inventory['occurrences']:
        pools.setdefault(row['sha256'],row.get('pool','sku'))
    return [dict(id='IMG_'+sha,task_type='image_action_decision',sha256=sha,local=content['file'],
                 dimensions=[content['width'],content['height']],evidence_ids=['SOURCE_'+sha],
                 image_type='DETAIL' if pools[sha]=='description' else pools[sha].upper(),
                 confirmed_style_review=True,whole_image_overlay_scan=True)
            for sha,content in inventory['contents'].items()]


def _same_ink_on_original(path,first,second):
    """Allow box jitter only on identical source pixels around an isolated mark on white."""
    import cv2
    import numpy as np
    from PIL import Image
    with Image.open(path) as photo:
        rgb=np.asarray(photo.convert('RGB'))
    height,width=rgb.shape[:2]
    boxes=[np.rint(np.asarray(box)*(width,height,width,height)).astype(int) for box in (first,second)]
    x,y=np.minimum(boxes[0][:2],boxes[1][:2])
    r,b=np.maximum(boxes[0][2:],boxes[1][2:])
    patch=rgb[y:b,x:r]
    if not patch.size or (patch.min(axis=2)>238).mean()<.45:
        return False
    ink=(patch.min(axis=2)<218)
    # A full canvas frame is not part of a corner logo. Ignore only solid
    # outer stripes running across nearly the *entire image*, never a local line.
    for axis,start,extent in ((0,y,height),(1,x,width)):
        for pos in range(ink.shape[axis]):
            coord=start+pos
            if min(coord,extent-1-coord)>=.018*extent:
                continue
            stripe=rgb[coord,:,:] if axis==0 else rgb[:,coord,:]
            median=np.median(stripe,axis=0)
            if ((stripe.min(axis=1)<218).mean()>=.99 and
                    (np.abs(stripe-median).max(axis=1)<=25).mean()>=.94):
                if axis==0:ink[pos,:]=False
                else:ink[:,pos]=False
    a,bounds=(np.zeros(ink.shape,dtype=bool) for _ in range(2))
    for mask,(l,t,right,bottom) in zip((a,bounds),boxes):
        mask[t-y:bottom-y,l-x:right-x]=True
    common=ink & a & bounds
    if common.sum()<24 or common.sum()<.84*max((ink&a).sum(),(ink&bounds).sum()):
        return False
    count,labels,stats,_=cv2.connectedComponentsWithStats((ink&a).astype('uint8'))
    # Even a small separate letter can distinguish a new design.
    return all((common & (labels==i)).sum()>=.65*stats[i,cv2.CC_STAT_AREA]
               for i in range(1,count) if stats[i,cv2.CC_STAT_AREA]>=4)


def confirmed_region(path,mark,hits):
    """Suppress only a tightly localized crop that visually matches the approved reference."""
    from PIL import Image
    from .watermark_review_queue import _same_style,_signature
    from .candidate_quality import sha256
    def crop_signature(file,box):
        with Image.open(file) as image:
            bounds=tuple(round(n*v) for n,v in zip(image.size*2,box))
            if bounds[2]<=bounds[0] or bounds[3]<=bounds[1]:
                raise ValueError('EMPTY_WATERMARK_CROP')
            return _signature(image.crop(bounds),spatial=True)

    a,b,c,d=mark['bbox']
    for hit in hits:
        reference=hit.get('reference')
        if not reference or hit.get('content_type')!=mark['content_type']:
            continue
        x,y,r,s=hit['bbox']
        overlap=max(0,min(c,r)-max(a,x))*max(0,min(d,s)-max(b,y))
        largest=max((c-a)*(d-b),(r-x)*(s-y))
        if overlap<.55*largest:
            continue
        try:
            if (hit['bbox']==reference['bbox'] and sha256(path)==reference['source']
                    and _same_ink_on_original(path,mark['bbox'],hit['bbox'])):
                return True
            if overlap>=.9*largest and sha256(reference['path'])==reference['source'] and _same_style(
                    crop_signature(path,mark['bbox']),crop_signature(reference['path'],reference['bbox'])):
                return True
        except (OSError,ValueError,KeyError):
            continue
    return False


def review(directory,library,*,expected_identity=None):
    """Run initial whole-image discovery on the exact pixels selected for review.

    This model pass finds potential new marks for the human queue. It does not
    approve a repair or authorize a product write. Requests and cache hits count
    this worker attempt only; saved, successful judgements survive retries.
    """
    from .ai_judge import JudgeClient
    from .ai_judge.client import safe_payload
    from .ai_judge.staged_vision import decide
    from .budget_manager import BudgetManager
    from .watermark_review_queue import collect_job

    read=lambda name:json.loads((directory/name).read_bytes())
    job=JobManager(directory.parent).load(directory.name)
    final_images=not needs_discovery(job)
    if final_images and (job.get('watermark_routing')!='source_store_v1' or not job.get('watermark_store')):
        raise ValueError('DISCOVERY_ROUTE_CHANGED')
    published=final_images and (directory/'published_inventory.json').is_file()
    inventory=read('published_inventory.json' if published else 'final_inventory.json' if final_images else 'full_inventory.json')
    if expected_identity and task_identity(job,inventory,final_images)[0]!=expected_identity:
        raise ValueError('DISCOVERY_INVENTORY_CHANGED')
    hits={}
    if final_images:
        items=final_items(inventory)
        for record in read('published_watermarks.json' if published else 'local_watermarks.json')['images'].values():
            hits.setdefault(record['final_sha256'],[]).extend(record.get('matches',[]))
        if hits.keys()!=inventory['contents'].keys():
            raise ValueError('FINAL_IMAGE_MANIFEST_MISMATCH')
    else:
        items=read('full_ai_queue.json')['items']
    context=safe_payload({},dict(read('audit_product.json'),pid=job['pid'],shop=job['shop_id']))['context']
    evidence=directory/('published_image_judgements.json' if published else
                        'final_image_judgements.json' if final_images else 'discovery_judgements.json')
    results=json.loads(evidence.read_bytes()) if evidence.is_file() else {}
    entries={}
    with closing(BudgetManager(job['budget'],directory/'budget.sqlite')) as budget:
        if 'model_budget' in job:
            budget.configure_model_budget(job['model_budget'],job['job_id'])
        judge=JudgeClient(budget,directory.parent/'shared_judge_cache',continue_model_errors=True,
                          **({'config':job['model_config']} if 'model_config' in job else {}))
        for item in items:
            sha=item['sha256']
            if hashlib.sha256(Path(item['local']).read_bytes()).hexdigest()!=sha:
                raise ValueError('DISCOVERY_FINAL_IMAGE_CHANGED' if final_images else 'DISCOVERY_ORIGINAL_CHANGED')
            if not results.get(sha,{}).get('observation'):
                results[sha]=decide(judge,item,context)
                atomic_json(evidence,results)
            scan=(results[sha].get('observation') or {}).get('overlay_scan')
            if not scan:
                continue
            marks=[dict(region,action='REVIEW',group_id=f'DISCOVERY_{i}') for i,region in enumerate(scan['regions'])
                   if not (hits.get(sha) and confirmed_region(item['local'],region,hits[sha]))]
            # collect_job queues the filtered marks. It also needs the original
            # scan to distinguish a fully accounted-for detection from an
            # unlocated one that still needs a reviewer.
            entries[sha]=dict(overlay_scan=scan,regional_decisions=marks,
                              overlay_review_reason='OVERLAY_DETECTION_UNCERTAIN' if scan['status']!='NONE' else None)
    queue=collect_job(inventory,entries,job['pid'],library,source_store=job['watermark_store'])
    missing=[r['id'] for r in inventory['occurrences'] if not r['sha256']]
    failed=sorted(set(inventory['contents'])-entries.keys())
    return dict(status='PARTIAL' if failed or missing or not items or queue.get('unqueued') else 'COMPLETED',
                reviewed=len(entries),unique_images=len(items),failed_images=failed,missing=missing,
                watermark_review=queue,evidence=str(evidence),input_stage=('PUBLISHED_IMAGES' if published else
                'FINAL_IMAGES' if final_images else 'ORIGINAL_IMAGES'),
                model_requests=judge.metrics['requests'],cache_hits=judge.metrics['cache_hits'])


def drain(folder):
    with closing(sqlite3.connect(folder/'queue.sqlite',timeout=30)) as db:
        pending='SELECT id,directory,library,attempts FROM tasks WHERE done=0 ORDER BY rowid LIMIT 1'
        # Recheck after releasing the lock so an enqueue during shutdown cannot lose its wakeup.
        while db.execute(pending).fetchone():
            with ExitStack() as stack:
                try:
                    stack.enter_context(account_lock('discovery',directory=folder,timeout=0))
                except TimeoutError:
                    return
                while row:=db.execute(pending).fetchone():
                    key,directory,library,attempts=row
                    with db:
                        db.execute('UPDATE tasks SET attempts=attempts+1 WHERE id=?',(key,))
                    try:
                        if attempts>=3:
                            raise RuntimeError('DISCOVERY_RETRY_LIMIT')
                        report=review(Path(directory),Path(library),expected_identity=key)
                    except Exception as exc:
                        report=dict(status='FAILED',reason=str(exc))
                    retry=attempts<2 and (report['status']=='FAILED' or bool(report.get('failed_images'))
                                          or bool(report.get('watermark_review',{}).get('unqueued')))
                    atomic_json(folder/(key+'.json'),dict(report,attempts=attempts+1,retrying=retry))
                    with db:
                        db.execute('UPDATE tasks SET done=? WHERE id=?',(int(not retry),key))


if __name__=='__main__':
    from .one_command import _runtime_environment
    queue=Path(sys.argv[1])
    with _runtime_environment(config_root(),queue.parents[2],require_model_key=False):
        drain(queue)
