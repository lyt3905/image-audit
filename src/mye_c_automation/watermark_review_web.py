"""Loopback-only browser review with transactional direct saves."""
import json
import secrets
import threading
from html import escape
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from io import BytesIO
from urllib.parse import parse_qs,quote,unquote,urlsplit

from PIL import Image

from mye_c_automation.watermark_library import _registry,_sample,apply_review_data,library_root,review_revision
from mye_c_automation.watermark_review_crop import find_originals
from mye_c_automation.watermark_review_groups import group_samples

PORT=8767
REVIEW_VERSION=6
REVIEW_CHOICES=(('1','REMOVE_TEXT','去除'),('2','KEEP','保留'),
                ('3','REJECT','不通过'),('4','INCOMPLETE','不完整'))
SHORTCUTS={key:action for key,action,_ in REVIEW_CHOICES}


def _review_area(row):
    x,y,r,b=row['bbox']
    return (r-x)*(b-y)


def _prior_action(row):
    decision=row.get('previous_review')
    return decision.get('action') if isinstance(decision,dict) else decision


def _same_position(first,second):
    first_action=first.get('action') or _prior_action(first)
    second_action=second.get('action') or _prior_action(second)
    if (first_action,first['content_type'])!=(second_action,second['content_type']):
        return False
    x,y,r,b=first['bbox']
    u,v,s,t=second['bbox']
    small,large=sorted((_review_area(first),_review_area(second)))
    shared=max(0,min(r,s)-max(x,u))*max(0,min(b,t)-max(y,v))
    return small>0 and large<=2*small and shared>=.9*small


def _position_groups(rows):
    originals={}
    for row in rows:
        originals.setdefault(row['source_sha256'],[]).append(row)
    groups=[]
    for original in originals.values():
        regions=[]
        for row in original:
            matching=[group for group in regions if all(_same_position(row,other) for other in group)]
            if len(matching)==1:
                matching[0].append(row)
            else:
                regions.append([row])
        for group in regions:
            group.sort(key=_review_area,reverse=True)
        groups.extend(regions)
    return groups


def _controls(index,single):
    choices=[]
    for key,code,name in REVIEW_CHOICES:
        shortcut=f' aria-keyshortcuts="{key}"' if single else ''
        hint=f'<kbd>{key}</kbd> ' if shortcut else ''
        choices.append(f'<label><input type="radio" name="g{index}" value="{code}"{shortcut}>{hint}{name}</label>')
    return f'<fieldset aria-label="审核决定">{"".join(choices)}</fieldset>'


def _label(row):
    return row.get('review_text') or row['label']


def _previous(row,approved):
    prior={'KEEP':'保留','REMOVE_TEXT':'去除'}.get(row.get('action') if approved else _prior_action(row))
    return (f'<small>{"当前决定" if approved else "原选择"}{prior}</small>'
            if prior and (approved or prior not in row['label']) else '')


def _original_pages(groups,approved):
    originals={}
    for index,rows in enumerate(groups):
        originals.setdefault(rows[0]['source_sha256'],[]).append((index,rows))
    pages=[]
    for regions in originals.values():
        source_id=quote(regions[0][1][0]['id'],safe='')
        markers=[]
        crops=[]
        for position,(index,rows) in enumerate(regions,1):
            first=rows[0]
            sample_id=quote(first['id'],safe='')
            box=escape(json.dumps(first['bbox']),quote=True)
            x,y,r,b=first['bbox']
            layout=f'left:{x*100:.4f}%;top:{y*100:.4f}%;width:{(r-x)*100:.4f}%;height:{(b-y)*100:.4f}%'
            markers.append(f'<button type="button" class="marker" data-position="{sample_id}" style="{layout}"'
                           f' aria-label="查看位置 {position}" aria-pressed="false"><span>{position}</span></button>')
            refs={quote(row['id'],safe=''):review_revision(row) for row in rows} if approved else {}
            revisions=escape(json.dumps(refs),quote=True)
            searchable=escape(' '.join(_label(row) for row in rows))
            label=escape(_label(first))
            scope=' <small>只匹配该原图</small>' if first.get('match_scope')=='SOURCE_ONLY' else ''
            crops.append(f'<article class="review-region" hidden data-id="{sample_id}" data-slot="{position}"'
                         f' data-search="{searchable}" data-revisions="{revisions}">'
                         f'<h2 tabindex="-1">{label}</h2>{_previous(first,approved)}{scope}'
                         f'<figure class="crop-detail"><figcaption>位置 {position} 放大</figcaption>'
                         f'<a href="/sample/{sample_id}" target="_blank" rel="noopener">'
                         f'<img loading="lazy" src="/sample/{sample_id}" alt="水印局部放大图"></a></figure>'
                         f'{_controls(index,True)}<div class="sample-actions">'
                         f'<button type="button" data-crop="{sample_id}" data-box="{box}">调整裁图</button>'
                         f'<small data-edited="{sample_id}"></small></div></article>')
        pages.append(f'<section class="original-page" hidden data-original data-positions="{len(regions)}">'
                     f'<figure class="original-figure"><figcaption>商品原图 · 点击框切换位置</figcaption>'
                     f'<div class="original-canvas"><img loading="lazy" src="/original/{source_id}" alt="商品原图">'
                     f'{"".join(markers)}</div><p class="missing-original" hidden>找不到商品原图，仍可查看局部裁图。</p></figure>'
                     f'<div class="original-crops">{"".join(crops)}</div></section>')
    return ''.join(pages)


def _group_html(index,rows):
    first=rows[0]
    case_only=first.get('match_scope')=='SOURCE_ONLY'
    label=first.get('review_text') or first['label']
    items=[]
    for row in rows:
        id=quote(row['id'],safe='')
        box=escape(json.dumps(row['bbox']),quote=True)
        per_item=(f'<label><input type="checkbox" name="incomplete" value="{id}">此样本不完整</label>'
                  if len(rows)>1 else '')
        previous=_previous(row,False)
        context=(f'<a href="/context/{id}" target="_blank" rel="noopener">'
                 f'<img loading="lazy" src="/context/{id}" alt="原图和水印位置"></a>'
                 if row.get('context') else '<p>该样本只有水印裁图。</p>')
        items.append(f'<article><b>{escape(row["label"])}</b>{previous}<div class="sample-actions">{per_item}'
                     f'<button type="button" data-crop="{id}" data-box="{box}">调整裁图</button>'
                     f'<small data-edited="{id}"></small></div><div class="pair">'
                     f'<img loading="lazy" src="/sample/{id}" alt="水印裁图">{context}</div></article>')
    id=quote(first['id'],safe='')
    controls=_controls(index,False)
    scope='只匹配该原图' if case_only else ''
    head=f'<div><h2 tabindex="-1">{escape(label)}</h2><small>{scope}</small></div>'
    searchable=escape(' '.join([label,*(row['label'] for row in rows)]))
    return (f'<section data-search="{searchable}"><div class="head">{head}'
            f'<img class="sample" loading="lazy" src="/sample/{id}" alt="代表样图">{controls}</div>'
            f'<details><summary>查看组内所有 {len(rows)} 张原图和水印位置</summary>'
            f'{"".join(items)}</details></section>')


def render(groups,token,view='pending'):
    approved=view=='approved'
    single=view!='grouped'
    total=sum(map(len,groups))
    sections=(_original_pages(groups,approved) if single else
              ''.join(_group_html(index,rows) for index,rows in enumerate(groups)))
    description=('按 1–4 选择当前位置。看完这张图上的位置，再进入下一张原图。点「保存已选」生效。' if single else
                 f'共 {len(groups)} 组，{total} 个样本。每组勾选一次，组内个别样本可展开单独标记。')
    empty='当前没有已确认的水印样本。' if approved else '当前没有待审核的水印样本。'
    navigation='''<div class="review-navigation">
<button id="review-prev" type="button">← 上一处</button>
<span id="review-position" aria-live="polite"></span>
<button id="review-next" type="button">下一处 →</button>
<button id="review-clear" type="button">撤销本处选择</button>
</div><p id="review-empty" hidden></p>''' if single else ''
    restart='<button id="review-restart" type="button" hidden>重新查看已复审样本</button>' if approved else ''
    return f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>水印分组确认</title>
<style>
:root{{--line:#d6e1eb;--ink:#22364b;--paper:#fff;--base:#f0f5f9;--blue:#174b75}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--base);color:var(--ink);font:16px/1.55 system-ui,"Microsoft YaHei",sans-serif}}
main{{max-width:1130px;margin:auto;padding:27px 18px}}h1{{font-size:32px;margin:0 0 8px}}h2{{font-size:17px;margin:0}}p{{margin:7px 0}}
.toolbar{{background:var(--base);position:sticky;top:0;z-index:2;display:flex;gap:12px;align-items:center;flex-wrap:wrap;padding:12px 0}}
input[type=text],button{{font:inherit;padding:6px 9px;border:1px solid #aebbca;border-radius:6px}}
button{{background:var(--blue);color:white;cursor:pointer}}button:disabled{{opacity:.55}}
[hidden]{{display:none!important}}
section,article{{background:var(--paper);border:1px solid var(--line);border-radius:10px;margin:10px 0;padding:12px}}
.head{{display:grid;grid-template-columns:1fr minmax(110px,240px) minmax(245px,355px);align-items:center;gap:12px}}
.original-page{{display:grid;grid-template-columns:minmax(0,1.27fr) minmax(0,1fr);gap:18px;align-items:start;padding:16px}}
.original-figure,.crop-detail{{margin:0}}
.original-figure figcaption,.crop-detail figcaption{{color:#52667b;font-size:14px;margin:0 0 7px}}
.original-canvas{{position:relative;width:fit-content;max-width:100%;margin:auto}}
.original-canvas img{{display:block;max-width:100%;max-height:63vh}}
.marker{{position:absolute;padding:0;background:transparent;border:2px solid #1c71b8;border-radius:2px;
 color:white;box-shadow:0 0 0 1px white;min-width:0}}
.marker span{{position:absolute;left:-2px;top:-2px;background:#1c71b8;border-radius:1px;padding:0 4px;font-size:12px;line-height:17px}}
.marker[aria-pressed=true]{{border-color:#b83e10;background:#f16b2a1a;z-index:2}}
.marker[aria-pressed=true] span{{background:#b83e10}}
.review-region{{border:0;padding:0;margin:0}}
.review-region .crop-detail{{margin:10px 0;background:#f6f8fa;padding:8px;border-radius:7px}}
.crop-detail img{{display:block;width:100%;height:clamp(115px,34vh,330px);object-fit:contain}}
.review-navigation{{display:flex;align-items:center;flex-wrap:wrap;gap:10px}}
.review-navigation button,#review-restart{{background:var(--paper);color:var(--blue)}}
.sample{{width:100%;height:72px;object-fit:contain}}fieldset{{display:flex;flex-wrap:wrap;gap:7px;border:0;padding:0;margin:0}}
fieldset label{{padding:5px 8px;white-space:nowrap;border:1px solid var(--line);border-radius:6px;cursor:pointer}}
fieldset label:has(:checked){{background:#e4f1fd;border-color:#425e83}}
kbd{{font:inherit;background:#e8eef4;border-radius:4px;padding:0 5px}}
small{{color:#52667b}}summary{{cursor:pointer;color:var(--blue);padding-top:7px}}.pair{{display:grid;grid-template-columns:1fr 1fr;gap:12px}}
.pair img{{width:100%;height:clamp(150px,28vw,420px);object-fit:contain;background:#f6f8fa}}
.views,.sample-actions,.crop-actions{{display:flex;flex-wrap:wrap;align-items:center;gap:12px;margin:8px 0}}
.views a{{color:var(--blue)}}.views [aria-current]{{font-weight:700}}
dialog{{max-width:calc(100% - 22px);border:1px solid var(--line);border-radius:10px;color:var(--ink)}}
dialog::backdrop{{background:#17293b99}}.crop-preview{{position:relative;width:fit-content;margin:10px auto;touch-action:none;cursor:crosshair}}
.crop-preview img{{display:block;max-width:min(76vw,900px);max-height:65vh;user-select:none}}
.crop-preview [hidden]{{display:none}}
#crop-box{{position:absolute;border:2px solid #ff5c20;box-shadow:0 0 0 1px #fff;pointer-events:none}}
#status{{font-weight:600}}@media(max-width:760px){{.head,.pair,.original-page{{grid-template-columns:1fr}}.sample{{height:95px}}}}
</style><main><h1>水印分组确认</h1>
<nav class="views" aria-label="审核方式"><a href="/" {'aria-current="page"' if view=='pending' else ''}>待审核</a>
<a href="/?view=approved" {'aria-current="page"' if approved else ''}>重新审核已确认</a>
<a href="/?view=grouped" {'aria-current="page"' if view=='grouped' else ''}>分组审核</a></nav>
<p>{description}</p>
<form id="review" data-review-mode="{'single' if single else 'grouped'}"><div class="toolbar">
<label>筛选 <input id="filter" type="text" placeholder="商品编号或样式" autocomplete="off"></label>
<button id="save" type="submit">保存已选</button><span id="count"></span><span id="status" role="status"></span></div>
{navigation}{restart}{sections or f'<p id="review-no-samples">{empty}</p>'}</form>
<dialog id="crop-dialog" aria-label="调整水印裁图">
<p id="crop-help">在原图上拖出一个框，圈住完整水印。</p>
<div class="crop-preview"><img id="crop-image" alt="水印原图" draggable="false"><div id="crop-box"></div></div>
<div class="crop-actions"><button type="button" id="crop-use" disabled>使用这个裁框</button>
<form method="dialog"><button>关闭</button></form></div>
</dialog></main>
<script>
const form=document.querySelector('#review'), status=document.querySelector('#status'), save=document.querySelector('#save');
const crops=new Map();
const single=form.dataset.reviewMode==='single', reviewing={json.dumps(approved)};
const sections=[...form.querySelectorAll(single?'.review-region':'section')], filter=document.querySelector('#filter');
const originals=[...form.querySelectorAll('[data-original]')];
const revisions=new Map(sections.filter(()=>reviewing).map(section=>[section,JSON.parse(section.dataset.revisions)]));
const progressKey='watermark-approved-review-v1';
const reviewed=new Map(reviewing?JSON.parse(sessionStorage.getItem(progressKey)||'[]'):[]);
const prev=document.querySelector('#review-prev'), next=document.querySelector('#review-next');
const clear=document.querySelector('#review-clear'), position=document.querySelector('#review-position');
const empty=document.querySelector('#review-empty'), restart=document.querySelector('#review-restart');
let visible=[], availableOriginals=[], cursor=0;
const done=section=>reviewing&&Object.entries(revisions.get(section)).every(([id,revision])=>reviewed.get(id)===revision);
const completed=()=>sections.filter(done).length;
const update=()=>{{
 const data=new FormData(form), groupCount=[...data.keys()].filter(key=>key!=='incomplete').length;
 const individual=new Set([...data.getAll('incomplete'),...crops.keys()]);
 const count=single?new Set([...sections.filter(s=>s.querySelector(':checked')).map(s=>s.dataset.id),...individual]).size:groupCount;
 const saved=reviewing?completed():0;
 document.querySelector('#count').textContent=(saved?'已复审 '+saved+' 处 · ':'')+'已选 '+count+(single?' 处':' 组')+
  (!single&&individual.size?'，另标记 '+individual.size+' 个样本':'');
}};
function showCurrent(focus=false){{
 const active=visible[cursor];
 const original=active?.closest('[data-original]');
 for(const page of originals)page.hidden=page!==original;
 for(const section of sections)section.hidden=section!==active;
 if(original){{
  const positions=new Set(visible.filter(section=>section.closest('[data-original]')===original).map(section=>section.dataset.id));
  for(const marker of original.querySelectorAll('[data-position]')){{
   marker.disabled=!positions.has(marker.dataset.position);
   marker.setAttribute('aria-pressed',String(marker.dataset.position===active.dataset.id));
  }}
 }}
 prev.disabled=cursor<=0;
 next.disabled=cursor>=visible.length-1;
 clear.disabled=!active||!(active.querySelector(':checked')||crops.has(active.dataset.id));
 position.textContent=active?'原图 '+(availableOriginals.indexOf(original)+1)+' / '+availableOriginals.length+
  ' · 位置 '+active.dataset.slot+' / '+original.dataset.positions:'';
 empty.hidden=Boolean(active)||!sections.length;
 empty.textContent=filter.value.trim()?'没有符合筛选条件的样本。':'本次复审已完成。';
 if(restart)restart.hidden=!sections.length||completed()===0;
 if(focus&&active)active.querySelector('h2').focus({{preventScroll:true}});
}}
function applyFilter(){{
 const query=filter.value.trim().toLowerCase();
 const matches=section=>section.dataset.search.toLowerCase().includes(query);
 if(!single){{for(const section of sections)section.hidden=!matches(section);return;}}
 visible=sections.filter(section=>matches(section)&&!done(section));
 availableOriginals=[...new Set(visible.map(section=>section.closest('[data-original]')))];
 cursor=0;
 showCurrent();
}}
function move(step){{
 if(save.disabled||cursor+step<0||cursor+step>=visible.length)return;
 cursor+=step;
 showCurrent(true);
}}
filter.addEventListener('input',applyFilter);
if(single){{
 form.addEventListener('click',event=>{{
  const marker=event.target.closest('[data-position]');
  if(!marker||save.disabled)return;
  const selected=visible.findIndex(section=>section.dataset.id===marker.dataset.position);
  if(selected<0)return;
  cursor=selected;
  showCurrent(true);
 }});
 for(const preview of form.querySelectorAll('.original-canvas img')){{
  const reportMissing=()=>{{
   preview.parentElement.hidden=true;
   preview.parentElement.nextElementSibling.hidden=false;
  }};
  preview.addEventListener('error',reportMissing);
  if(preview.complete&&!preview.naturalWidth)reportMissing();
 }}
 prev.addEventListener('click',()=>move(-1));
 next.addEventListener('click',()=>move(1));
 clear.addEventListener('click',()=>{{
  const active=visible[cursor], checked=active.querySelector(':checked');
  if(checked)checked.checked=false;
  crops.delete(active.dataset.id);
  active.querySelector('[data-edited]').textContent='';
  update();
  showCurrent(true);
 }});
 if(restart)restart.addEventListener('click',()=>{{
  reviewed.clear();sessionStorage.removeItem(progressKey);
  applyFilter();update();
 }});
}}
form.addEventListener('change',event=>{{
 if(single&&event.target.matches('input[type=radio]')){{
  const section=event.target.closest('.review-region');
  crops.delete(section.dataset.id);
  section.querySelector('[data-edited]').textContent='';
  showCurrent();
  move(1);
 }}
 update();
}});
applyFilter();update();
if(sessionStorage.getItem('wm-review-saved')){{
 status.textContent=sessionStorage.getItem('wm-review-saved');sessionStorage.removeItem('wm-review-saved');
}}
const dialog=document.querySelector('#crop-dialog'), image=document.querySelector('#crop-image');
const cropBox=document.querySelector('#crop-box'), useCrop=document.querySelector('#crop-use');
const help=document.querySelector('#crop-help');
const shortcuts={json.dumps(SHORTCUTS)};
document.addEventListener('keydown',event=>{{
 if(!single||save.disabled||dialog.open||event.repeat||event.isComposing||
    event.ctrlKey||event.altKey||event.metaKey||event.shiftKey||
    event.target.closest('input:not([type=radio]),textarea,select,[contenteditable]'))return;
 const action=shortcuts[event.key], active=visible[cursor];
 if(!action||!active)return;
 event.preventDefault();
 const radio=active.querySelector('input[value="'+action+'"]');
 if(radio.checked)move(1);else radio.click();
}});
let editing, box, start;
const drawBox=()=>{{
 const [left,top,right,bottom]=box;
 Object.assign(cropBox.style,{{left:left*100+'%',top:top*100+'%',width:(right-left)*100+'%',height:(bottom-top)*100+'%'}});
}};
form.addEventListener('click',event=>{{
 const button=event.target.closest('[data-crop]');
 if(!button)return;
 editing=button.dataset.crop;
 box=crops.get(editing)||JSON.parse(button.dataset.box);
 start=null;
 useCrop.disabled=true;
 image.hidden=true;
 cropBox.hidden=true;
 help.textContent='正在读取原图…';
 dialog.showModal();
 image.src='/original/'+editing;
}});
image.addEventListener('load',()=>{{
 image.hidden=false;
 cropBox.hidden=false;
 help.textContent='在原图上拖出一个框，圈住完整水印。';
 drawBox();
}});
image.addEventListener('error',()=>{{help.textContent='找不到可核对的原图。';}});
const point=event=>{{
 const rect=image.getBoundingClientRect(), limit=value=>Math.max(0,Math.min(1,value));
 return [limit((event.clientX-rect.left)/rect.width),limit((event.clientY-rect.top)/rect.height)];
}};
image.addEventListener('pointerdown',event=>{{
 if(!event.isPrimary||event.button!==0)return;
 start=point(event);
 image.setPointerCapture(event.pointerId);
 useCrop.disabled=true;
}});
const resizeBox=event=>{{
 if(!start||!event.isPrimary)return;
 const [x,y]=point(event), [a,b]=start;
 box=[Math.min(x,a),Math.min(y,b),Math.max(x,a),Math.max(y,b)];
 drawBox();
}};
image.addEventListener('pointermove',resizeBox);
image.addEventListener('pointerup',event=>{{
 resizeBox(event);
 if(!event.isPrimary)return;
 start=null;
 useCrop.disabled=(box[2]-box[0])*image.clientWidth<3||(box[3]-box[1])*image.clientHeight<3;
}});
image.addEventListener('pointercancel',()=>{{start=null;useCrop.disabled=true;}});
useCrop.addEventListener('click',()=>{{
 if(single){{
  const checked=visible[cursor].querySelector(':checked');
  if(checked)checked.checked=false;
 }}
 crops.set(editing,box.map(value=>Number(value.toFixed(6))));
 form.querySelector('[data-edited="'+editing+'"]').textContent='已框选，点「保存已选」更新裁图';
 dialog.close();
 update();
 if(single){{showCurrent();move(1);}}
}});
form.addEventListener('submit',async event=>{{
 event.preventDefault();
 const data=new FormData(form), incomplete=data.getAll('incomplete');
 data.delete('incomplete');
 const choices=Object.fromEntries(data);
 if(!incomplete.length&&!crops.size&&!Object.keys(choices).length){{status.textContent='请至少勾选一组或标记一个样本。';return;}}
 save.disabled=true;status.textContent='正在保存…';
 form.inert=true;
 try{{
  const response=await fetch('/save',{{method:'POST',headers:{{'Content-Type':'application/json','X-Review-Token':{json.dumps(token)}}},
   body:JSON.stringify({{choices,incomplete,crops:Object.fromEntries(crops)}})}});
  const result=await response.json();
  if(!response.ok)throw Error(result.error||'保存失败');
  const cropped=result.recropped||0;
  let message='已保存 '+(result.updated-cropped)+' 个审核决定。';
  if(cropped)message+='已重新裁图 '+cropped+' 个，可在待审核中搜索「裁图复核」。';
  if(result.recrop_errors?.length)message+='未能重裁 '+result.recrop_errors.length+' 个。'+
   result.recrop_errors.map(item=>item.label+'：'+item.reason).join('；');
  if(!result.updated){{status.textContent=message;form.inert=false;save.disabled=false;return;}}
  if(reviewing){{
   for(const [id,revision] of Object.entries(result.reviewed||{{}}))reviewed.set(id,revision);
   sessionStorage.setItem(progressKey,JSON.stringify([...reviewed]));
  }}
  sessionStorage.setItem('wm-review-saved',message);
  location.reload();
 }}catch(error){{status.textContent=error.message;form.inert=false;save.disabled=false;}}
}});
</script></html>'''


def review_server(directory=None,port=PORT):
    root=library_root(directory)
    pages={};cache={};lock=threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass

        def send(self,status,body,mime):
            self.send_response(status)
            self.send_header('Content-Type',mime)
            self.send_header('Content-Length',str(len(body)))
            self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('X-Frame-Options','DENY')
            self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def json(self,status,value):
            self.send(status,json.dumps(value,ensure_ascii=False).encode(),'application/json; charset=utf-8')

        def _host(self):
            return '127.0.0.1:'+str(self.server.server_port)

        def do_GET(self):
            if self.headers.get('Host')!=self._host():
                self.json(403,dict(error='只能从本机打开。'));return
            url=urlsplit(self.path)
            path=url.path
            if path=='/capabilities':
                self.json(200,dict(immediate_watermark_review=REVIEW_VERSION,library=str(root)));return
            if path.startswith('/approval-status/'):
                from .watermark_events import status
                self.json(200,dict(updates=status(root,unquote(path.split('/')[-1]))));return
            if path=='/health':
                self.json(200,dict(service='myec-watermark-review',library=str(root)));return
            try:
                if path=='/watermarks':
                    from .watermark_workspace import queue_page
                    params={k:v[0] for k,v in parse_qs(url.query,max_num_fields=12).items()}
                    self.send(200,queue_page(root,params).encode(),'text/html; charset=utf-8');return
                if path.startswith('/watermarks/confirm/'):
                    from .watermark_workspace import confirmation,queue_filters
                    key=unquote(path[len('/watermarks/confirm/'):])
                    filters=queue_filters({k:v[0] for k,v in parse_qs(url.query,max_num_fields=12).items()})
                    token=secrets.token_urlsafe(32)
                    page=confirmation(root,key,token,filters)
                    with lock:
                        pages[token]=('confirm',key,filters)
                        if len(pages)>128:del pages[next(iter(pages))]
                    self.send(200,page.encode(),'text/html; charset=utf-8');return
                if path.startswith(('/stroke-draft/','/draft-crop/')):
                    from . import manual_strokes
                    token=path.split('/')[-1]
                    with lock:
                        item=pages.get(token)
                        if not item or item[0]!='draft':raise ValueError('STALE_DRAFT')
                    _,row,payload,_scope=item
                    if path.startswith('/draft-crop/'):
                        self.send(200,manual_strokes.thumbnail_bytes(root,row),'image/png')
                    else:
                        self.send(200,manual_strokes.render(row,token,payload['revision'],draft=True).encode(),'text/html; charset=utf-8')
                    return
                if path.startswith('/stroke-result/'):
                    from .stroke_trials import result_page
                    self.send(200,result_page(root,path.split('/')[-1]).encode(),'text/html; charset=utf-8')
                    return
                if path.startswith('/stroke-picture/'):
                    from .stroke_trials import preview
                    _,_,run,filename=path.split('/')
                    self.send(200,preview(root,run,filename),'image/png')
                    return
                if path.startswith(('/strokes/','/stroke-crop/','/stroke-trial/')):
                    from . import manual_strokes
                    from .global_styles import revision
                    route,key=path[1:].split('/',1)
                    row=manual_strokes.active_row(root,unquote(key))
                    version=revision([row])
                    if route=='stroke-crop':
                        if url.query!=version:raise ValueError('STALE_CROP')
                        self.send(200,manual_strokes.thumbnail_bytes(root,row),'image/png')
                        return
                    token=secrets.token_urlsafe(32)
                    with lock:
                        pages[token]=(route,row['id'],version)
                        if len(pages)>128:del pages[next(iter(pages))]
                    if route=='stroke-trial':
                        from .stroke_trials import setup_page
                        page=setup_page(root,row,token)
                    else:
                        page=manual_strokes.render(row,token,version)
                    self.send(200,page.encode(),'text/html; charset=utf-8')
                    return
                if path=='/global':
                    from .global_styles import render as render_styles
                    with lock:
                        token=secrets.token_urlsafe(32)
                        pages[token]=('global',[])
                        if len(pages)>128:del pages[next(iter(pages))]
                    self.send(200,render_styles(root,token).encode(),'text/html; charset=utf-8')
                    return
                if path=='/':
                    view={'view=approved':'approved','view=grouped':'grouped'}.get(url.query,'pending')
                    with lock:
                        if view=='grouped':
                            paths=[root/'registry.json',root/'review-group-evidence.json']
                            version=tuple(item.stat().st_mtime_ns if item.exists() else 0 for item in paths)
                            if cache.get('version')!=version:
                                cache.update(version=version,groups=group_samples(root))
                            groups=cache['groups']
                        else:
                            state='APPROVED' if view=='approved' else 'PENDING'
                            rows=[row for row in _registry(root)['items'].values()
                                  if row['status']==state and not row.get('replacement_id')]
                            groups=_position_groups(rows)
                        token=secrets.token_urlsafe(32)
                        pages[token]=(view,groups)
                        if len(pages)>128:
                            del pages[next(iter(pages))]
                    self.send(200,render(groups,token,view).encode(),'text/html; charset=utf-8')
                    return
                kind,_,identifier=path[1:].partition('/')
                if kind in {'sample','context','original'}:
                    row=_registry(root)['items'].get(unquote(identifier))
                    if row and row['status'] in ('PENDING','APPROVED'):
                        if kind=='sample':
                            self.send(200,_sample(root,row).read_bytes(),'image/png');return
                        if kind=='original':
                            digest=row['source_sha256']
                            source=find_originals(root,{digest}).get(digest)
                            if source is not None:
                                with Image.open(source) as original:
                                    preview=original.convert('RGB')
                                preview.thumbnail((1500,1500))
                                output=BytesIO()
                                preview.save(output,format='PNG')
                                self.send(200,output.getvalue(),'image/png');return
                        if row.get('context'):
                            candidate=(root/row['context']).resolve()
                            if kind=='context' and candidate.is_relative_to(root.resolve()) and candidate.is_file():
                                self.send(200,candidate.read_bytes(),'image/jpeg');return
                self.json(404,dict(error='样本已处理或不可用。'))
            except (OSError,ValueError,KeyError,TypeError):
                self.json(409,dict(error='样式库无法核对，请重新打开审核工具。'))

        def do_POST(self):
            if (self.path not in ('/save','/global-save','/stroke-prepare','/stroke-save','/stroke-trial-start','/stroke-trial-resume') or self.headers.get('Host')!=self._host()
                    or self.headers.get('Origin')!='http://'+self._host()
                    or self.headers.get_content_type()!='application/json'):
                self.json(403,dict(error='请从本机确认页保存。'));return
            try:
                size=int(self.headers.get('Content-Length','0'))
                limit={'/stroke-save':350000, '/stroke-trial-start':34*1024*1024}.get(self.path,65536)
                if not 0<size<=limit:
                    raise ValueError()
                value=json.loads(self.rfile.read(size))
                if self.path in ('/stroke-trial-start','/stroke-trial-resume'):
                    from . import stroke_trials as trials
                    token=self.headers.get('X-Review-Token')
                    with lock:
                        if not isinstance(value,dict) or pages.get(token)!=('stroke-trial',value.get('key'),value.get('version')):
                            raise ValueError('INVALID_PAGE')
                    try:
                        if self.path=='/stroke-trial-start':
                            run=trials.start(root,value['key'],value['version'],value['cases'])
                        else:
                            run=value['run']
                            previous=trials.read_run(root,run)
                            from .manual_strokes import active_row
                            from .global_styles import revision
                            if previous['key']!=value['key'] or previous['version']!=revision([active_row(root,value['key'])]):
                                raise ValueError('标注已变更，请开始新复测')
                            if previous['status']!='已完成':
                                trials.launch(root,run)
                    except ValueError as exc:
                        self.json(409,dict(error=str(exc)));return
                    self.json(200,dict(run=run));return
                if self.path=='/stroke-prepare':
                    from .global_styles import save
                    with lock:
                        scope=pages.get(self.headers.get('X-Review-Token'))
                        if not scope or scope[0] not in ('global','confirm'):raise ValueError('INVALID_PAGE')
                        key=scope[1] if scope[0]=='confirm' else None
                        row=save(root,value,draft=True,row_key=key)
                        token=secrets.token_urlsafe(32)
                        pages[token]=('draft',row,value,scope)
                        if len(pages)>128:del pages[next(iter(pages))]
                    self.json(200,dict(url='/stroke-draft/'+token));return
                if self.path=='/stroke-save':
                    from . import manual_strokes
                    next_url=None
                    with lock:
                        token=self.headers.get('X-Review-Token')
                        item=pages.get(token)
                        if not isinstance(value,dict) or not item:raise ValueError('INVALID_PAGE')
                        if item[0]=='draft' and item[1]['id']==value.get('key') and item[2]['revision']==value.get('version'):
                            from .global_styles import save
                            from .watermark_workspace import next_confirmation
                            scope=item[3]
                            key=scope[1] if scope[0]=='confirm' else None
                            if key is not None:
                                next_url=next_confirmation(root,key,scope[2])
                            count=save(root,item[2],brush_bits=value['bits'],row_key=key)
                        elif item==('strokes',value.get('key'),value.get('version')):
                            count=manual_strokes.save(root,value['key'],value['version'],value['bits'])
                        else:raise ValueError('INVALID_PAGE')
                        del pages[token]
                    self.json(200,dict(saved=True,pixels=count,**({'next_url':next_url} if next_url else {})))
                    return
                if self.path=='/global-save':
                    from .global_styles import save
                    from .watermark_workspace import next_confirmation
                    with lock:
                        token=self.headers.get('X-Review-Token')
                        scope=pages.get(token)
                        if not scope or scope[0] not in ('global','confirm'):raise ValueError('INVALID_PAGE')
                        key=scope[1] if scope[0]=='confirm' else None
                        next_url=None
                        if key is not None:
                            edits=value['edits']
                            if not isinstance(edits,dict) or set(edits)!={key} or not isinstance(edits[key],dict):
                                raise ValueError('INVALID_SELECTION')
                            if edits[key].get('action') in ('active','keep','rejected'):
                                next_url=next_confirmation(root,key,scope[2])
                        save(root,value,row_key=key)
                        del pages[token]
                    self.json(200,dict(saved=True,**({'next_url':next_url} if next_url else {})))
                    return
                if not isinstance(value,dict) or not isinstance(value.get('choices'),dict):
                    raise ValueError()
                incomplete=value.get('incomplete',[])
                crops=value.get('crops',{})
                if (not isinstance(incomplete,list) or not all(isinstance(item,str) for item in incomplete)
                        or not isinstance(crops,dict)):
                    raise ValueError()
                with lock:
                    snapshot=pages.get(self.headers.get('X-Review-Token'))
                    if snapshot is None:
                        self.json(409,dict(error='审核页已过期，请刷新后重试。'));return
                    view,groups=snapshot
                    keys={'g'+str(index):rows for index,rows in enumerate(groups)}
                    members={row['id']:row for group in groups for row in group}
                    individual={unquote(item) for item in incomplete}|{unquote(item) for item in crops}
                    if not individual.issubset(members):
                        raise ValueError()
                    actions={}
                    for key,action in value['choices'].items():
                        if key not in keys or action not in ('REMOVE_TEXT','KEEP','REJECT','INCOMPLETE'):
                            raise ValueError()
                        rows=keys[key]
                        if action=='INCOMPLETE' and view!='grouped':
                            rows=rows[:1]
                        actions.update((row['id'],action) for row in rows)
                    actions.update((item,'INCOMPLETE') for item in individual)
                    decisions=[dict(id=item,action=action,sample_sha256=members[item]['sample_sha256'])
                               for item,action in actions.items()]
                    for decision in decisions:
                        key=quote(decision['id'],safe='')
                        if key in crops:
                            decision['bbox']=crops[key]
                    reviewed=({item:review_revision(members[item]) for item in actions}
                              if view=='approved' else None)
                    result=apply_review_data(dict(schema='watermark-library-review/v1',
                                                  reviewer='本机确认',decisions=decisions),root,reviewed=reviewed)
                    if result['updated']:
                        del pages[self.headers['X-Review-Token']]
                response=dict(groups=len(value['choices']),updated=len(result['updated']))
                if view=='approved':
                    response['reviewed']={quote(row['id'],safe=''):review_revision(row)
                                          for row in result['updated'] if row['status']=='APPROVED'}
                if result['recropped'] or result['recrop_errors']:
                    response.update(recropped=result['recropped'],recrop_errors=[
                        dict(error,label=members[error['id']]['label']) for error in result['recrop_errors']])
                self.json(200,response)
            except (OSError,ValueError,KeyError,TypeError):
                self.json(409,dict(error='保存未完成。请刷新后重试，已由其他窗口处理的样本不会被覆盖。'))

    class LocalReviewServer(ThreadingHTTPServer):
        def server_bind(self):
            import socket
            if hasattr(socket,'SO_EXCLUSIVEADDRUSE'):
                self.allow_reuse_address=False
                self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
            super().server_bind()
    return LocalReviewServer(('127.0.0.1',port),Handler)


def serve_review(*,open_browser=False,pending_item=None):
    import webbrowser
    from urllib.request import urlopen

    from .watermark_events import recover
    from .job_manager import atomic_json
    from .global_styles import read
    root=library_root()
    recover(root)
    dest='/watermarks/confirm/'+quote(pending_item,safe='') if pending_item else '/watermarks'
    address=root/'immediate'/'listener.json'
    def compatible(port):
        if type(port) is not int or not 1<=port<=65535:return False
        try:
            with urlopen(f'http://127.0.0.1:{port}/capabilities',timeout=2) as reply:
                return json.load(reply)==dict(immediate_watermark_review=REVIEW_VERSION,library=str(root))
        except (OSError,ValueError):
            return False
    for port in dict.fromkeys((read(address,{}).get('port'),PORT)):
        if compatible(port):
            if open_browser:webbrowser.open(f'http://127.0.0.1:{port}'+dest)
            return 0
    try:
        server=review_server()
    except OSError:
        # Leave older open annotation tabs intact while offering the updated editor.
        server=review_server(port=0)
    with server:
        address.parent.mkdir(exist_ok=True,parents=True)
        atomic_json(address,dict(port=server.server_port))
        from .watermark_review_queue import review_entry
        review_entry(root)
        if open_browser:webbrowser.open(f'http://127.0.0.1:{server.server_port}'+dest)
        server.serve_forever()
    return 0
