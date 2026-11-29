"""Operator-facing discovery, confirmation and recheck views of the shared library."""
from html import escape
import json
from pathlib import Path
from urllib.parse import quote, urlencode

from .global_styles import inventory, revision
from .watermark_library import _registry
from . import watermark_events

ASSETS = Path(__file__).with_name('assets')
STAGES = {'pending':'发现新水印','active':'已确认样式','rechecks':'重审记录'}
PAGE_SIZE = 12


def text(value):
    return escape(str(value), quote=True)


def url(key,filters=None):
    return '/watermarks/confirm/'+quote(key,safe='')+('?' + urlencode(filters) if filters else '')


def queue_filters(params):
    return {key:params[key] for key in ('kind','q','store') if params.get(key)}


def state(row):
    if row['status']=='review':
        return 'historical' if row['historical'] else 'pending'
    return row['status']


def layout(title,stage,body):
    nav = ''.join(f'<a href="/watermarks?stage={k}"'+(' aria-current="page"' if k==stage else '')+f'>{v}</a>' for k,v in STAGES.items())
    css=(ASSETS/'global-workspace.css').read_text(encoding='utf-8')
    return (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{text(title)} · 图片审核</title><style>{css}</style></head><body><header><div class="top"><span class="brand"><i aria-hidden="true"></i>商品图片审核</span>'
            f'<nav aria-label="水印审核流程">{nav}</nav></div></header><main>{body}</main></body></html>')


def pager(page,total,params):
    pages=max(1,(total+PAGE_SIZE-1)//PAGE_SIZE)
    links=[]
    for n,label in [(page-1,'上一页'),(page+1,'下一页')]:
        if 1<=n<=pages:
            links.append(f'<a class="button quiet" href="/watermarks?{text(urlencode(dict(params,page=n)))}">{label}</a>')
    return f'<footer><span>第 {page} / {pages} 页</span>{"".join(links)}</footer>'


def product_id(registry,row):
    return (registry[row['sample']].get('origin') or {}).get('pid') or ''


def matching_rows(rows,registry,selected,query,store):
    group=[row for row in reversed(rows) if state(row)==selected]
    filtered=[row for row in group if (not store or store==(row.get('source_store') or '-')) and
              (not query or query.casefold() in f"{row['label']} {row.get('source_store','')} {product_id(registry,row)}".casefold())]
    return group,filtered


def review_groups(root,filtered,selected):
    groups=[[row] for row in filtered]
    if selected=='pending' and filtered:
        from .watermark_review_groups import group_samples
        by_id={row['id']:row for row in filtered}
        groups=[]
        grouped=set()
        for members in group_samples(root):
            present=[by_id[item['id']] for item in members if item['id'] in by_id]
            if present:
                groups.append(present)
                grouped.update(row['id'] for row in present)
        groups.extend([row] for row in filtered if row['id'] not in grouped)
    return groups


def next_confirmation(root,key,filters):
    rows=inventory(root)
    current=next((row for row in rows if row['id']==key),None)
    if current is None or current['status']!='review':
        return None
    if current['historical']:
        filters=dict(filters,kind='historical')
    selected='historical' if filters.get('kind')=='historical' else 'pending'
    registry=_registry(root)['items']
    _,filtered=matching_rows(rows,registry,selected,filters.get('q','').strip()[:160],filters.get('store',''))
    keys=[row['id'] for group in review_groups(root,filtered,selected) for row in group]
    if key in keys:
        index=keys.index(key)
        keys=keys[index+1:]+keys[:index]
    return url(keys[0],filters) if keys else '/watermarks?'+urlencode(dict(stage='pending',**filters))


def queue_page(root, params):
    stage=params.get('stage','pending')
    if stage=='rechecks':
        return rechecks_page(root,params)
    stage=stage if stage in STAGES else 'pending'
    registry=_registry(root)['items']
    query=params.get('q','').strip()[:160]
    stores=params.get('store','')
    kind=params.get('kind','')
    filters=queue_filters(dict(kind=kind,q=query,store=stores))
    selected='historical' if stage=='pending' and kind=='historical' else kind if stage=='active' and kind in ('rejected','keep') else stage
    group,filtered=matching_rows(inventory(root),registry,selected,query,stores)
    owners=sorted({r.get('source_store','') for r in group})
    owner_options=''.join(f'<option value="{text(owner or "-")}"'+(' selected' if stores==(owner or '-') else '')+f'>{text(owner or "来源待确认")}</option>' for owner in owners)
    groups=review_groups(root,filtered,selected)
    page_number=params.get('page','1')
    page=max(1,min(int(page_number) if page_number.isascii() and page_number.isdigit() and len(page_number)<8 else 1,
                   (len(groups)+PAGE_SIZE-1)//PAGE_SIZE))
    subtitle='核对识图发现的店铺标记，圈选需要去除的部分。' if stage=='pending' else '查看已确认的图样、适用范围和笔画标注。'
    kinds=[('','新发现'),('historical','历史待复核')] if stage=='pending' else [('','已确认去除'),('keep','官方标识保留'),('rejected','已排除')]
    tabs=''.join(f'<a class="chip" href="/watermarks?{text(urlencode(dict(stage=stage,kind=k)))}"'+(' aria-current="true"' if kind==k else '')+f'>{label}</a>' for k,label in kinds)
    body=f'<div class="heading"><div><h1>{STAGES[stage]}</h1><p>{subtitle}</p></div></div><section class="panel"><div class="filters"><div class="chips">{tabs}</div><form action="/watermarks"><input type="hidden" name="stage" value="{stage}"><input type="hidden" name="kind" value="{text(kind)}"><select aria-label="来源店铺" name="store"><option value="">全部店铺</option>{owner_options}</select><input type="search" name="q" aria-label="搜索候选" placeholder="商品编号、店铺或水印" value="{text(query)}"><button>筛选</button></form></div>'
    body+=f'<div class="listcap">{"待核对" if stage=="pending" else "样式记录"}<span>{len(groups)} 组 · {len(filtered)} 个位置</span></div>'
    cards=[]
    for members in groups[(page-1)*PAGE_SIZE:page*PAGE_SIZE]:
        row=members[0]
        store=row.get('source_store') or '来源店铺待确认'
        category='待手动框选' if row.get('needs_box') and selected=='pending' else {'pending':'新发现','historical':'待复核','active':'已确认','rejected':'已排除','keep':'保留'}[selected]
        pid=product_id(registry,row)
        meta='商品 '+str(pid) if pid else row['label']
        scope='仅原图' if row.get('source_only') else '已标笔画' if row.get('manual_strokes') else '已确认范围'
        cards.append(f'<a class="card" href="{text(url(row["id"],filters))}"><div class="thumb"><img loading="lazy" src="/sample/{quote(row["sample"],safe="")}" alt="候选水印裁片"></div>'
                     f'<div class="identity"><strong>{text(store)}</strong><small>{text(meta)}</small></div><span class="tag {selected}">{category}</span>'
                     f'<span class="scope">{text(scope) if selected=="active" else ""}</span><span class="go">{"确认水印" if stage=="pending" else "查看样式"} <b>→</b></span></a>')
        if len(members)>1:
            links=' · '.join(f'<a href="{text(url(other["id"],filters))}">{text(product_id(registry,other) or other["label"])}</a>' for other in members[1:])
            cards.append(f'<details class="batch-note"><summary>同款 {len(members)} 个样本</summary><p>{links}</p></details>')
    body+=''.join(cards) or '<div class="empty">当前筛选下没有水印记录。</div>'
    body+=pager(page,len(groups),dict(stage=stage,kind=kind,q=query,store=stores))+'</section>'
    return layout(STAGES[stage],stage,body)


def rechecks_page(root,params):
    key=params.get('item','')
    events=watermark_events.history(root,style=key or None)
    labels={r['id']:(r.get('source_store') or r['label']) for r in inventory(root)}
    body='<div class="heading"><div><h1>重审记录</h1><p>保存样式后的派单、商品结果和图片回读。</p></div><a class="button quiet" href="">刷新记录</a></div>'
    if key:body+=f'<p>当前样式 · {text(labels.get(key,key))}　<a href="/watermarks?stage=rechecks">查看全部</a></p>'
    page_arg=params.get('page','1')
    page=max(1,min(int(page_arg) if page_arg.isascii() and page_arg.isdigit() and len(page_arg)<8 else 1,(len(events)+PAGE_SIZE-1)//PAGE_SIZE))
    for event in events[(page-1)*PAGE_SIZE:page*PAGE_SIZE]:
        outcome=event['outcome']
        status='派单完成' if event['complete'] else '等待恢复' if outcome.get('status') not in (None,'OK') else '等待处理'
        items=outcome.get('items',{})
        details=[]
        for pid in outcome.get('pids',[]):
            item=items.get(str(pid),{})
            reports=item.get('watermark_recheck',{}).values()
            verified=sum(v.get('publication')=='CANDIDATE_VERIFIED' and v.get('removal') in ('REMOVED','PARTIALLY_REMOVED') for v in reports)
            wording=f'{verified} / {len(reports)} 张回读确认采用修后图' if reports else '无图片级回读记录'
            details.append(f'<li><b>商品 {text(pid)}</b><span>{wording}</span></li>')
        if outcome.get('reason') and not event['complete'] and details:
            details.append('<li>'+text(outcome['reason'])+'</li>')
        if not details:
            details.append('<li>'+('当前没有匹配的等待图片。' if event['complete'] else text(outcome.get('reason') or '等待执行器处理。'))+'</li>')
        label=labels.get(event['style'],event['style'])
        batch_note='<p class="batch-note">本次合并处理了多个样式，以下为同批商品回执。</p>' if outcome.get('attribution')!='style' and len(outcome.get('approval_versions',[]))>1 else ''
        if outcome and 'approval_versions' not in outcome:
            batch_note='<p class="batch-note">历史批次回执，未记录逐样式归属。</p>'
        body+=f'<section class="panel receipt"><div class="listcap"><a href="{text(url(event["style"]))}">{text(label)}</a><span class="tag">{status}</span></div>{batch_note}<ul>{"".join(details)}</ul></section>'
    if not events:
        message='已确认的样式暂无派单记录。' if key and key in labels else '暂无派单记录。确认水印后，已登记的待审商品会在这里显示重审结果。'
        body+=f'<section class="panel empty">{message}</section>'
    else: body+=pager(page,len(events),dict(stage='rechecks',item=key))
    return layout('重审记录','rechecks',body)


def confirmation(root,key,token,filters=None):
    row=next((r for r in inventory(root) if r['id']==key),None)
    if row is None: raise ValueError('样式不存在')
    original=_registry(root)['items'][row['sample']]
    hint=original.get('watermark_text_hint','')
    owner_note=f'<p>原图可辨字样：{text(hint)}。请核对来源店铺。</p>' if hint and not row.get('source_store') else ''
    pid=(original.get('origin') or {}).get('pid')
    owner=row.get('source_store') or ''
    pending=row['status']=='review'
    stage='pending' if pending else 'active'
    title='确认水印' if pending else '样式详情'
    status={'active':'已确认','review':'待确认','rejected':'已排除','keep':'已确认保留'}[row['status']]
    options={'text':'文字','horizontal':'横向文字','diagonal_down':'向右下倾斜的文字','diagonal_up':'向右上倾斜的文字','graphic':'图案','text_and_graphic':'文字和图案'}
    selects=''.join(f'<option value="{k}"'+(' selected' if row['reading_target']==k else '')+f'>{v}</option>' for k,v in options.items())
    ident=quote(key,safe='')
    form=dict(key=key,revision=revision([row]),token=token,bbox=row['bbox'],pending=pending,needsBox=bool(row.get('needs_box')))
    actions=(f'<button id="approve" class="primary" disabled>确认去除并重审</button><button id="brush" disabled>涂画笔画后确认</button><button id="keep">官方标识，保留</button><button id="reject" class="link">排除此候选</button>' if pending else
             (f'<a class="button primary" href="/strokes/{ident}">编辑笔画</a><a class="button" href="/watermarks?stage=rechecks&amp;item={ident}">查看重审记录</a>' if row['status']=='active' else '')+f'<a class="button quiet" href="/global?view={"active" if row["status"]=="active" else "rejected"}&amp;item={ident}">管理样式</a>')
    back=text('/watermarks?'+urlencode(dict(stage=stage,**(filters or {}))))
    body=f"""<a class="back" href="{back}">← {STAGES[stage]}</a><div class="heading"><div><h1>{title}</h1><p>{text(owner or '来源店铺待确认')}<span class="dot">·</span>{text('商品 '+str(pid) if pid else row['label'])}</p></div><span class="tag {stage}">{status}</span></div>
    <div class="split"><section class="panel original"><div class="listcap">商品原图 <span>{'未定位，请在原图上手动框选水印' if row.get('needs_box') and pending else '拖动重框可调整范围' if pending else '已记录范围'}</span></div>
    <div class="art"><div id="frame"><img id="photo" draggable="false" alt="商品原图" src="/original/{quote(row['sample'],safe='')}"><div id="box"></div></div></div>
    <div class="imagefoot"><span id="dims"></span>{'<button id="reset" class="link">还原候选框</button>' if pending else ''}</div></section>
    <section class="panel side"><h2>选区预览</h2><div class="preview"><canvas id="crop"></canvas></div><fieldset {'disabled' if not pending else ''}>
    <label>来源店铺<input id="owner" maxlength="160" value="{text(owner)}" placeholder="填写来源店铺"></label>{owner_note}
    <label>审核对象<select id="target">{selects}</select></label>
    <label>适用范围<select id="scope"><option value="source">仅这张原图</option><option value="store" {'selected' if (pending and not row.get('needs_box')) or (not pending and not row['source_only']) else ''}>跨店同款水印</option></select></label>
    </fieldset><div class="actions">{actions}</div><p id="feedback" role="status"></p></section></div>"""
    script=(ASSETS/'global-confirm.js').read_text(encoding='utf-8')
    body+='<script>const form='+json.dumps(form).replace('<',r'\u003c')+';\n'+script+'</script>'
    return layout(title,stage,body)
