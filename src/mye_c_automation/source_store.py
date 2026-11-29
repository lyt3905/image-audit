"""Resolve supplier identity from catalog metadata, independently of the selling account's shop."""
from contextlib import closing
import re
import sqlite3
from urllib.parse import parse_qs, urlsplit

from .global_styles import source_store_name


def resolve_store(product, jobs, account):
    name=source_store_name(product)
    try:
        url=urlsplit(product.get('sourceUrl') or '')
        host=(url.hostname or '').lower()
    except ValueError:
        return name
    platform=next((p for domain,p in (('taobao.com','taobao'),('tmall.com','tmall'),
                    ('aliexpress.com','aliexpress'),('1688.com','1688'))
                   if host==domain or host.endswith('.'+domain)),None)
    if not platform or not account:
        return name
    params=parse_qs(url.query)
    keys=set()
    for field in ('sellerId','shopId','storeId'):
        value=product.get('source'+field[0].upper()+field[1:]) or next(iter(params.get(field,[])),None)
        if value and str(value).isdigit():
            keys.add(f'{platform}/{field}/{value}')
    path_store=re.fullmatch(r'/store/(\d+)/?',url.path) if platform=='aliexpress' else None
    if path_store:
        keys.add(f'{platform}/storeId/{path_store[1]}')
    shop_host=re.fullmatch(r'shop(\d+)\.(?:taobao|tmall)\.com',host)
    if shop_host:
        keys.add(f'{platform}/shopId/{shop_host[1]}')
    identities=sorted(keys)
    item=product.get('sourceId')
    if not item:
        item=next(iter(params.get('id',[])),None) if url.path=='/item.htm' else None
        match=re.fullmatch(r'/(?:item|offer)/(\d+)\.html',url.path)
        if match:
            item=match[1]
    if item and str(item).isdigit():
        keys.add(f'{platform}/item/{item}')
    if not keys:
        return name
    with closing(sqlite3.connect(jobs/'source-stores.sqlite',timeout=30)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS stores(account TEXT, key TEXT, name TEXT, PRIMARY KEY(account,key,name))')
        if name:
            db.executemany('INSERT OR IGNORE INTO stores VALUES(?,?,?)',[(account,key,name) for key in keys])
            return name
        owners={row[0] for key in keys for row in db.execute('SELECT name FROM stores WHERE account=? AND key=?',(account,key))}
    if owners:
        return owners.pop() if len(owners)==1 else ''
    if identities:
        platform,field,value=identities[0].split('/')
        return f'{platform} {field[:-2].lower()} {value}'
    return ''
