"""Global text-style approvals. Original registry decisions remain available to older jobs."""
import hashlib
import json
from pathlib import Path

from .account_coordination import account_lock
from .job_manager import atomic_json
from .watermark_library import _registry, _sample, library_root
from .watermark_review_crop import find_originals, save_original, source_path

_GCC_REFERENCE=Path(__file__).parent/'assets/global-gcc-diagonal-reference.png'
_GCC_STROKES=_GCC_REFERENCE.with_name('global-gcc-diagonal-strokes.png')
_GCC_STAMP='8858758816d90af07c1f5149754ea80713dfa3d04f29faaa07eda133dffb4462'


BLIND_PROTOCOL = 'store-blind-v1'
LEGACY_BLIND_PROTOCOL = 'gcc-blind-v1'
READING_TARGETS = ('red_text', 'text', 'horizontal', 'diagonal_down', 'diagonal_up', 'graphic', 'text_and_graphic')


# Only named styles with a hash-verified historical approval acquire an owner.
# Generic shipping and stock labels retain their original scope.
HISTORICAL_STORE_STYLES = {
    '222toy': ('222-diagonal', '222-purple'),
    '迷兔模玩': ('mitu-black', 'mitu-white', 'orange-mitu'),
    'say hi toys': ('say-upper', 'say-lower'),
    'tf transformers studio store': ('tf-pink',),
    'aliexpress dp robot store': ('dp-red', 'dp-white'),
    "mr. li's studio store": ('mr-pink', 'mr-tan'),
    'gk robot toy store': ('gk-yellow',),
    'tomeka tide office mall store': ('tomeka-store',),
    'gcc-model-store': ('gcc',),
}
_SEED_OWNERS = {style: owner for owner, styles in HISTORICAL_STORE_STYLES.items() for style in styles}


def reading_target(style, content_type='TEXT'):
    if style == 'gcc-diagonal':
        return 'diagonal_down'
    return {'GRAPHIC': 'graphic', 'LOGO': 'graphic',
            'TEXT_AND_GRAPHIC': 'text_and_graphic'}.get(content_type, 'text')


def gcc_diagonal_rule():
    return dict(source=_GCC_STAMP,stamp=_GCC_STAMP,path=str(_GCC_REFERENCE),
                style='gcc-diagonal',label='GCC Model Store',status='active',
                source_only=False,bbox=[0,0,1,1],reviewer='user',approved_date='2026-11-25',
                source_store='gcc-model-store', repair_protocol=BLIND_PROTOCOL, reading_target='diagonal_down',
                layout='repeated')


def gcc_diagonal_positions(target, *, known_store=False, rectangular=False):
    import cv2
    import numpy as np
    from PIL import Image
    from .template_glyphs import repeated_template_strokes
    h,w=target.shape[:2]
    if rectangular and h!=w and min(h,w)>=171:
        # Exporters often add a border or change the canvas without rescaling the stamp.
        # Overlapping square views keep the approved stroke aspect ratio.
        size=min(h,w); length=max(h,w); step=max(1,round(.7*size))
        starts=list(range(0,length-size,step))+[length-size]
        boxes=[]
        for start in starts:
            x,y=(start,0) if w>h else (0,start)
            for l,t,r,b in gcc_diagonal_positions(target[y:y+size,x:x+size],known_store=known_store):
                box=[(x+l*size)/w,(y+t*size)/h,(x+r*size)/w,(y+b*size)/h]
                # Same stroke can appear in both views, modulo resize rounding.
                if not any(max(abs((a-b)*n) for a,b,n in zip(box,other,(w,h,w,h)))<=max(2,size/200)
                           for other in boxes):
                    boxes.append(box)
        return boxes
    if h!=w or w<171:
        return []
    with Image.open(_GCC_REFERENCE) as photo: tile=np.array(photo.convert('RGB'))
    canvas=np.zeros((800,800,3),np.uint8)
    canvas[149:263,601:772]=tile
    normalized=cv2.resize(target,(800,800))
    if not known_store and cv2.matchTemplate(normalized,tile,cv2.TM_CCOEFF_NORMED).max()<.94:
        return []
    proof={}
    mark=dict(glyph_template_bbox=[.735,.17,.985,.28],glyph_template_source='ORIGINAL',glyph_search_scope='IMAGE')
    try:
        repeated_template_strokes(normalized,mark,proof=proof,template_image=canvas)
    except ValueError as error:
        if str(error)=='GLYPH_MATCH_UNPROVEN':
            return []
        raise
    if known_store and len(proof['matches']) < 2:
        return []
    return [[v/800 for v in match['bbox_pixels']] for match in proof['matches']]


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read(path, default):
    return json.loads(path.read_bytes()) if path.exists() else default


def inventory(directory=None, *, source_store=None):
    root = library_root(directory)
    registry = _registry(root)['items']
    seeds = read(Path(__file__).parent/'assets/global-style-seeds.json', {})
    overrides = read(root/'global-style-decisions.json', {})
    rows = []
    for key, item in registry.items():
        confirmed = item.get('status') == 'APPROVED' and item.get('action') == 'REMOVE_TEXT'
        protected = item.get('status') == 'APPROVED' and item.get('action') == 'KEEP'
        pending = item.get('status') == 'PENDING'
        if not (confirmed or protected or pending) or item.get('replacement_id'):
            continue
        stamp = item['sample_sha256']
        if (confirmed or protected) and (stamp != item.get('approved_sha256') or not item.get('reviewer')):
            raise ValueError('INVALID_APPROVAL')
        seed = seeds.get(key,{}) if confirmed else {}
        if (seed.get('sample_sha256'),seed.get('source_sha256')) != (stamp,item['source_sha256']):
            seed = {}
        members = seed.get('positions') or [seed.get('bbox',item['bbox'])]
        verified=False
        for i,box in enumerate(members):
            uid = key if i == 0 else f'{key}.{i}'
            reason = ('新发现的样式，尚未确认' if pending else
                      '需要核对文字与图案的边界' if item.get('content_type')=='TEXT_AND_GRAPHIC' else
                      '缺少可核对的完整字样或该处仅有残片')
            row = dict(id=uid,sample=key,stamp=stamp,source=item['source_sha256'],old=item['bbox'],
                       bbox=box,style=seed.get('style',uid),label=seed.get('label',item['label']),
                       status='keep' if protected else 'active' if seed else 'review',reason='' if seed or protected else reason,
                       historical=confirmed,source_only=item.get('match_scope')=='SOURCE_ONLY' or bool(seed.get('source_only')))
            # Historical text-only approvals remain text-only even for mixed original crops.
            content_type = 'TEXT' if confirmed else item.get('content_type', 'TEXT')
            owner=item.get('source_store') or _SEED_OWNERS.get(seed.get('style'), '')
            row.update(source_store=source_store_name({'sourceStoreName':owner}), content_type=content_type, layout='any',
                       reading_target=reading_target(row['style'],content_type))
            saved = overrides.get(uid,{})
            if not protected and saved.get('stamp')==stamp and saved.get('source')==row['source']:
                row.update({k:saved[k] for k in ('bbox','status','style','reason','label','source_only','reusable_sample',
                    'source_store','content_type','reading_target','layout','approval_version','manual_strokes') if k in saved})
            if item.get('needs_box') and row['bbox']==[0,0,1,1]:
                row['needs_box']=True
            if row.get('manual_strokes'):
                row['approval_version']=approval_version(row)
            if source_store is None or row['source_store']==source_store:
                if not verified:
                    _sample(root,item)
                    verified=True
                rows.append(row)
    return rows


def revision(rows):
    return hashlib.sha256(json.dumps(rows,sort_keys=True).encode()).hexdigest()


def approval_version(row):
    fields = ('source','stamp','bbox','style','source_store','reading_target','source_only','layout','reusable_sample')
    values = [row.get(key) for key in fields]
    if row.get('manual_strokes'):
        values.append(row['manual_strokes'])
    return revision(values)


def item_needs_text_crop(root, row):
    item = _registry(root)['items'][row['sample']]
    return item.get('content_type') != 'TEXT' or row['reason'] != '新发现的样式，尚未确认'


def save(root, payload, *, draft=False, brush_bits=None, row_key=None):
    from math import isfinite
    if row_key is not None and payload.get('edits')=={row_key:{'action':'keep'}} and not draft and brush_bits is None:
        from .watermark_library import apply_review_data, review_revision
        rows=[row for row in inventory(root) if row['id']==row_key]
        if len(rows)!=1 or rows[0]['status']!='review' or payload.get('revision')!=revision(rows):
            raise ValueError('这处样式已更新，请刷新后重新核对')
        row=rows[0]
        if row.get('needs_box'):
            raise ValueError('请先框选可辨认的官方标识')
        item=_registry(root)['items'][row['sample']]
        reviewed={row['sample']:review_revision(item)} if row['historical'] else None
        return apply_review_data(dict(schema='watermark-library-review/v1',reviewer='人工确认：官方标识保留',
            decisions=[dict(id=row['sample'],action='KEEP',sample_sha256=row['stamp'])]),root,reviewed=reviewed,official_keep=True)
    with account_lock(root,directory=root/'.locks'):
        rows=inventory(root)
        edits=payload['edits']
        if not isinstance(edits,dict):raise ValueError('无效选择')
        if row_key is not None:
            if set(edits)!={row_key}:raise ValueError('选择与打开的样式不符')
            rows_to_verify=[row for row in rows if row['id']==row_key]
        else:
            rows_to_verify=rows
        if payload['revision']!=revision(rows_to_verify):
            raise ValueError('这处样式已更新，请刷新后重新核对')
        if (draft or brush_bits is not None) and (len(edits)!=1 or next(iter(edits.values())).get('action')!='active'):
            raise ValueError('请选择一处完整水印')
        by_id={r['id']:r for r in rows}
        out=read(root/'global-style-decisions.json',{})
        for key,edit in edits.items():
            row=dict(by_id[key])
            action=edit['action']
            if action=='skip':continue
            if action not in ('active','review','rejected'):raise ValueError('无效选择')
            if action=='active' and row.get('needs_box') and edit.get('bbox',[0,0,1,1])==[0,0,1,1]:
                raise ValueError('请先在原图上手动框选水印')
            if 'bbox' in edit:
                a,b,c,d=edit['bbox']
                if not all(type(v) in (int,float) and isfinite(v) for v in (a,b,c,d)) or not (0<=a<c<=1 and 0<=b<d<=1):raise ValueError('无效位置')
                ref=edit.get('reference')
                if ref is not None:
                    other=by_id[ref]
                    if other['status']!='active':raise ValueError('参考样式已变更')
                    if other.get('source_store') and row.get('source_store') and other['source_store']!=row['source_store']:
                        raise ValueError('参考样式来自其他店铺')
                row.update(bbox=[a,b,c,d],style=other['style'] if ref else row['style'],
                           label=other['label'] if ref else row['label'],source_only=edit.get('complete') is not True,
                           reusable_sample=action=='active' and edit.get('complete') is True)
            elif action=='active' and row['status']=='review' and (row['historical'] or item_needs_text_crop(root,row)):
                raise ValueError('请在原图上框选可独立去除的完整店铺水印')
            if (action!='active' or row['bbox']!=by_id[key]['bbox'] or row['style']!=by_id[key]['style']
                    or edit.get('source_store',row['source_store'])!=by_id[key]['source_store']):
                row.pop('manual_strokes',None)
            if action=='active':
                store = edit.get('source_store', row['source_store'])
                if not isinstance(store,str) or len(store)>160:
                    raise ValueError('来源店铺无效')
                target = edit.get('reading_target',row['reading_target'])
                layout = edit.get('layout',row['layout'])
                if target not in READING_TARGETS or layout not in ('any','repeated'):
                    raise ValueError('水印类型或布局无效')
                row.update(source_store=source_store_name({'sourceStoreName':store}), reading_target=target,
                           layout=layout, content_type={'graphic':'GRAPHIC','text_and_graphic':'TEXT_AND_GRAPHIC'}.get(target,'TEXT'))
                if brush_bits is not None:
                    from .manual_strokes import original_tile,read_mask
                    size=original_tile(root,row).size
                    pixels=int(read_mask(brush_bits,size).sum())
                    row['manual_strokes']=dict(size=list(size),bits=brush_bits)
                row['approval_version']=approval_version(row)
            row.update(status=action,reason='请在原图上重新框选完整店铺水印' if action=='review' else '')
            out[key]=row
        if draft:
            return out[next(iter(edits))]
        changed = [out[key] for key in edits if key in out and out[key].get('status')=='active'
                   and (by_id[key].get('status')!='active' or out[key].get('approval_version')!=by_id[key].get('approval_version'))]
        from .watermark_events import prepare,approved
        prepare(root,changed)
        atomic_json(root/'global-style-decisions.json',out)
    approved(root,changed)
    if brush_bits is not None:
        return pixels


def frozen(root=None, *, source_store=None):
    if source_store=='':
        return []
    root=library_root(root)
    all_rows=inventory(root,source_store=source_store)
    rows=[r for r in all_rows if r['status']=='active']
    paths=find_originals(root,{r['source'] for r in rows})
    # Historical approvals can predate the archive. Bind new jobs to the verified
    # library copy so moving a job root or pruning old audit files cannot drop a rule.
    for stamp,path in paths.items():
        if path != source_path(root,stamp):
            paths[stamp]=save_original(root,path,stamp)
    references=[dict(r,repair_protocol=BLIND_PROTOCOL,path=str(paths[r['source']])) for r in rows if r['source'] in paths]
    from .shop_lettering import DIAGONAL, LOCATOR, OWNERS
    for reference in references:
        reference['provenance_only']=True
        if not reference['source_only']:
            reference['global_reuse']=True
        if reference['style']=='222-diagonal' and reference.get('source_store')=='222toy':
            reference['diagonal_locator']=DIAGONAL
            reference['reading_target']='diagonal_down'
        if not reference['source_only'] and (reference['style'] in ('dp-red-outline','dp-white') and reference.get('approval_version')
                or OWNERS.get(reference['style'])==reference.get('source_store') and reference.get('source_store')):
            reference['shop_text_locator']=LOCATOR
            if reference['style'] in ('dp-red','dp-red-outline') and reference.get('reading_target','text') in ('text','horizontal'):
                reference['reading_target']='red_text'
    if source_store in (None,'gcc-model-store'):
        references.append(gcc_diagonal_rule())
    registry=_registry(root)['items']
    decisions=read(root/'global-style-decisions.json',{})
    for row in all_rows:
        if row['status']=='keep' and not row.get('needs_box'):
            sample=registry[row['sample']]
            references.append(dict(status='keep',source=row['source'],bbox=row['bbox'],
                                   source_store=row['source_store'],sample=sample,
                                   sample_path=str(_sample(root,sample))))
        elif row['status'] not in ('active','keep') and not row.get('needs_box'):
            rule=dict(source=row['source'],source_store=row.get('source_store',''),status=row['status'],bbox=row['bbox'],source_only=True)
            sample=registry[row['sample']]
            if row['id'] not in decisions and sample.get('origin',{}).get('decision')=='REVIEW' and sample['status']=='PENDING':
                rule['unreviewed_detection']=True
            references.append(rule)
    return references


def protected_positions(path,rules,source_store=''):
    """Resolve confirmed KEEP evidence apart from the removal candidates."""
    from PIL import Image
    import numpy as np
    from .watermark_library import match
    protected=[]
    keep_rules=[rule for rule in rules if rule.get('status')=='keep']
    if not keep_rules:
        return protected
    identity=digest(path)
    for rule in keep_rules:
        sample=rule['sample']
        if rule['source']==identity:
            protected.append(dict(action='KEEP',bbox=rule['bbox'],content_type=sample['content_type'],sample_id=sample['id']))
            continue
        if sample.get('match_scope')=='SOURCE_ONLY':
            continue
        if digest(rule['sample_path'])!=sample['sample_sha256']:
            raise ValueError('STYLE_REFERENCE_CHANGED')
        with Image.open(rule['sample_path']) as crop:
            reusable_hits=match(path,[(sample,np.asarray(crop.convert('RGB')))])
        protected.extend(hit for hit in reusable_hits if hit['score']>=.98)
    return protected


def removable_positions(hits,protected):
    def overlaps(first,second):
        left,top,right,bottom=first['bbox']
        x0,y0,x1,y1=second['bbox']
        return left<x1 and x0<right and top<y1 and y0<bottom
    return [hit for hit in hits if hit['action']=='REMOVE_TEXT' and not any(overlaps(hit,p) for p in protected)]


def verify_protected_mask(mask, protected):
    height,width=mask.shape
    for mark in protected:
        l,t,r,b=[round(v*n) for v,n in zip(mark['bbox'],(width,height,width,height))]
        if mask[t:b,l:r].any():
            raise ValueError('OFFICIAL_MARK_MASK_OVERLAP')


def job_policy(rules=None, *, source_store=None):
    from .ai_judge.staged_vision import WHOLE_IMAGE_COVERAGE
    if rules is None:
        rules=frozen() if source_store is None else frozen(source_store=source_store)
    else:
        rules=[dict(r,repair_protocol=BLIND_PROTOCOL,reading_target=r.get('reading_target',
                    reading_target(r['style'],r.get('content_type','TEXT')))) if r.get('status','active')=='active' else r
               for r in rules]
    if source_store is not None:
        rules=[row for row in rules if source_store and row.get('source_store')==source_store]
    return dict(watermark_policy='confirmed_styles_v1',watermark_geometry='library_keep_only',
                watermark_coverage=WHOLE_IMAGE_COVERAGE,global_style_rules=rules)


def removal_report(entry, removed, asset, reason, candidate_overlay_scan=None):
    positions = []
    for hit in entry.get('approved_matches', []):
        mark_id = 'LIBRARY_' + hit['sample_id']
        status = 'REMOVED' if mark_id in removed else 'MATCHED_NOT_REMOVED'
        positions.append(dict(id=mark_id, bbox=hit['bbox'], status=status))
    if 'approved_matches' not in entry:
        status = 'MATCH_FAILED'
    elif not positions:
        status = 'NO_KNOWN_WATERMARK_MATCH'
    elif not removed:
        status = 'MATCHED_NOT_REMOVED'
    elif len(removed) == len(positions):
        status = 'REMOVED'
    else:
        status = 'PARTIALLY_REMOVED'
    report=dict(status=status, scope='PREPARED_CANDIDATE', positions=positions,
                candidate_sha256=asset['sha256'] if removed else None, reason=reason)
    if 'overlay_scan' in entry:
        from .ai_judge.staged_vision import unconfirmed_overlays
        review=[]
        if entry['overlay_review_reason']:
            review.append(entry['overlay_review_reason'])
        if candidate_overlay_scan:
            skipped=[row for row in positions if row['status']=='MATCHED_NOT_REMOVED']
            _, candidate_reason=unconfirmed_overlays(candidate_overlay_scan,skipped+entry.get('protected_matches',[]))
            if candidate_reason and candidate_reason not in review:
                review.append(candidate_reason)
        report.update(overlay_scan=entry['overlay_scan'],candidate_overlay_scan=candidate_overlay_scan,
                      overlay_review_reasons=review)
        if review and status=='NO_KNOWN_WATERMARK_MATCH':
            report['status']='OVERLAY_REVIEW_REQUIRED'
    return report


def publication_results(reports, verification):
    """Report the original and candidate bytes actually seen during independent readback."""
    observed = {row['observed_sha256'] for row in verification.get('image_readback', [])
                if row.get('ok') and row.get('observed_sha256')}
    applied = {ref['observed_sha256'] for item in verification.get('items', []) if item.get('ok')
               for ref in item.get('readback', []) if ref.get('observed_sha256')}
    results = {}
    for digest, report in reports.items():
        candidate = report.get('candidate_sha256')
        status = 'UNVERIFIED'
        if verification.get('ok'):
            if candidate and candidate in observed and candidate in applied:
                status = 'MIXED' if digest in observed else 'CANDIDATE_VERIFIED'
            elif digest in observed:
                status = 'ORIGINAL_VERIFIED'
        results[digest] = status
    return results


def source_store_name(product):
    import html
    import re
    name = next((product.get(key) for key in ('sourceShopName','sourceStoreName','sourceSellerName')
                 if isinstance(product.get(key), str) and product[key].strip()), '')
    name = re.sub(r'[\s_-]+', ' ', html.unescape(name).replace('’', "'").strip().casefold())
    return {'gcc':'gcc-model-store', 'gcc model store':'gcc-model-store', 'say hi':'say hi toys'}.get(name,name)


def matches(path,rules,*,search_other_styles=True,source_store='',templates=None,cache=None,preferred_styles=None):
    """Exact originals use verified positions. New photos use the locators enabled in their frozen approval snapshot."""
    from io import BytesIO
    import numpy as np
    from PIL import Image
    from .shop_lettering import CT_RED_FOOTER, DIAGONAL, diagonal_positions
    from .watermark_matching import ImageTemplateSearch, ReferenceTemplates
    templates = templates if templates is not None else ReferenceTemplates()
    rules=[row for row in rules if row.get('status')!='keep']
    if source_store and any(row.get('repair_protocol')==BLIND_PROTOCOL for row in rules):
        rules=[r for r in rules if not r.get('source_store') or r['source_store']==source_store
               or r.get('provenance_only') or r.get('global_reuse') or r.get('status') in ('review','rejected')]
    elif source_store and any(row.get('repair_protocol')=='gcc-blind-v1' for row in rules):
        rules=[r for r in rules if (r.get('source_store')==source_store if source_store=='gcc-model-store'
                                    else r.get('source_store') in (None,source_store)) or r.get('status') in ('review','rejected')]
    content=Path(path).read_bytes()
    src=hashlib.sha256(content).hexdigest()
    exact=[r for r in rules if r['source']==src]
    search_rules=[] if exact and not search_other_styles else rules
    cache_scope=search_other_styles
    if preferred_styles is not None:
        styles=frozenset(preferred_styles)
        search_rules=[row for row in search_rules if row.get('style') in styles]
        cache_scope=(search_other_styles,tuple(sorted(styles)))
    if cache is not None:
        cached = cache.get(src,cache_scope)
        if cached is not None:
            for row in search_rules:
                if row.get('status','active')=='active' and not row['source_only']:
                    templates.verify(row['path'],row['source'])
            return cached
    with Image.open(BytesIO(content)) as im: target=np.asarray(im.convert('RGB'))
    h,w=target.shape[:2]
    hits=[]
    search = ImageTemplateSearch(target)
    def add(row,box,*,lettering=False,ocr_supplier=None):
        if row['style']=='soda-small-badge' and (box[0]<.60 or box[1]<.65):
            return
        for hit in hits:
            u,v,s,t=hit['bbox'];a,b,c,d=box
            inter=max(0,min(s,c)-max(u,a))*max(0,min(t,d)-max(v,b))
            if hit['style']==row['style'] and inter>.65*min((s-u)*(t-v),(c-a)*(d-b)):
                if ocr_supplier:
                    hit['ocr_verified_supplier_name']=ocr_supplier
                if (row.get('manual_strokes') and not (hit.get('reference') or {}).get('manual_strokes')
                        and inter>=.90*max((s-u)*(t-v),(c-a)*(d-b))):
                    hit.update(bbox=list(box),sample_sha256=row['stamp'],
                               reference={k:row[k] for k in ('source','bbox','path','manual_strokes')})
                return
        hits.append(dict(sample_id='GS_'+row['style']+'_'+str(len(hits)),style=row['style'],sample_sha256=row['stamp'],
                         content_type=row.get('content_type','TEXT'),action='REMOVE_TEXT',bbox=list(box),score=1.0))
        if ocr_supplier:
            hits[-1]['ocr_verified_supplier_name']=ocr_supplier
        if row.get('repair_protocol')==BLIND_PROTOCOL:
            hits[-1].update(reading_target=row.get('reading_target','text'),source_store=row.get('source_store',''),
                            repair_protocol=BLIND_PROTOCOL)
            if row.get('reusable_sample') and row.get('approval_version'):
                hits[-1]['reference']={k:row[k] for k in ('source','bbox','path')}
                if row.get('red_supplier_support'):
                    hits[-1]['reference']['red_supplier_support']=row['red_supplier_support']
            if row.get('diagonal_locator')=='222-diagonal-stencil/v1' and row.get('reusable_sample') and row.get('approval_version') and row['style']=='222-diagonal':
                hits[-1]['reference']['locator']=row['diagonal_locator']
            if row.get('shop_text_locator')=='shop-lettering/v1' and (row['style']=='tomeka-store' or (lettering and row['style'] in ('222-purple','mr-tan'))):
                hits[-1]['reference']=dict(source=row['source'],bbox=row['bbox'],path=row['path'],
                                           locator=row['shop_text_locator'])
            if (hits[-1].get('reference') and row.get('source_store')=='ct figure hobby store'
                    and row.get('label','').casefold()=='ct figure hobby store' and hits[-1]['content_type']=='TEXT'):
                hits[-1]['reference']['locator']=CT_RED_FOOTER
            if row.get('manual_strokes'):
                hits[-1]['reference']={k:row[k] for k in ('source','bbox','path','manual_strokes')}
    for row in exact:
        if row.get('status','active')=='active' and row['style']!='gcc-diagonal':add(row,row['bbox'])
    excluded=[r for r in exact if r.get('status') in {'review','rejected'} and r.get('bbox')]
    def blocked(box, reference, *, verified_template=False, colour_verified=False):
        a,b,c,d=box
        for restriction in excluded:
            l,t,r,bt=restriction['bbox']
            if min(c,r)<=max(a,l) or min(d,bt)<=max(b,t):
                continue
            # A machine's coarse candidate can contain a separately approved stamp.
            # The other pixels and any explicit human decision retain their scope.
            same_source=source_store and source_store==restriction.get('source_store')==reference.get('source_store')
            overlap=(min(c,r)-max(a,l))*(min(d,bt)-max(b,t))
            area=(c-a)*(d-b)
            pending_area=(r-l)*(bt-t)
            # A tight model proposal may cover only the inside of a verified logo.
            same_region=overlap >= .65*area or (
                colour_verified and pending_area >= .50*area and overlap >= .90*pending_area)
            if (restriction.get('unreviewed_detection') and restriction['status']=='review'
                    and (same_source and (reference.get('manual_strokes') or verified_template)
                         or reference.get('global_reuse') and verified_template) and reference.get('reusable_sample')
                    and reference.get('approval_version')
                    and same_region):
                continue
            return True
        return False
    diagonal_ref=None
    purple_refs=[]
    for row in search_rules:
        if row.get('status','active')!='active' or row['source_only']:continue
        source=row['path']
        if row['style'] in ('222-diagonal','gcc-diagonal'):
            templates.verify(source,row['source'])
        if (row.get('diagonal_locator')==DIAGONAL and row.get('reusable_sample')
                and row.get('approval_version') and row['style']=='222-diagonal' and row.get('source_store')=='222toy'):
            if diagonal_ref is None:
                diagonal_ref=row
            continue
        if row['style']=='gcc-diagonal':
            for box in gcc_diagonal_positions(target,known_store=source_store=='gcc-model-store',
                                              rectangular=row.get('repair_protocol') in (LEGACY_BLIND_PROTOCOL,BLIND_PROTOCOL)):
                if not blocked(box,row):add(row,box)
            continue
        a,b,c,d=row['bbox']
        key=(source,row['source'],tuple(row['bbox']))
        tile=templates.crop(*key)
        tw,th=round((c-a)*w),round((d-b)*h)
        if row.get('shop_text_locator')=='shop-lettering/v1' and row['style']=='222-purple':
            purple_refs.append((row,tile,(tw,th)))
        # Exporters may keep lettering at its original pixel size on a different canvas.
        sizes=[(tw,th)]
        if row.get('reusable_sample') and (tile.shape[1],tile.shape[0]) not in sizes:
            sizes.append((tile.shape[1],tile.shape[0]))
        verified_template = bool(row.get('reusable_sample') and row.get('approval_version')
                                 and (row.get('global_reuse') or source_store and row.get('source_store')==source_store))
        if verified_template:
            for scale in (.8,1.25):
                sizes.append((round(tile.shape[1]*scale),round(tile.shape[0]*scale)))
        for tw,th in dict.fromkeys(sizes):
            if tw<8 or th<5 or tw>w or th>h or tile.size==0:continue
            prepared=templates.resized(key,tw,th)
            if prepared is None:continue
            template,identity,totals=prepared
            if verified_template:
                for x,y in search.edge(template,identity):
                    box=[x/w,y/h,(x+tw)/w,(y+th)/h]
                    if not blocked(box,row):add(row,box)
                for x,y in search.strokes(template,identity):
                    box=[x/w,y/h,(x+tw)/w,(y+th)/h]
                    if not blocked(box,row):add(row,box)
                if row.get('content_type') in ('TEXT_AND_GRAPHIC', 'GRAPHIC', 'LOGO'):
                    for x,y in search.colour(template,identity):
                        box=[x/w,y/h,(x+tw)/w,(y+th)/h]
                        if not blocked(box,row,verified_template=True,colour_verified=True):add(row,box)
            for x,y in search.direct(template,identity,totals):
                box=[x/w,y/h,(x+tw)/w,(y+th)/h]
                if not blocked(box,row,verified_template=True):add(row,box)
        if verified_template:
            for x,y,right,bottom in search.variable_scale(tile,key):
                box=[x/w,y/h,right/w,bottom/h]
                if not blocked(box,row):add(row,box)
            if (source_store and source_store == row.get('source_store') and not row.get('manual_strokes')
                    and row.get('content_type') in ('GRAPHIC','LOGO','TEXT_AND_GRAPHIC')):
                for x,y,right,bottom in search.framed_graphic(tile,sizes):
                    box=[x/w,y/h,right/w,bottom/h]
                    if not blocked(box,row,verified_template=True,colour_verified=True):
                        add(row,box)
    if purple_refs and not any(hit['style']=='222-purple' for hit in hits):
        from .shop_lettering import purple_positions
        for row,tile,size in purple_refs:
            for box in purple_positions(target,tile,size):
                if not blocked(box,row):
                    add(row,box,lettering=True)
    from .shop_lettering import LOCATOR, OWNERS, locate as locate_lettering
    lettering={}
    for row in search_rules:
        if (row.get('shop_text_locator')==LOCATOR and row.get('status','active')=='active'
                and not row['source_only'] and (row.get('global_reuse')
                or row.get('source_store') and row.get('source_store')==OWNERS.get(row.get('style')))):
            lettering.setdefault(row['style'],row)
    if lettering:
        for style,box in locate_lettering(target,src,set(lettering)):
            if style=='dp-red-outline':
                from .shop_lettering import dp_outline_box
                box=dp_outline_box(target,box)
            if style=='dp-white' and lettering[style].get('global_reuse'):
                l,t,r,b=box
                pad=max(.002,(b-t)*.12)
                box=[max(0,l-pad),max(0,t-pad),min(1,r+pad),min(1,b+pad)]
            if style in lettering and box and not blocked(box,lettering[style],verified_template=style in ('dp-white','dp-red-outline')):
                add(lettering[style],box,lettering=True)
    # The approved purple 222Toy badge can corroborate the shop on this image
    # when the catalog omits its source. The diagonal still needs its own stencil match.
    confirmed_badge = any(hit['style']=='222-purple' and hit.get('source_store')=='222toy' for hit in hits)
    if diagonal_ref and (diagonal_ref.get('global_reuse') or source_store=='222toy' or (not source_store and confirmed_badge)):
        for box in diagonal_positions(target):
            if not blocked(box,diagonal_ref):
                add(diagonal_ref,box)
    if source_store and search_rules:
        from .supplier_text_locator import locate as locate_supplier_text, locate_red_supplier
        for row,box in locate_red_supplier(target,src,search_rules,source_store,templates,hits):
            if not blocked(box,row,verified_template=True):
                add(row,box,lettering=True)
        for row,box in locate_supplier_text(target,src,search_rules,source_store,templates,hits):
            if not blocked(box,row,verified_template=True):
                add(row,box,lettering=True,ocr_supplier=source_store)
    repeated={(r.get('source_store',''),r['style']) for r in rules if r.get('layout')=='repeated'
              and r.get('repair_protocol')==BLIND_PROTOCOL and r.get('status','active')=='active'}
    if repeated:
        from collections import Counter
        counts=Counter((h.get('source_store',''),h['style']) for h in hits)
        hits=[h for h in hits if (h.get('source_store',''),h['style']) not in repeated
              or counts[(h.get('source_store',''),h['style'])]>=2]
    if cache is not None:
        cache.put(src,cache_scope,hits)
    return hits


def unapproved_diagonals(path,rules,source_store,hits):
    """Surface localized, source-only patterns for review without granting removal."""
    from .shop_lettering import DIAGONAL, diagonal_positions
    rows=[r for r in rules if r.get('diagonal_locator')==DIAGONAL and r.get('style')=='222-diagonal'
          and r.get('source_store')=='222toy' and r.get('status')=='active']
    if source_store not in ('','222toy') or not rows:
        return []
    from PIL import Image
    import numpy as np
    from .ai_judge.staged_vision import overlay_covered
    with Image.open(path) as im:
        boxes=diagonal_positions(np.asarray(im.convert('RGB')))
    positions=[dict(bbox=box,content_type='TEXT') for box in boxes]
    return [p for p in positions if not overlay_covered(p,hits)]

def render(root,token):
    rows=inventory(root)
    page=(Path(__file__).parent/'assets/global-style-review.html').read_text(encoding='utf-8-sig')
    def js(value):return json.dumps(value,ensure_ascii=False).replace('<','\\u003c')
    return page.replace('__TOKEN__',js(token)).replace('__REV__',js(revision(rows))).replace('__DATA__',js(rows))


def stroke_mask(rgb,mark):
    """Only pixels identified as glyphs; no rectangle or background fill fallback."""
    import cv2
    import numpy as np
    from .template_glyphs import _template_data
    h,w=rgb.shape[:2]
    if mark.get('watermark_id','').startswith('LIBRARY_GS_gcc-diagonal_'):
        from PIL import Image
        if digest(_GCC_STROKES)!='6f52d8f2af7fe416e45112e69aa507280b9791ae5b0b148a92fde816919c7d5c':
            raise ValueError('STYLE_REFERENCE_CHANGED')
        l,t,r,b=[round(n*v) for n,v in zip((w,h,w,h),mark['bbox'])]
        with Image.open(_GCC_STROKES) as photo: template=np.array(photo.convert('L'))
        mask=np.zeros((h,w),np.uint8)
        ink=cv2.resize(template,(r-l,b-t),interpolation=cv2.INTER_NEAREST)
        mask[t:b,l:r]=cv2.dilate(ink,np.ones((3,3),np.uint8))
        return mask
    if mark.get('watermark_id','').startswith('LIBRARY_GS_222-diagonal_'):
        a,b,c,d=[round(n*v) for n,v in zip((w,h,w,h),mark['bbox'])]
        from PIL import Image
        with Image.open(Path(__file__).parent/'assets/global-222-glyphs.png') as photo:reference=np.array(photo.convert('L'))
        if (mark.get('reference') or {}).get('locator')=='222-diagonal-stencil/v1':
            from .shop_lettering import diagonal_stencil
            reference=cv2.resize(diagonal_stencil()*255,(c-a,d-b),interpolation=cv2.INTER_NEAREST)
        elif (d-b,c-a)!=reference.shape:
            raise ValueError('DIAGONAL_REFERENCE_SIZE')
        part=rgb[b:d,a:c].astype(int)
        cyan=(part.min(2)>211)&(part[:,:,1]-part[:,:,0]>5)&(part[:,:,2]-part[:,:,0]>5)
        selected=(cv2.dilate(reference,np.ones((3,3),np.uint8))>0)&cyan
        if selected.sum()<.13*(reference>0).sum():raise ValueError('DIAGONAL_STROKES_UNPROVEN')
        mask=np.zeros((h,w),np.uint8)
        mask[b:d,a:c]=cv2.dilate(selected.astype(np.uint8)*255,np.ones((3,3),np.uint8))
        return mask
    # Use confirmed ink and layout for these single-colour text styles.
    style=mark.get('watermark_id','').removeprefix('LIBRARY_GS_').rsplit('_',1)[0]
    a,b,c,d=[round(n*v) for n,v in zip((w,h,w,h),mark['bbox'])]
    region=rgb[b:d,a:c].astype(np.int16)
    if region.size==0:raise ValueError('EMPTY_TEXT_POSITION')
    red,green,blue=region.transpose(2,0,1)
    if style in ('mitu-black','mitu-white','dp-red'):
        found=(red-green>32)&(red-blue>32)
    elif style in ('222-purple','red-id','sf','orange-mitu','red-100','post-red'):
        found=(region.min(2)>174)&(region.max(2)-region.min(2)<48)
    elif style=='gk-yellow':
        found=(green-red>12)&(blue-red>8)
    else:
        found=None
    if found is not None:
        # Reject strip edges, oversized blobs and isolated noise. Select separate letter strokes only.
        n,labels,stats,_=cv2.connectedComponentsWithStats(found.astype(np.uint8))
        selected=np.zeros_like(found)
        for k in range(1,n):
            x,y,ww,hh,area=stats[k]
            if 2<=area<=.24*found.size and hh>=2 and ww<.75*found.shape[1] and hh>.09*found.shape[0]:
                selected|=labels==k
        if selected.sum()<12 or selected.mean()>.49:raise ValueError('GLYPH_INK_UNCERTAIN')
        mask=np.zeros((h,w),np.uint8)
        mask[b:d,a:c]=cv2.dilate(selected.astype(np.uint8)*255,np.ones((3,3),np.uint8))
        return mask
    _,_,ink,proof=_template_data(rgb,dict(mark,glyph_template_bbox=mark['bbox']))
    a,b,c,d=proof['refined_template_bbox_pixels']
    mask=np.zeros((h,w),np.uint8);mask[b:d,a:c]=ink
    mask=cv2.dilate(mask,np.ones((3,3),np.uint8))
    l,t,r,bt=[round(n*v) for n,v in zip((w,h,w,h),mark['bbox'])]
    cropped=np.zeros_like(mask);cropped[t:bt,l:r]=mask[t:bt,l:r]
    if not cropped.any() or np.count_nonzero(cropped)>.55*max(1,(bt-t)*(r-l)):
        raise ValueError('文字与底图不能可靠分离')
    return cropped


def flat_banner_repair(rgb, mark):
    """Recover confirmed banner lettering only inside a uniformly surrounded text box."""
    import cv2
    import numpy as np
    style=mark['watermark_id'].removeprefix('LIBRARY_GS_').rsplit('_',1)[0]
    if style not in {'blue-stock','gk-yellow'}:
        return None
    h,w=rgb.shape[:2]
    l,t,r,b=[round(v*n) for v,n in zip(mark['bbox'],(w,h,w,h))]
    if min(l,t,w-r,h-b)<2 or min(r-l,b-t)<5:
        return None
    sides=[rgb[t-2:t,l:r],rgb[b:b+2,l:r],rgb[t:b,l-2:l],rgb[t:b,r:r+2]]
    background=np.median(np.concatenate([side.reshape(-1,3) for side in sides]),axis=0).round().astype(np.int16)
    if any(np.max(np.abs(side.astype(np.int16)-background))>12 for side in sides):
        return None
    region=rgb[t:b,l:r].astype(np.int16)
    deviation=np.abs(region-background).max(axis=2)
    red,green,blue=region.transpose(2,0,1)
    if style=='blue-stock':
        ink=(region.max(axis=2)<100)
    else:
        ink=(green-red>30)&(blue-red>30)
    if ink.sum()<12 or ink.mean()>.60 or np.mean(deviation<=6)<.35:
        return None
    near_ink=cv2.dilate(ink.astype(np.uint8),np.ones((7,7),np.uint8))>0
    if np.any((deviation>18)&~near_ink):
        return None
    selected=near_ink&(deviation>2)
    mask=np.zeros((h,w),np.uint8)
    mask[t:b,l:r]=selected.astype(np.uint8)*255
    proposal=rgb.copy()
    proposal[t:b,l:r][selected]=background
    return mask,proposal


def outlined_text_repair(rgb, mark):
    """Recover ink and its outline within a confirmed text sample."""
    import cv2
    import numpy as np
    style=mark['watermark_id'].removeprefix('LIBRARY_GS_').rsplit('_',1)[0]
    h,w=rgb.shape[:2]
    l,t,r,b=[round(n*v) for n,v in zip((w,h,w,h),mark['bbox'])]
    region=rgb[t:b,l:r].astype(np.int16)
    if region.size==0:return None
    if style=='222-diagonal':
        from PIL import Image
        with Image.open(Path(__file__).parent/'assets/global-222-glyphs.png') as photo:
            template=np.array(photo.convert('L'))
        if template.shape!=region.shape[:2]:return None
        original=stroke_mask(rgb,mark)[t:b,l:r]
        support=cv2.dilate(template,np.ones((5,5),np.uint8))
        selected=cv2.dilate(original,np.ones((5,5),np.uint8)) & support
        mask=np.zeros((h,w),np.uint8)
        mask[t:b,l:r]=selected
        return mask,cv2.inpaint(rgb,mask,3,cv2.INPAINT_NS)
    red,green,blue=region.transpose(2,0,1)
    if style in {'dp-white','222-purple','tomeka-stock','tomeka-store','red-id','red-100','orange-mitu','post-red','sf'}:
        ink=(region.min(2)>160)&(region.max(2)-region.min(2)<55)
    elif style in {'mr-pink','green-stock','official','mitu-black','mitu-white','dp-red'}:
        ink=(red-green>34)&(red-blue>15)
    elif style in {'mr-tan','shipping','tf-pink','in-stock-diagonal'}:
        ink=region.max(2)<95
    elif style=='gcc':
        ink=(red-green>60)&(blue-green>23)
    elif style=='gcc-stock':
        ink=(blue-red>35)&(blue-green>10)
    elif style in {'say-upper','say-lower'}:
        ink=((red-green>50)&(red-blue>45))|((blue-red>45)&(blue-green>25))
    else:
        return None
    count,labels,stats,_=cv2.connectedComponentsWithStats(ink.astype(np.uint8))
    glyphs=np.zeros(ink.shape,np.uint8)
    for index in range(1,count):
        x,y,width,height,area=stats[index]
        if area>=2 and area<.65*ink.size and height>=2 and width<.95*(r-l):
            glyphs[labels==index]=255
    if np.count_nonzero(glyphs)<12:return None
    radius=max(2,min(8,round((b-t)*.12)))
    kernel=cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*radius+1,2*radius+1))
    selected=cv2.dilate(glyphs,kernel)
    if np.count_nonzero(selected)>.90*selected.size:return None
    mask=np.zeros((h,w),np.uint8)
    mask[t:b,l:r]=selected
    return mask,cv2.inpaint(rgb,mask,3,cv2.INPAINT_NS)


def uniform_label_repair(rgb, mark):
    """Restore lettering on a band whose two ends and interior agree on the background."""
    import numpy as np
    height,width=rgb.shape[:2]
    l,t,r,b=[round(n*v) for n,v in zip((width,height,width,height),mark['bbox'])]
    region=rgb[t:b,l:r].astype(np.int16)
    if min(region.shape[:2])<5 or r-l<1.4*(b-t):
        return None
    # Both ends of every edited scanline must supply the same background.
    left=rgb[t:b,max(0,l-2):l+2].astype(np.int16)
    right=rgb[t:b,r-2:min(width,r+2)].astype(np.int16)
    rails=np.concatenate((left,right),axis=1)
    background=np.median(rails,axis=1,keepdims=True).round().astype(np.int16)
    supported=np.abs(rails-background).max(axis=(1,2))<=18
    deviation=np.abs(region-background).max(axis=2)
    supported &= (deviation<=12).mean(axis=1)>=.25
    if supported.mean()<.85:
        return None
    selected=supported[:,None] & (deviation>4)
    if selected.sum()<12 or selected.mean()>.60:
        return None
    mask=np.zeros((height,width),np.uint8)
    mask[t:b,l:r]=selected*255
    proposal=rgb.copy()
    proposal[t:b,l:r]=np.where(selected[:,:,None],background,region)
    return mask,proposal


def red_on_neutral_banner(rgb,mark):
    """Estimate the neutral background under red lettering from green and blue."""
    import numpy as np
    if not mark['watermark_id'].startswith('LIBRARY_GS_mitu-black_'):
        return None
    h,w=rgb.shape[:2]
    l,t,r,b=[round(n*v) for n,v in zip((w,h,w,h),mark['bbox'])]
    region=rgb[t:b,l:r].astype(np.int16)
    if not region.size:return None
    red,green,blue=region.transpose(2,0,1)
    neutral=(green+blue+1)//2
    if np.quantile(abs(green-blue),.95)>22 or np.median(neutral)>40:
        return None
    import cv2
    if l<3 or r+3>w:return None
    left=np.median(rgb[t:b,l-3:l],axis=1)
    right=np.median(rgb[t:b,r:r+3],axis=1)
    background=np.rint((left+right)/2).astype(np.int16)
    supported=(abs(left-right).max(axis=1)<=24)&(np.ptp(background,axis=1)<=20)
    ink=(red-neutral>18)&(abs(green-blue)<=25)
    if ink.sum()<12 or np.count_nonzero(ink[~supported])>.05*ink.sum():return None
    near=cv2.dilate(ink.astype(np.uint8),np.ones((5,5),np.uint8))>0
    selected=near & supported[:,None] & (abs(region-background[:,None,:]).max(axis=2)>2)
    if not selected.any():return None
    result=rgb.copy()
    result[t:b,l:r]=np.where(selected[:,:,None],background[:,None,:],region)
    mask=np.zeros((h,w),np.uint8)
    mask[t:b,l:r]=255*selected
    return mask,result


def say_lower_on_white(rgb,mark):
    """Recover the two-colour logo only when its outer contour is surrounded by white."""
    import cv2
    import numpy as np
    if not mark['watermark_id'].startswith('LIBRARY_GS_say-lower_'):
        return None
    h,w=rgb.shape[:2]
    l,t,r,b=[round(n*v) for n,v in zip((w,h,w,h),mark['bbox'])]
    region=rgb[t:b,l:r].astype(np.int16)
    if not region.size:return None
    red,green,blue=region.transpose(2,0,1)
    warm=(red-green>55)&(red-blue>45)
    cool=(blue-red>50)&(blue-green>28)
    if min(warm.sum(),cool.sum())<25:return None
    # Include antialiasing around ink, without filling the holes in the letters.
    kernel=cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(7,7))
    seed=np.zeros((h,w),np.uint8)
    seed[t:b,l:r]=warm|cool
    near=cv2.dilate(seed,kernel)>0
    ring=(cv2.dilate(near.astype(np.uint8),kernel)>0)&~near
    rim=rgb[ring].astype(np.int16)
    if not rim.size:return None
    background=np.median(rim,axis=0).round().astype(np.int16)
    if background.min()<240 or np.quantile(abs(rim-background).max(axis=1),.99)>12:return None
    selected=near[t:b,l:r] & (abs(region-background).max(axis=2)>2)
    mask=np.zeros((h,w),np.uint8)
    mask[t:b,l:r]=selected*255
    if not selected.any():return None
    result=rgb.copy()
    result[mask>0]=background
    return mask,result


def flat_sample_repair(rgb,mark):
    """Recover any approved text colour when all four edges establish a flat ground."""
    import cv2
    import numpy as np
    h,w=rgb.shape[:2]
    l,t,r,b=[round(n*v) for n,v in zip((w,h,w,h),mark['bbox'])]
    region=rgb[t:b,l:r].astype(np.int16)
    if min(region.shape[:2])<6:return None
    edges=np.concatenate((region[0],region[-1],region[:,0],region[:,-1]))
    ground=np.median(edges,axis=0).round()
    if abs(edges-ground).max()>16:
        if min(l,t,w-r,h-b)<3:return None
        outer=np.concatenate((rgb[t-3,l:r],rgb[b+2,l:r],rgb[t:b,l-3],rgb[t:b,r+2]))
        if abs(outer-ground).max()>16 or np.quantile(abs(edges-ground),.99)>20:return None
    delta=abs(region-ground).max(axis=2)
    strong=delta>30
    if strong.sum()<12 or (delta<=8).mean()<.50:return None
    near=cv2.dilate(strong.astype(np.uint8),np.ones((5,5),np.uint8))>0
    selected=near & (delta>2)
    mask=np.zeros((h,w),np.uint8)
    mask[t:b,l:r]=selected*255
    result=rgb.copy()
    result[mask>0]=ground
    return mask,result


def light_edge_text_repair(rgb,mark):
    """Isolate bright strokes when a verified footer touches the bottom image edge."""
    import cv2
    import numpy as np
    if not mark['watermark_id'].startswith('LIBRARY_GS_dp-white_'):
        return None
    height,width=rgb.shape[:2]
    l,t,r,b=[round(v*n) for v,n in zip(mark['bbox'],(width,height,width,height))]
    if b!=height or t<4 or b-t<6 or r-l<4*(b-t):
        return None
    above=rgb[t-4:t,l:r].astype(np.int16)
    ground=np.median(above,axis=(0,1))
    if np.abs(above-ground).max()>18 or ground.max()>220:
        return None
    region=rgb[t:b,l:r].astype(np.int16)
    delta=region-ground
    if (np.abs(delta).max(axis=2)<=18).mean()<.45:
        return None
    bright=(region.min(axis=2)>228) & (region.max(axis=2)-region.min(axis=2)<24)
    count,labels,stats,_=cv2.connectedComponentsWithStats(bright.astype(np.uint8))
    ink=np.zeros(bright.shape,np.uint8)
    letters=0
    for i in range(1,count):
        _,_,w,h,area=stats[i]
        if h>=3 and 2<=w<=2*(b-t) and area>=4:
            letters+=1
            ink[labels==i]=255
        elif area <= 2*(b-t) and w <= b-t:
            ink[labels==i]=255
        else:
            return None
    if letters<4 or not .015<=np.count_nonzero(ink)/ink.size<=.55:
        return None
    near=cv2.dilate(ink,np.ones((5,5),np.uint8))>0
    if np.any((np.abs(delta).max(axis=2)>34) & ~near):
        return None
    mask=np.zeros((height,width),np.uint8)
    mask[t:b,l:r]=near.astype(np.uint8)*255
    return mask,cv2.inpaint(rgb,mask,3,cv2.INPAINT_TELEA)


def gradient_label_repair(rgb,mark):
    """Reconstruct light text and its shadow where both borders support the same gradient."""
    import cv2
    import numpy as np
    if not mark['watermark_id'].startswith('LIBRARY_GS_tomeka-store_'):
        return None
    h,w=rgb.shape[:2]
    l,t,r,b=[round(v*n) for v,n in zip(mark['bbox'],(w,h,w,h))]
    if t<3 or b+3>h or b-t<8 or r-l<4*(b-t):
        return None
    upper=rgb[t-3:t,l:r].astype(np.int16)
    lower=rgb[b:b+3,l:r].astype(np.int16)
    top,bottom=np.median(upper,axis=0),np.median(lower,axis=0)
    if (abs(top-bottom).max()>20 or abs(upper-top).max()>14 or abs(lower-bottom).max()>14
            or max(abs(np.diff(edge,axis=0)).max() for edge in (top,bottom))>10):
        return None
    ground=np.linspace(top,bottom,b-t+2)[1:-1].round().astype(np.int16)
    region=rgb[t:b,l:r].astype(np.int16)
    delta=region-ground
    bright=(delta.min(axis=2)>24) & (region.min(axis=2)>150)
    if not .025 <= bright.mean() <= .55:
        return None
    radius=max(3,min(12,round((b-t)*.28)))
    kernel=cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*radius+1,2*radius+1))
    near=cv2.dilate(bright.astype(np.uint8),kernel)>0
    deviation=abs(delta).max(axis=2)
    if np.any((deviation>26)&~near) or (deviation<=12).mean()<.22:
        return None
    selected=near & (deviation>3)
    mask=np.zeros((h,w),np.uint8)
    mask[t:b,l:r]=selected.astype(np.uint8)*255
    proposal=rgb.copy()
    proposal[t:b,l:r][selected]=ground[selected]
    return mask,proposal


from .shop_lettering import ct_red_footer,dp_outline_on_texture,dp_white_letters,isolated_color_overlay,mr_blue_header,purple_repair,soda_badge,tomeka_repair

_BACKGROUND_REPAIRS={'DP_OUTLINE_ON_TEXTURE':dp_outline_on_texture,'DP_WHITE_LETTERS':dp_white_letters,'SODA_BADGE':soda_badge,'ISOLATED_COLOR_OVERLAY':isolated_color_overlay,'CT_RED_FOOTER':ct_red_footer,'MR_BLUE_HEADER':mr_blue_header,'TOMEKA_FOOTER_STROKES':tomeka_repair,'PURPLE_TAG_STROKES':purple_repair,'FLAT_BANNER':flat_banner_repair,'OUTLINED_TEXT':outlined_text_repair,
                     'GRADIENT_LABEL':gradient_label_repair,
                     'LIGHT_EDGE_TEXT':light_edge_text_repair,
                     'FLAT_SAMPLE':flat_sample_repair,
                     'SAY_WHITE_BACKGROUND':say_lower_on_white,
                     'RED_ON_NEUTRAL':red_on_neutral_banner,
                     'UNIFORM_LABEL':uniform_label_repair}


def _residual_targets(checked,records):
    if checked.get('quality_status')!='FAIL_WATERMARK_REMAINS':return {}
    rows=checked.get('judgement',{}).get('results',[])
    if len(rows)!=1 or rows[0].get('abstain'):return {}
    by_id={r['id']:r for r in records if r['ok']}
    targets={}
    for residual in rows[0].get('residual_watermarks',[]):
        record=by_id.get(residual.get('watermark_id'))
        if not record or residual.get('content_type')!='TEXT' or residual.get('action')!='REMOVE_TEXT':
            return {}
        a,b,c,d=residual['bbox'];l,t,r,bt=record['bbox']
        if min(c,r)<=max(a,l) or min(d,bt)<=max(b,t):return {}
        targets[record['id']]=record.get('method','GLYPHS')
    return targets


def repair_instances(source,marks,dest,inspect,product,observation,max_area,known_incomplete=False,*,allow_partial=False,_retry_after=None):
    import cv2
    import numpy as np
    from PIL import Image
    dest.mkdir(parents=True,exist_ok=True)
    with Image.open(source) as im:
        rgba=np.array(im.convert('RGBA'))
    rgb=rgba[:,:,:3].copy();union=np.zeros(rgb.shape[:2],np.uint8)
    records=[];combined=rgba.copy()
    for i,mark in enumerate(marks):
        record=dict(id=mark['watermark_id'],bbox=mark['bbox'],ok=False)
        records.append(record)
        methods=('FLAT_BANNER','RED_ON_NEUTRAL','SAY_WHITE_BACKGROUND','GLYPHS','OUTLINED_TEXT','UNIFORM_LABEL','FLAT_SAMPLE') if allow_partial else ('GLYPHS',)
        previous=(_retry_after or {}).get(record['id'])
        if previous in methods:
            methods=methods[methods.index(previous)+1:]
        for method in methods:
            try:
                proposal=None
                if method=='GLYPHS':
                    mask=stroke_mask(rgb,mark)
                else:
                    recovered=_BACKGROUND_REPAIRS[method](rgb,mark)
                    if recovered is None:continue
                    mask,proposal=recovered
                if allow_partial:
                    # Each accepted edit must leave every other target independently verifiable.
                    height,width=mask.shape
                    for other in marks:
                        if other is mark:continue
                        l,t,r,b=[round(n*v) for n,v in zip((width,height,width,height),other['bbox'])]
                        if mask[t:b,l:r].any():raise ValueError('OVERLAPPING_POSITIONS')
                if np.count_nonzero(mask|union)>max_area*mask.size:raise ValueError('MASK_AREA')
                if proposal is None:
                    proposal=cv2.inpaint(rgb,mask,3,cv2.INPAINT_TELEA)
                candidate=rgba.copy();candidate[:,:,:3]=proposal
                name=dest/f'position-{i}.png';mp=dest/f'position-{i}-mask.png'
                Image.fromarray(candidate).save(name);Image.fromarray(mask).save(mp)
                # Review the local context so another outstanding mark elsewhere does not fail this spot.
                x,y,w,h=cv2.boundingRect(mask);pad=max(12,round(.25*max(w,h)))
                l,t=max(0,x-pad),max(0,y-pad);r,b=min(rgb.shape[1],x+w+pad),min(rgb.shape[0],y+h+pad)
                paths=[dest/f'position-{i}-{suffix}.png' for suffix in ('before','after','region')]
                for value,path in zip((rgba,candidate,mask),paths):Image.fromarray(value[t:b,l:r]).save(path)
                ml,mt,mr,mb=mark['bbox'];height,width=mask.shape
                local=dict(mark,bbox=[max(0,(ml*width-l)/(r-l)),max(0,(mt*height-t)/(b-t)),min(1,(mr*width-l)/(r-l)),min(1,(mb*height-t)/(b-t))])
                checked=inspect(paths[0],paths[1],product,'REMOVE_TEXT',paths[2],observation=dict(observation,watermarks=[local],preserve_regions=[],local_style_crop=allow_partial))
                if checked.get('pending_review'):
                    record['pending_review']=checked['pending_review']
                if not checked['ok']:raise ValueError(checked.get('quality_status','QUALITY_REJECTED'))
                record.pop('reason',None)
                if method!='GLYPHS':record['method']=method
                record.update(ok=True);combined[mask>0]=candidate[mask>0];union|=mask
                break
            except (ValueError,OSError,KeyError,RuntimeError,TypeError,cv2.error) as exc:
                record['reason']=str(exc)
                if str(exc)=='MODEL_REVIEW_PENDING':
                    record['pending_method']=method
                    break
        atomic_json(dest/'positions.json',records)
    accepted=[mark for mark,row in zip(marks,records) if row['ok']]
    if not accepted or known_incomplete or (not allow_partial and len(accepted)!=len(marks)):
        if any(row.get('pending_method') for row in records):raise ValueError('MODEL_REVIEW_PENDING')
        raise ValueError('GLOBAL_STYLE_POSITIONS_REVIEW')
    image=dest/'candidate.png';mask=dest/'mask.png'
    Image.fromarray(combined).save(image);Image.fromarray(union).save(mask)
    obs=dict(observation,watermarks=accepted,preserve_regions=[])
    checked=inspect(source,image,product,'REMOVE_TEXT',mask,observation=obs)
    if allow_partial and _retry_after is None and not checked['ok']:
        targets=_residual_targets(checked,records)
        if targets:
            retry_image,retry_review=repair_instances(source,marks,dest/'residual-retry',inspect,product,
                observation,max_area,allow_partial=True,_retry_after=targets)
            prior={row['id'] for row in records if row['ok']}
            current={row['id'] for row in retry_review['repair']['positions'] if row['ok']}
            if prior<=current:return retry_image,retry_review
    if not checked['ok']:raise ValueError(checked.get('quality_status','QUALITY_REJECTED'))
    if 'overlay_scan' in observation:
        from .ai_judge.staged_vision import overlay_covered
        scan=checked.get('overlay_scan')
        if scan is None:
            raise ValueError('CANDIDATE_OVERLAY_SCAN_REQUIRED')
        if scan['status']=='PRESENT' and any(overlay_covered(region,accepted) for region in scan['regions']):
            raise ValueError('CANDIDATE_TARGET_WATERMARK_REMAINS')
    repair=dict(algorithm='GLOBAL_STYLE_GLYPHS',output_path=str(image),output_sha256=digest(image),mask_path=str(mask),mask_sha256=digest(mask))
    if allow_partial:repair['positions']=records
    return image,dict(checked,ok=True,candidate_sha256=digest(image),source_sha256=digest(source),repair=repair,route='global_styles')

def verify_pixels(source,candidate,repair,entry,rules,*,watermark_memo=None,aligned_logos=None,preserve_regions=(),local_replay=None):
    import cv2
    import numpy as np
    from PIL import Image
    if repair.get('parent_candidate_sha256') and digest(candidate) != repair['parent_candidate_sha256']:
        raise ValueError('LOCAL_CANDIDATE_EVIDENCE_CHANGED')
    if not entry or entry['decision']!='REMOVE_TEXT' or repair['algorithm']!='GLOBAL_STYLE_GLYPHS':
        raise ValueError('GLOBAL_STYLE_QUALITY_UNBOUND')
    if entry.get('repair_protocol') in (BLIND_PROTOCOL, LEGACY_BLIND_PROTOCOL):
        if repair.get('protocol')!=entry['repair_protocol']:
            raise ValueError('GCC_BLIND_REVIEW_REQUIRED')
        from .store_watermarks import verify_readings
        verify_readings(candidate,repair)
    source_store=entry.get('source_store','')
    cache=watermark_memo.for_rules(rules,source_store) if watermark_memo is not None else None
    authorized=matches(source,rules,search_other_styles=entry.get('match_version')==2,
                       source_store=source_store,cache=cache,preferred_styles=entry.get('match_search_styles'))
    protected=protected_positions(source,rules,source_store)
    if protected!=entry.get('protected_matches',[]):raise ValueError('OFFICIAL_MARK_MATCH_CHANGED')
    if protected:authorized=removable_positions(authorized,protected)
    if authorized!=entry.get('approved_matches'):raise ValueError('GLOBAL_STYLE_MATCH_CHANGED')
    ids={'LIBRARY_'+h['sample_id'] for h in authorized}
    marks=[m for m in entry['regional_decisions'] if m['action']=='REMOVE_TEXT']
    if not marks or any(m['watermark_id'] not in ids for m in marks):raise ValueError('GLOBAL_STYLE_UNKNOWN')
    if 'positions' in repair:
        records=repair['positions']
        if ([r['id'] for r in records]!=[m['watermark_id'] for m in marks] or
                len(marks)!=len(authorized) or any(r['bbox']!=m['bbox'] for r,m in zip(records,marks))):
            raise ValueError('GLOBAL_STYLE_POSITIONS_CHANGED')
        if entry.get('repair_protocol')==BLIND_PROTOCOL:
            targets={'LIBRARY_'+h['sample_id']:h['reading_target'] for h in authorized}
            if any(r.get('reading_target')!=targets[r['id']] for r in records):
                raise ValueError('BLIND_TARGET_CONTEXT_CHANGED')
        marks=[m for r,m in zip(records,marks) if r['ok'] is True]
        if not marks:raise ValueError('GLOBAL_STYLE_NO_ACCEPTED_POSITION')
    with Image.open(source) as im:rgba=np.array(im.convert('RGBA'))
    rgb=rgba[:,:,:3].copy();expected=rgba.copy();union=np.zeros(rgb.shape[:2],np.uint8)
    for m in marks:
        hit=next(h for h in authorized if 'LIBRARY_'+h['sample_id']==m['watermark_id'])
        if m.get('bbox')!=hit['bbox']:raise ValueError('GLOBAL_STYLE_GEOMETRY_CHANGED')
        record=next((row for row in repair.get('positions',[]) if row['id']==m['watermark_id']),{})
        method=record.get('method')
        if hit.get('reference'):
            m=dict(m,reference=hit['reference'])
        if (hit.get('reference') or {}).get('manual_strokes') and method not in ('MANUAL_STROKES','STORE_RESIDUAL'):
            raise ValueError('MANUAL_STROKE_METHOD_CHANGED')
        from .local_watermark_pass import REPLAYABLE
        if method in REPLAYABLE:
            if local_replay is None or not repair.get('parent_candidate_sha256'):
                raise ValueError('LOCAL_REPLAY_EVIDENCE_UNBOUND')
            mark=dict(hit,watermark_id=m['watermark_id'])
            if method=='COMPLEMENTARY_SAME_VIEW_REGIONS':
                mask,result,contributing=local_replay.donor_proposal(rgb,digest(source),mark)
                if contributing!=record.get('verified_local_reference_sha256'):
                    raise ValueError('LOCAL_DONOR_REFERENCES_CHANGED')
            else:
                mask,result=local_replay.reproduce(rgb,digest(source),mark,method)
        elif method=='MANUAL_STROKES':
            from .manual_strokes import repair as repair_strokes
            if not (hit.get('reference') or {}).get('manual_strokes'):
                raise ValueError('MANUAL_STROKES_UNAVAILABLE')
            mask,result=repair_strokes(rgb,m)
        elif method=='ALIGNED_LOGO':
            if aligned_logos is None or not aligned_logos.supports(m):raise ValueError('ALIGNED_LOGO_EVIDENCE_UNBOUND')
            mask,result,reference_sha256=aligned_logos.propose(rgb,m,digest(source))
            if reference_sha256!=record.get('reference_source_sha256'):
                raise ValueError('ALIGNED_LOGO_REFERENCE_CHANGED')
            if 'refined_residual_pixels' in record:
                mask,result,count=aligned_logos.refine_residual(rgb,result,mask,m,digest(source),preserve_regions)
                if not count or count!=record['refined_residual_pixels']:
                    raise ValueError('ALIGNED_LOGO_RESIDUAL_CHANGED')
        elif method=='TEMPLATE_STROKES':
            from .shop_template import stencil
            reconstructed=stencil(rgb,m)
            if reconstructed is None:raise ValueError('STYLE_STENCIL_CHANGED')
            mask,result=reconstructed
        elif method in ('GCC_RESIDUAL','STORE_RESIDUAL'):
            if method=='GCC_RESIDUAL' and not m['watermark_id'].startswith('LIBRARY_GS_gcc-diagonal_'):
                raise ValueError('GCC_STYLE_REQUIRED')
            from .store_watermarks import residual_repair
            mask,result=residual_repair(rgb,m)
        elif method in _BACKGROUND_REPAIRS:
            flat=_BACKGROUND_REPAIRS[method](rgb,m)
            if flat is None:raise ValueError('GLOBAL_STYLE_BACKGROUND_CHANGED')
            mask,result=flat
        elif method in (None,'GLYPHS'):
            mask=stroke_mask(rgb,m)
            result=cv2.inpaint(rgb,mask,3,cv2.INPAINT_TELEA)
        else:
            raise ValueError('GLOBAL_STYLE_UNKNOWN_METHOD')
        expected[:,:,:3][mask>0]=result[mask>0];union|=mask
    verify_protected_mask(union,protected)
    with Image.open(candidate) as im:
        if not np.array_equal(np.array(im.convert('RGBA')),expected):raise ValueError('GLOBAL_STYLE_OUTPUT_CHANGED')
    with Image.open(repair['mask_path']) as im:
        if not np.array_equal(np.asarray(im),union):raise ValueError('GLOBAL_STYLE_MASK_CHANGED')
