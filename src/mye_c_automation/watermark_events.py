"""Durable approval events shared by the review UI and the scoped recheck worker."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path

from .account_coordination import account_lock
from .paths import config_root, data_root


@contextmanager
def database(root):
    folder = root/'immediate'
    folder.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(folder/'events.sqlite',timeout=30)) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS intents(version TEXT PRIMARY KEY,style TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS approvals(version TEXT PRIMARY KEY, style TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS contexts(id TEXT PRIMARY KEY, data TEXT NOT NULL, config TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS queue(context TEXT, version TEXT, generation INTEGER, done INTEGER DEFAULT 0,
                outcome TEXT, PRIMARY KEY(context,version));
            CREATE TABLE IF NOT EXISTS notices(id TEXT PRIMARY KEY, pid INTEGER, store TEXT, shown INTEGER DEFAULT 0);
        """)
        yield db


def launch(root, action, identity=''):
    folder = root/'immediate'
    with (folder/'worker.log').open('ab') as log:
        try:
            subprocess.Popen([sys.executable,'-B','-m','mye_c_automation.watermark_events',action,str(root),identity],
                             stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,
                             env=dict(os.environ,MYEC_WATERMARK_LIBRARY=str(root)),creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        except OSError as exc:
            # The event remains pending and the next review launch resumes it.
            log.write(f'{action}: {exc}\n'.encode('utf-8'))


def register(db, data, config):
    data,config = str(Path(data).resolve()),str(Path(config).resolve())
    identity = hashlib.sha256(json.dumps([data,config]).encode()).hexdigest()
    db.execute('INSERT OR IGNORE INTO contexts VALUES(?,?,?)',(identity,data,config))
    return identity


def enqueue(db, context, version):
    db.execute("""INSERT INTO queue(context,version,generation) VALUES(?,?,1)
                  ON CONFLICT(context,version) DO UPDATE SET generation=generation+1,outcome=NULL""",(context,version))


def prepare(root,rows):
    if rows:
        with database(root) as db:
            db.executemany('INSERT OR IGNORE INTO intents VALUES(?,?)',
                           [(r['approval_version'],r['id']) for r in rows])


def approved(root, rows):
    versions = [(r['approval_version'],r['id']) for r in rows if r.get('status')=='active' and r.get('approval_version')]
    if not versions:
        return
    with database(root) as db:
        # Pick up waiting jobs from installations predating event registration.
        if (root.resolve()==config_root(use_environment=False)/'watermark-library'
                and (data_root()/'ledger'/'scheduled-image-audit.json').is_file()):
            register(db,data_root(),config_root())
        contexts = list(db.execute('SELECT id FROM contexts'))
        for version,style in versions:
            db.execute('INSERT OR IGNORE INTO approvals VALUES(?,?)',(version,style))
            for (context,) in contexts:
                enqueue(db,context,version)
            db.execute('DELETE FROM intents WHERE version=?',(version,))
    wake(root)


def waiting(root, data, config, job):
    from .global_styles import read
    current = {r.get('approval_version') for r in read(root/'global-style-decisions.json',{}).values() if r.get('status')=='active'}
    seen = {r.get('approval_version') for r in job.get('global_style_rules',[])}
    with database(root) as db:
        context = register(db,data,config)
        for (version,) in db.execute('SELECT version FROM approvals'):
            if version in current and version not in seen:
                enqueue(db,context,version)
    wake(root)


def wake(root):
    if not (root/'immediate'/'events.sqlite').exists():
        return
    with database(root) as db:
        contexts = list(db.execute('SELECT DISTINCT context FROM queue WHERE generation>done'))
    for (context,) in contexts:
        launch(root,'dispatch',context)


def recover(root):
    if not (root/'immediate'/'events.sqlite').exists():
        return
    from .global_styles import read
    with account_lock(root,directory=root/'.locks'), database(root) as db:
        current = read(root/'global-style-decisions.json',{})
        restore = []
        for version,key in list(db.execute('SELECT version,style FROM intents')):
            row = current.get(key,{})
            if row.get('status')=='active' and row.get('approval_version')==version:
                restore.append(row)
            else:
                db.execute('DELETE FROM intents WHERE version=?',(version,))
    if restore:
        approved(root,restore)
    else:
        wake(root)
    with database(root) as db:
        unread = db.execute('SELECT 1 FROM notices WHERE shown=0 LIMIT 1').fetchone()
    if unread:
        launch(root,'notify')


def history(root, *, style=None):
    path=root/'immediate'/'events.sqlite'
    if not path.is_file():
        return []
    sql = """SELECT approvals.style,version,generation,done,outcome FROM queue JOIN approvals USING(version)"""
    args=()
    if style is not None:
        sql+=' WHERE approvals.style=?'
        args=(style,)
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
        rows=list(db.execute(sql+' ORDER BY approvals.rowid DESC,context',args))
    return [dict(style=k,version=v,complete=g==done,outcome=json.loads(o) if o else {}) for k,v,g,done,o in rows]


def status(root,style):
    return [{k:v for k,v in row.items() if k!='style'} for row in history(root,style=style)]


def discovered(root, rows, pid):
    if not rows:
        return
    with database(root) as db:
        for row in rows:
            db.execute('INSERT OR IGNORE INTO notices(id,pid,store) VALUES(?,?,?)',(row['id'],pid,row.get('source_store','')))
        unread = db.execute('SELECT 1 FROM notices WHERE shown=0 LIMIT 1').fetchone()
    if unread:
        launch(root,'notify')


def dispatch(root, identity, runner=None):
    from .scheduled_audit import run_scheduled_audit
    runner = runner or run_scheduled_audit
    # A save can overlap a normal audit or another save. Keep the durable generation
    # until that exact generation has been examined under the scheduler's own lock.
    with account_lock('event-'+identity,directory=root/'immediate',timeout=300):
        while True:
            with database(root) as db:
                context = db.execute('SELECT data,config FROM contexts WHERE id=?',(identity,)).fetchone()
                pending = list(db.execute('SELECT version,generation,outcome FROM queue WHERE context=? AND generation>done',(identity,)))
                batch = {version:generation for version,generation,_ in pending}
            if not batch or not context:
                return
            previous = {v:json.loads(value) if value else {} for v,_,value in pending}
            receipts = {v:o.get('items',{}) for v,o in previous.items()}
            processed = {v:set(o.get('processed',[])) for v,o in previous.items()}
            # A newly joined style must still see products examined by an earlier batch.
            seen = set.intersection(*processed.values())
            shared = any(o.get('attribution')=='batch' for o in previous.values())
            while True:
                try:
                    result = runner(data_dir=context[0],config_dir=context[1],run_now=True,
                                    approval_versions=list(batch),skip_rechecked=tuple(seen))
                except (ValueError,OSError,RuntimeError) as exc:
                    result=dict(status='ERROR',reason=str(exc))
                if result['status']=='ALREADY_RUNNING':
                    time.sleep(2)
                    continue
                handled = {i['pid'] for i in result.get('items',[])}
                if result['status']=='OK':
                    seen.update(handled)
                    for checked in processed.values():
                        checked.update(handled)
                attribution=result.get('approval_sources')
                for item in result.get('items',[]):
                    pid=str(item['pid'])
                    for version in batch:
                        scope=None if attribution is None else attribution.get(version,{}).get(pid,[])
                        if scope==[]:continue
                        receipt=receipts[version].get(pid,{})
                        receipt.update({k:item[k] for k in ('status','job_id') if k in item})
                        if 'watermark_recheck' in item:
                            receipt.setdefault('watermark_recheck',{}).update({k:v for k,v in item['watermark_recheck'].items() if scope is None or k in scope})
                        receipts[version][pid]=receipt
                        if scope is None and len(batch)>1:shared=True
                finished = result['status']=='OK' and not handled
                with database(root) as db:
                    for version,generation in batch.items():
                        rows=receipts[version]
                        detail=dict(status=result['status'],pids=sorted(map(int,rows)),items=rows,reason=result.get('reason'),
                                    attribution='batch' if shared else 'style',approval_versions=list(batch))
                        if not finished:
                            detail['processed']=sorted(processed[version])
                        # Checkpoint each poll. A newer save may already own the queue row.
                        db.execute('''UPDATE queue SET outcome=?, done=CASE WHEN ? THEN generation ELSE done END
                                      WHERE context=? AND version=? AND generation=?''',
                                   (json.dumps(detail),finished,identity,version,generation))
                if result['status']!='OK':
                    return
                if finished:
                    break


def show_notices(root):
    import tkinter as tk
    from tkinter import ttk
    from .watermark_review_web import serve_review
    from .global_styles import inventory
    with account_lock('watermark-notification',directory=root/'immediate',timeout=0):
        window = tk.Tk()
        window.withdraw()
        window.title('图片审核 · 新水印')
        window.attributes('-topmost',True)
        label = ttk.Label(window,padding=16,wraplength=400)
        label.pack()
        open_requested = []
        def refresh():
            with database(root) as db:
                pending = list(db.execute('SELECT id,pid,store FROM notices WHERE shown=0 ORDER BY rowid'))
            if pending:
                active = {r['id'] for r in inventory(root) if r['status']=='review'}
                rows = [(key,pid,store) for key,pid,store in pending if key in active]
                if rows:
                    key,pid,store = rows[0]
                    label.configure(text=f'发现 {len(rows)} 处待标注的店铺水印。\n商品 {pid} · {store or "来源店铺待确认"}\n打开原图，框选完整水印并保存。')
                    open_requested[:]=[key]
                    window.deiconify()
                    window.update_idletasks()
                    window.lift()
                with database(root) as db:
                    db.executemany('UPDATE notices SET shown=1 WHERE id=?',[(v[0],) for v in pending])
            if not open_requested:
                window.destroy()
                return
            window.after(1500,refresh)
        clicked = []
        def open_editor():
            clicked.extend(open_requested)
            window.destroy()
        ttk.Button(window,text='打开标注页',command=open_editor).pack(pady=5)
        ttk.Button(window,text='稍后处理',command=window.destroy).pack(pady=5)
        refresh()
        if open_requested:
            window.mainloop()
    if clicked:
        serve_review(open_browser=True,pending_item=clicked[0])


if __name__=='__main__':
    action, folder, key = sys.argv[1:]
    if action=='dispatch':
        dispatch(Path(folder),key)
    elif action=='notify':
        try:
            show_notices(Path(folder))
        except TimeoutError:
            pass
