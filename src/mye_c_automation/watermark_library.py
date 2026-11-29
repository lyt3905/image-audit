"""Global, human-approved visual watermark samples. No shop or site I/O."""
import json
import os
import re
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from mye_c_automation.ai_judge.image_action_decision import region
from mye_c_automation.account_coordination import account_lock
from mye_c_automation.candidate_quality import sha256
from mye_c_automation.job_manager import atomic_json
from mye_c_automation.paths import config_root

SCHEMA = 'watermark-library/v1'


def library_root(directory=None):
    target=directory if directory is not None else os.environ.get('MYEC_WATERMARK_LIBRARY')
    return Path(target).resolve() if target else config_root(use_environment=False)/'watermark-library'


def _registry(root):
    path=root/'registry.json'
    if not path.exists():
        return dict(schema=SCHEMA,items={})
    value=json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value,dict) or value.get('schema')!=SCHEMA or not isinstance(value.get('items'),dict):
        raise ValueError('WATERMARK_LIBRARY_INVALID')
    return value


def _sample(root,entry):
    path=(root/entry['sample']).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file() or sha256(path)!=entry['sample_sha256']:
        raise ValueError('WATERMARK_SAMPLE_CHANGED')
    return path


def list_samples(directory=None):
    root=library_root(directory)
    return dict(path=str(root/'registry.json'),samples=list(_registry(root)['items'].values()))


def review_window():
    """Local desktop review. The buttons record decisions against shown bytes."""
    import tkinter as tk
    from tkinter import filedialog,messagebox,ttk
    from PIL import ImageTk

    root=library_root()
    window=tk.Tk()
    window.title('全局水印样式库')
    window.geometry('810x540')
    panel=ttk.Frame(window,padding=18);panel.pack(fill='both',expand=True)
    items=tk.Listbox(panel,width=31,exportselection=False)
    items.pack(side='left',fill='y',padx=(0,18))
    details=ttk.Frame(panel);details.pack(side='left',fill='both',expand=True)
    caption=ttk.Label(details);caption.pack(anchor='w')
    view=ttk.Label(details);view.pack(pady=14,fill='both',expand=True)
    ttk.Label(details,text='审核人').pack(anchor='w')
    reviewer=ttk.Entry(details,width=30);reviewer.pack(anchor='w',pady=(2,10))
    actions=ttk.Frame(details);actions.pack(anchor='w')
    entries=[]

    def refresh(select=0):
        entries[:]=list_samples(root)['samples']
        items.delete(0,'end')
        for row in entries:
            state={'PENDING':'待审核','DISABLED':'已停用','REJECTED':'不通过'}.get(row['status'],
                '已批准去除' if row.get('action')=='REMOVE_TEXT' else '已批准保留')
            items.insert('end',f"{state} · {row['label']}")
        if entries:
            items.selection_set(select)
        display()

    def display(_event=None):
        selection=items.curselection()
        if not selection:
            caption.configure(text='样式库暂无样本')
            view.configure(image='')
            return
        row=entries[selection[0]]
        caption.configure(text=row['label'])
        try:
            with Image.open(_sample(root,row)) as sample:
                illustration=sample.copy()
            illustration.thumbnail((505,340))
            view.image=ImageTk.PhotoImage(illustration)
            view.configure(image=view.image,text='')
        except (OSError,ValueError) as exc:
            view.configure(image='',text=f'样本无法校验 {exc}')

    def submit(action):
        selection=items.curselection()
        if not selection:
            return
        index=selection[0];row=entries[index]
        try:
            if action=='DISABLED':
                disable(root,row['id'])
            else:
                approve(root,row['id'],action,reviewer=reviewer.get(),sample_sha256=row['sample_sha256'])
            refresh(index)
        except (OSError,ValueError) as exc:
            messagebox.showerror('无法保存',f'请填写审核人并检查样本。\n{exc}',parent=window)

    for label,action in [('批准去除','REMOVE_TEXT'),('批准保留','KEEP'),('停用','DISABLED')]:
        ttk.Button(actions,text=label,command=lambda value=action:submit(value)).pack(side='left',padx=(0,8))

    def import_file():
        name=filedialog.askopenfilename(parent=window,title='选择水印确认结果',
                                        filetypes=[('确认结果','*.json')])
        if not name:
            return
        try:
            applied=apply_review(name,root)
            refresh()
            messagebox.showinfo('已导入',f"已保存 {len(applied['updated'])} 项决定。",parent=window)
        except (OSError,ValueError) as exc:
            messagebox.showerror('无法导入',str(exc),parent=window)

    def open_review():
        import webbrowser
        path=root/'review.html'
        try:
            export_review(path,root)
            webbrowser.open(path.as_uri())
        except (OSError,ValueError) as exc:
            messagebox.showerror('无法打开确认表',str(exc),parent=window)

    utilities=ttk.Frame(details);utilities.pack(anchor='w',pady=(10,0))
    ttk.Button(utilities,text='打开全部待审核',command=open_review).pack(side='left',padx=(0,8))
    ttk.Button(utilities,text='导入确认结果',command=import_file).pack(side='left')
    items.bind('<<ListboxSelect>>',display)
    refresh()
    window.mainloop()
    return 0


def add_sample(directory,identifier,source,bbox,*,content_type='TEXT_AND_GRAPHIC',label=None,replace_pending=False):
    from mye_c_automation.watermark_review_crop import save_original

    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,47}',identifier):
        raise ValueError('WATERMARK_SAMPLE_ID_INVALID')
    if content_type not in {'TEXT','TEXT_AND_GRAPHIC','GRAPHIC','LOGO'}:
        raise ValueError('WATERMARK_SAMPLE_TYPE_INVALID')
    region({'bbox':bbox})
    root=library_root(directory)
    source=Path(source)
    original_sha=sha256(source)
    with Image.open(source) as image:
        image=image.convert('RGB')
        w,h=image.size
        box=[round(value*length) for value,length in zip(bbox,(w,h,w,h))]
        crop=image.crop(box)
    if crop.width<22 or crop.height<8 or np.asarray(crop.convert('L')).std()<10:
        raise ValueError('WATERMARK_SAMPLE_NOT_DISTINCTIVE')
    if crop.width*crop.height>.20*w*h:
        raise ValueError('WATERMARK_SAMPLE_AREA')
    if sha256(source)!=original_sha:
        raise ValueError('WATERMARK_SAMPLE_SOURCE_CHANGED')
    folder=root/'samples'
    path=folder/(identifier+'.png')
    with account_lock(root,directory=root/'.locks'):
        registry=_registry(root)
        previous=registry['items'].get(identifier)
        if previous and not (replace_pending and previous['status']=='PENDING'):
            raise ValueError('WATERMARK_SAMPLE_ID_EXISTS')
        save_original(root,source,original_sha)
        folder.mkdir(parents=True,exist_ok=True)
        with path.open('wb') as stream:
            crop.save(stream,format='PNG')
        entry=dict(id=identifier,label=label or identifier,content_type=content_type,
                   status='PENDING',sample=path.relative_to(root).as_posix(),sample_sha256=sha256(path),
                   source_sha256=original_sha,bbox=bbox,reference_size=[w,h])
        registry['items'][identifier]=entry
        atomic_json(root/'registry.json',registry)
    return entry


def approve(directory,identifier,action,*,reviewer,sample_sha256):
    if action not in {'KEEP','REMOVE_TEXT'} or not reviewer.strip():
        raise ValueError('WATERMARK_APPROVAL_INVALID')
    from datetime import datetime,timezone
    root=library_root(directory)
    with account_lock(root,directory=root/'.locks'):
        registry=_registry(root)
        if identifier not in registry['items']:
            raise ValueError('WATERMARK_SAMPLE_UNKNOWN')
        entry=registry['items'][identifier]
        _sample(root,entry)
        if entry.get('needs_box') and action=='REMOVE_TEXT':
            raise ValueError('请先在原图上手动框选水印')
        if sample_sha256!=entry['sample_sha256']:
            raise ValueError('WATERMARK_APPROVAL_SAMPLE_MISMATCH')
        if action!='KEEP':
            entry.pop('official_keep',None)
        entry.update(status='APPROVED',action=action,reviewer=reviewer.strip(),
                     approved_at=datetime.now(timezone.utc).isoformat(),approved_sha256=sample_sha256)
        _finish_replacement(registry['items'],entry)
        atomic_json(root/'registry.json',registry)
    return entry


def apply_review(path,directory=None):
    return apply_review_data(json.loads(Path(path).read_text(encoding='utf-8-sig')),directory)


def _finish_replacement(items,entry):
    previous=items.get(entry.get('replaces'))
    if previous and previous.get('replacement_id')==entry['id']:
        if entry['status']=='APPROVED':
            previous['status']='DISABLED'
        elif previous['status']=='APPROVED':
            previous.pop('replacement_id')


def review_revision(entry):
    return '/'.join(str(entry.get(key,'')) for key in ('sample_sha256','action','approved_at'))


def apply_review_data(result,directory=None,*,reviewed=None,official_keep=False):
    from datetime import datetime,timezone
    from mye_c_automation.watermark_review_crop import find_originals,recrop

    root=library_root(directory)
    if not isinstance(result,dict):
        raise ValueError('WATERMARK_REVIEW_INVALID')
    reviewer=result.get('reviewer','')
    decisions=result.get('decisions')
    if (result.get('schema')!='watermark-library-review/v1' or not isinstance(reviewer,str)
            or not reviewer.strip() or not isinstance(decisions,list) or not decisions):
        raise ValueError('WATERMARK_REVIEW_INVALID')
    with account_lock(root,directory=root/'.locks'):
        registry=_registry(root)
        items=registry['items']
        seen=set();validated=[]
        for decision in decisions:
            if not isinstance(decision,dict) or not isinstance(decision.get('id'),str):
                raise ValueError('WATERMARK_REVIEW_INVALID')
            identifier=decision['id'];action=decision.get('action')
            if identifier in seen or action not in ('KEEP','REMOVE_TEXT','REJECT','INCOMPLETE'):
                raise ValueError('WATERMARK_REVIEW_INVALID')
            entry=items.get(identifier)
            if entry is None:
                raise ValueError('WATERMARK_REVIEW_STALE')
            approved=entry['status']=='APPROVED' and not entry.get('replacement_id')
            if reviewed is not None:
                valid=approved and reviewed.get(identifier)==review_revision(entry)
            else:
                valid=entry['status']=='PENDING' or (approved and action=='INCOMPLETE')
            if not valid:
                raise ValueError('WATERMARK_REVIEW_STALE')
            _sample(root,entry)
            if decision.get('sample_sha256')!=entry['sample_sha256']:
                raise ValueError('WATERMARK_APPROVAL_SAMPLE_MISMATCH')
            seen.add(identifier)
            if entry.get('needs_box') and action=='REMOVE_TEXT':
                raise ValueError('请先在原图上手动框选水印')
            if 'bbox' in decision:
                if action!='INCOMPLETE':
                    raise ValueError('WATERMARK_REVIEW_INVALID')
                region({'bbox':decision['bbox']})
            validated.append((entry,action,decision.get('bbox')))
        originals=find_originals(root,{entry['source_sha256'] for entry,action,_ in validated if action=='INCOMPLETE'})
        updated=[];recropped=0;recrop_errors=[]
        for entry,action,bbox in validated:
            if action=='INCOMPLETE':
                source=originals.get(entry['source_sha256'])
                if source is None:
                    recrop_errors.append(dict(id=entry['id'],reason='找不到可核对的原图'))
                    continue
                try:
                    replacement=recrop(root,entry,source,bbox)
                except ValueError as exc:
                    if str(exc)!='WATERMARK_RECROP_BOX_UNCHANGED':
                        raise
                    recrop_errors.append(dict(id=entry['id'],reason='裁图范围未变化，请在原图上重新框选'))
                    continue
                if entry['status']=='APPROVED':
                    entry['replacement_id']=replacement['id']
                    if entry['action']=='REMOVE_TEXT':
                        entry['status']='DISABLED'
                items[replacement['id']]=replacement
                updated.append(replacement)
                recropped+=1
                continue
            entry.update(reviewer=reviewer.strip(),approved_at=datetime.now(timezone.utc).isoformat())
            if action!='KEEP':
                entry.pop('official_keep',None)
            if action=='REJECT':
                entry['status']='REJECTED'
                entry.pop('action',None)
                entry.pop('approved_sha256',None)
            else:
                entry.update(status='APPROVED',action=action,approved_sha256=entry['sample_sha256'])
                if action=='KEEP' and official_keep:
                    entry['official_keep']=True
            _finish_replacement(items,entry)
            updated.append(entry)
        if updated:
            atomic_json(root/'registry.json',registry)
    report=dict(updated=updated,pending=sum(entry['status']=='PENDING' for entry in items.values()),
                recropped=recropped,recrop_errors=recrop_errors)
    try:
        from mye_c_automation.watermark_review_queue import publish_queue
        return publish_queue(report,root)
    except (OSError,ValueError) as exc:
        return dict(report,review_table_error=str(exc))


def export_review(output,directory=None):
    import base64
    from html import escape
    from io import BytesIO

    def preview_data(path,limits):
        with Image.open(path) as image:
            view=image.convert('RGB')
            view.thumbnail(limits)
        buffer=BytesIO()
        view.save(buffer,format='JPEG',quality=88)
        return base64.b64encode(buffer.getvalue()).decode()

    root=library_root(directory)
    entries=[entry for entry in list_samples(root)['samples'] if entry['status']=='PENDING']
    rows=[]
    for index,entry in enumerate(entries):
        name=escape(entry['label'])
        data=preview_data(_sample(root,entry),(650,320))
        original=''
        if entry.get('context'):
            context=(root/entry['context']).resolve()
            if context.is_relative_to(root.resolve()) and context.is_file():
                preview=preview_data(context,(540,540))
                original=f'<details><summary>查看原图和标注位置</summary><img class="context" loading="lazy" src="data:image/jpeg;base64,{preview}" alt="原图和候选区域"></details>'
        options=''.join(
            f'<label><input type="radio" name="sample{index}" value="{value}">{label}</label>'
            for value,label in [('REMOVE_TEXT','去除'),('KEEP','保留'),('REJECT','不通过')])
        scope='<small>仅适用于这张原图</small>' if entry.get('match_scope')=='SOURCE_ONLY' else ''
        rows.append(f'<tr><th scope="row">{name}{scope}</th><td><img loading="lazy" src="data:image/jpeg;base64,{data}" alt="{name}">{original}</td><td><fieldset aria-label="{name}">{options}</fieldset></td></tr>')
    metadata=json.dumps([dict(id=entry['id'],sample_sha256=entry['sample_sha256']) for entry in entries]).replace('<','\\u003c')
    page='''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>水印样式确认表</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f3f6f9;color:#1d3044;font:16px/1.55 system-ui,"Microsoft YaHei",sans-serif}
main{max-width:1080px;margin:auto;padding:28px 18px}h1{margin:0 0 8px;font-size:32px}p{margin:8px 0 16px}
table{width:100%;border-collapse:collapse;background:white;border:1px solid #d8e1e9}th,td{padding:12px;text-align:left;border-bottom:1px solid #e1e8ee;vertical-align:middle}
thead th{background:#e5edf4}tbody th{width:26%;font-weight:650}tbody small{display:block;font-weight:400}td img{display:block;max-width:310px;max-height:112px;width:100%;object-fit:contain}
td img.context{max-height:360px}details{margin-top:6px}summary{cursor:pointer;font-size:13px;color:#244b73}
fieldset{display:flex;flex-wrap:wrap;gap:7px;border:0;margin:0;padding:0}fieldset label{padding:6px;border-radius:6px;white-space:nowrap;border:1px solid #d4dde7}
input[type=radio]{margin-right:5px;accent-color:#234a73}.toolbar{display:flex;align-items:center;gap:13px;flex-wrap:wrap;padding:10px 0;background:#f3f6f9;position:sticky;top:0;z-index:2}
input[type=text],button{font:inherit;padding:7px 10px;border:1px solid #aebbca;border-radius:6px}button{background:#244b73;color:#fff;cursor:pointer}
small{color:#505e70}#message{min-height:22px}
@media(max-width:660px){td img{min-width:78px}th,td{padding:7px}main{padding:12px}}
</style><main><h1>水印样式确认表</h1>
<p>每行选一个决定。选「不通过」会拒绝这份样本。空着的行继续待审核。</p>
<p><label>按商品编号或样式筛选 <input id="filter" type="text" autocomplete="off"></label> <span id="count"></span></p>
<form id="review"><div class="toolbar"><label>审核人 <input id="reviewer" type="text" required maxlength="60" autocomplete="name"></label>
<button type="submit">下载确认结果</button><span id="message" role="status"></span></div>
<p><small>下载后在全局水印样式库窗口点击「导入确认结果」。</small></p>
<table><thead><tr><th>样式</th><th>样图</th><th>确认决定</th></tr></thead><tbody>'''+''.join(rows)+'''</tbody></table></form></main>
<script>
const samples='''+metadata+''';
const form=document.querySelector('#review');
const rows=[...document.querySelectorAll('tbody tr')];
const filter=document.querySelector('#filter');
const storage=(key,value)=>{
 try{if(value===undefined)return localStorage.getItem(key);localStorage.setItem(key,value);}catch{}
};
for(const [index,sample] of samples.entries()){
 const key='watermark-review:'+sample.id+':'+sample.sample_sha256;
 for(const radio of form.querySelectorAll('input[name=sample'+index+']')){
  radio.checked=storage(key)===radio.value;
  radio.addEventListener('change',()=>storage(key,radio.value));
 }
}
const update=()=>{
 const query=filter.value.trim().toLowerCase();
 for(const row of rows)row.hidden=!row.textContent.toLowerCase().includes(query);
 document.querySelector('#count').textContent='显示 '+rows.filter(row=>!row.hidden).length+' / '+samples.length+' 项';
};
filter.addEventListener('input',update);update();
form.addEventListener('submit',event=>{
 event.preventDefault();
 const data=new FormData(form), reviewer=document.querySelector('#reviewer').value.trim();
 const decisions=samples.flatMap((sample,index)=>data.has('sample'+index)?[{...sample,action:data.get('sample'+index)}]:[]);
 const status=document.querySelector('#message');
 if(!reviewer||!decisions.length){status.textContent='请填写审核人并至少勾选一项。';return;}
 const object=URL.createObjectURL(new Blob([JSON.stringify({schema:'watermark-library-review/v1',reviewer,decisions},null,2)],{type:'application/json'}));
 const link=document.createElement('a');link.href=object;link.download='水印样式确认结果.json';link.click();
 setTimeout(()=>URL.revokeObjectURL(object),1000);
 status.textContent='已下载 '+decisions.length+' 条决定。';
});
</script></html>'''
    output=Path(output)
    from uuid import uuid4
    temporary=output.with_name(f'{output.name}.{uuid4().hex}.tmp')
    temporary.write_text(page,encoding='utf-8')
    temporary.replace(output)
    return dict(path=str(output.resolve()),pending=len(entries))


def load_library(directory=None):
    root=library_root(directory)
    approved=[]
    for identifier,entry in _registry(root)['items'].items():
        if entry.get('status')!='APPROVED':
            continue
        if (entry.get('id')!=identifier or entry.get('approved_sha256')!=entry.get('sample_sha256')
                or entry.get('action') not in {'KEEP','REMOVE_TEXT'} or not entry.get('reviewer')):
            raise ValueError('WATERMARK_APPROVAL_INVALID')
        region({'bbox':entry['bbox']})
        with Image.open(_sample(root,entry)) as image:
            sample=np.array(image.convert('RGB'))
        approved.append((entry,sample))
    return approved


def disable(directory,identifier):
    root=library_root(directory)
    with account_lock(root,directory=root/'.locks'):
        registry=_registry(root)
        if identifier not in registry['items']:
            raise ValueError('WATERMARK_SAMPLE_UNKNOWN')
        entry=registry['items'][identifier]
        entry['status']='DISABLED'
        atomic_json(root/'registry.json',registry)
    return entry


def _locate(rgb,entry,sample):
    h,w=rgb.shape[:2]
    left,top,right,bottom=[round(v*n) for v,n in zip(entry['bbox'],(w,h,w,h))]
    pad_x=max(8,round(.06*w));pad_y=max(8,round(.06*h))
    x0,y0=max(0,left-pad_x),max(0,top-pad_y)
    x1,y1=min(w,right+pad_x),min(h,bottom+pad_y)
    window=rgb[y0:y1,x0:x1]
    gray=cv2.cvtColor(window,cv2.COLOR_RGB2GRAY)
    hits=[]
    for scale in (.90,1,1.10):
        tw=max(1,round(sample.shape[1]*w/entry['reference_size'][0]*scale))
        th=max(1,round(sample.shape[0]*h/entry['reference_size'][1]*scale))
        if tw<16 or th<6 or tw>gray.shape[1] or th>gray.shape[0]:
            continue
        template=cv2.resize(sample,(tw,th),interpolation=cv2.INTER_AREA if tw<sample.shape[1] else cv2.INTER_LINEAR)
        reference=cv2.cvtColor(template,cv2.COLOR_RGB2GRAY)
        if reference.std()<10:
            continue
        scores=cv2.matchTemplate(gray,reference,cv2.TM_CCOEFF_NORMED)
        _,score,_,location=cv2.minMaxLoc(scores)
        if score<.96:
            continue
        x,y=location
        compared=window[y:y+th,x:x+tw].astype(np.int16)
        if np.mean(np.abs(compared-template.astype(np.int16)))<=15:
            hits.append((score,(x+x0,y+y0,x+x0+tw,y+y0+th)))
        # A second comparably good disjoint occurrence in the same search
        # window is ambiguous. Separate approved variants can anchor each one.
        scores[max(0,y-th+1):y+th,max(0,x-tw+1):x+tw]=-1
        if cv2.minMaxLoc(scores)[1]>=max(.96,score-.015):
            return None
    if not hits:
        return None
    score,(a,b,c,d)=max(hits)
    return dict(sample_id=entry['id'],sample_sha256=entry['sample_sha256'],
                action=entry['action'],content_type=entry['content_type'],
                bbox=[a/w,b/h,c/w,d/h],score=round(score,6))


def match(source,approved):
    if not approved:
        return []
    with Image.open(source) as image:
        # Model and remediation use original image coordinates.
        rgb=np.array(image.convert('RGB'))
    digest=None
    hits=[]
    for entry,sample in approved:
        if entry.get('match_scope')=='SOURCE_ONLY':
            digest=digest or sha256(source)
            if digest!=entry['source_sha256']:
                continue
            hit=dict(sample_id=entry['id'],sample_sha256=entry['sample_sha256'],action=entry['action'],
                     content_type=entry['content_type'],bbox=entry['bbox'],score=1.0)
        else:
            hit=_locate(rgb,entry,sample)
        if hit is None:
            continue
        if entry.get('outline'):
            x,y,w,h=hit['bbox']
            hit['polygon']=[[x+u*(w-x),y+v*(h-y)] for u,v in entry['outline']]
        hits.append(hit)
    return hits


def _overlaps(a,b,*,same_extent=False):
    def bounds(mark):
        xs,ys=zip(*region(mark))
        return min(xs),min(ys),max(xs),max(ys)
    l,t,r,d=bounds(a)
    x,y,w,h=bounds(b)
    area=max(0,min(r,w)-max(l,x))*max(0,min(d,h)-max(t,y))
    size=max if same_extent else min
    return area>=.60*size((r-l)*(d-t),(w-x)*(h-y))


def merge_matches(planning,hits):
    """Pin approved identity/geometry, preserving explicit safety conflicts."""
    marks=list(planning['watermarks'])
    for hit in hits:
        global_style=hit['sample_id'].startswith('GS_')
        covered=[mark for mark in marks if _overlaps(hit,mark,same_extent=global_style) and not (
            global_style and (mark['watermark_id'].startswith('LIBRARY_GS_') or mark['action']=='KEEP'))]
        action=hit['action']
        if any(mark['action']=='REVIEW' or
               (action=='REMOVE_TEXT' and mark['action']=='KEEP') or
               (mark['watermark_id'].startswith('LIBRARY_') and mark['action']!=action)
               for mark in covered):
            action='REVIEW'
        if action!='REVIEW':
            marks=[mark for mark in marks if mark not in covered]
        mark_id='LIBRARY_'+hit['sample_id']
        geometry={'polygon':hit['polygon']} if hit.get('polygon') else {'bbox':hit['bbox']}
        marks.append(dict(watermark_id=mark_id,group_id=mark_id,action=action,
            owner='THIRD_PARTY_STORE' if action=='REMOVE_TEXT' else 'UNKNOWN',
            kind='STORE_WATERMARK' if action=='REMOVE_TEXT' else 'UNKNOWN_TEXT',
            content_type=hit['content_type'],**geometry))
    result=dict(planning,watermarks=marks)
    if 'translucent_text' in result and not any(
            mark['watermark_id']==result['translucent_text']['watermark_id'] for mark in marks):
        result.pop('translucent_text')
    return result
