"""Conservative visual grouping of pending watermark samples."""
import json
import re
import unicodedata

import cv2
import numpy as np
from PIL import Image

from mye_c_automation.account_coordination import account_lock
from mye_c_automation.job_manager import atomic_json
from mye_c_automation.watermark_library import _registry, _sample, library_root


def _individual(row):
    return row.get('match_scope')=='SOURCE_ONLY' or row.get('recropped')


def partition(rows,compatible):
    """Complete-link clusters. A weak match cannot bridge two styles."""
    groups=[]
    for row in rows:
        if _individual(row):
            groups.append([row])
            continue
        possibilities=[group for group in groups if not _individual(group[0])
                       and all(compatible(row,other) for other in group)]
        if len(possibilities)==1:
            possibilities[0].append(row)
        else:
            groups.append([row])
    return groups


def _edge_map(image,size=(160,64)):
    gray=cv2.cvtColor(cv2.resize(image,size,interpolation=cv2.INTER_AREA),cv2.COLOR_RGB2GRAY)
    gray=cv2.GaussianBlur(gray,(3,3),0)
    return cv2.Canny(gray,35,95)>0


def _edge_overlap(first,second):
    if min(first.sum(),second.sum())<20:
        return 0
    kernel=np.ones((5,5),np.uint8)
    near_first=cv2.dilate(first.astype(np.uint8),kernel)>0
    near_second=cv2.dilate(second.astype(np.uint8),kernel)>0
    return min(float((first&near_second).sum()/first.sum()),float((second&near_first).sum()/second.sum()))


def _ocr_key(value):
    return re.sub(r'[^\w]+','',unicodedata.normalize('NFKC',value).casefold())


def _recognize(rgb,engine):
    h,w=rgb.shape[:2]
    scale=min(4,max(1,52/h),1000/max(w,h))
    photo=cv2.resize(rgb,None,fx=scale,fy=scale,interpolation=cv2.INTER_CUBIC)
    raw,_=engine(cv2.cvtColor(photo,cv2.COLOR_RGB2BGR),use_cls=False)
    lines=[]
    for polygon,text,confidence in raw or ():
        points=np.array(polygon,dtype=np.float64)/scale
        (x,y),(right,bottom)=points.min(axis=0),points.max(axis=0)
        lines.append(dict(key=_ocr_key(text),text=text,score=float(confidence),
                          box=[float(max(0,x)),float(max(0,y)),float(min(w,right)),float(min(h,bottom))]))
    return lines


def _engine():
    from mye_c_automation.ocr_runtime import create_ocr
    return create_ocr(intra_op_num_threads=2,inter_op_num_threads=1)


def group_samples(directory=None):
    root=library_root(directory)
    rows=[row for row in _registry(root)['items'].values() if row['status']=='PENDING']
    if not rows:
        return []
    # Verified visual groups are bound to the exact sample bytes. They may
    # supplement the automatic matcher, never change a review decision.
    pinned=[];used=set()
    try:
        evidence=json.loads((root/'review-group-evidence.json').read_text(encoding='utf-8'))
    except (OSError,ValueError):
        evidence={}
    if isinstance(evidence,dict) and evidence.get('schema')=='watermark-review-group-evidence/v1':
        by_id={row['id']:row for row in rows}
        for group in evidence['groups']:
            members=[]
            for sample_id,digest in group['samples'].items():
                row=by_id.get(sample_id)
                if (row and sample_id not in used and row['sample_sha256']==digest
                        and not _individual(row)):
                    members.append(dict(row,review_text=group['label']))
            if members:
                pinned.append(members)
                used.update(row['id'] for row in members)
    rows=[row for row in rows if row['id'] not in used]
    cache_path=root/'review-ocr-v1.json'
    try:
        cache=json.loads(cache_path.read_text(encoding='utf-8'))
    except (OSError,ValueError):
        cache={}
    updates={};features={};engine=None;ocr_available=True
    for row_index,row in enumerate(rows):
        if _individual(row):
            continue
        with Image.open(_sample(root,row)) as image:
            rgb=np.array(image.convert('RGB'))
        signature=row['sample_sha256']
        lines=cache.get(signature,updates.get(signature))
        if lines is None and ocr_available:
            try:
                if engine is None:
                    engine=_engine()
                lines=_recognize(rgb,engine)
                updates[signature]=lines
            except Exception:
                # OCR is evidence for grouping. Its absence cannot approve a match.
                ocr_available=False
        lines=lines or []
        key=''.join(line['key'] for line in lines)
        glyphs=None
        if not lines or min(line['score'] for line in lines)<.85 or len(key)<4:
            key=''
        if key:
            boxes=np.array([line['box'] for line in lines])
            l,t=map(round,boxes[:,:2].min(axis=0))
            r,b=map(round,boxes[:,2:].max(axis=0))
            if r-l>=8 and b-t>=5:
                glyphs=_edge_map(rgb[t:b,l:r],(160,32))
            else:
                key=''
        h,w=rgb.shape[:2]
        features[row['id']]=(key,glyphs,w/h,_edge_map(rgb),cv2.resize(rgb,(80,32)))
        if key:
            row=dict(row,review_text=' / '.join(line['text'] for line in lines))
        # Store a copy for presentation rather than changing live metadata.
        rows[row_index]=row
    if updates:
        with account_lock(root,directory=root/'.locks'):
            try:last=json.loads(cache_path.read_text(encoding='utf-8'))
            except (OSError,ValueError):last={}
            atomic_json(cache_path,dict(last,**updates))

    def compatible(a,b):
        ka,ga,ar,ea,pa=features[a['id']]
        kb,gb,br,eb,pb=features[b['id']]
        if ka and kb and ka!=kb:
            return False
        ratio=min(ar/br,br/ar)
        if ratio<.61:
            return False
        whole=_edge_overlap(ea,eb)
        if ratio>.82 and whole>=.90 and float(np.mean(np.abs(pa.astype(float)-pb)))<=20:
            return True
        if not ka or ka!=kb:
            return False
        if ka in {'instock','new','officialgenuine','genuineproduct','新品预定','现货','包邮'}:
            return False
        distinctive=len(ka)>=9 or sum('\u4e00'<=char<='\u9fff' for char in ka)>=4
        return (whole>=(.68 if distinctive else .87)
                and _edge_overlap(ga,gb)>=(.84 if distinctive else .88))

    return pinned+partition(rows,compatible)
