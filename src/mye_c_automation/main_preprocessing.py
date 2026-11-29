"""Bounded first-main reference deletion and local image evidence."""
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import json

FIELD='main_reference_cleanup'
CONTENT_RECIPE='main-reference-cleanup/v2'
IMAGE_POOLS=('main','detail','sku')
SKU_IMAGE_FIELDS=('skuImageUrl','imageUrl','image')


def _reference_urls(product):
    from mye_c_automation.description_images import body_image_nodes
    images=product.get('images') or {}
    urls=[url for pool in IMAGE_POOLS for url in images.get(pool) or []]
    urls.extend(sku.get(field) for sku in product.get('skus') or [] for field in SKU_IMAGE_FIELDS)
    urls.extend(row['url'] for row in body_image_nodes(product.get('descriptionJson')))
    return list(dict.fromkeys(url for url in urls if isinstance(url,str) and url))


def _image_fingerprints(data, cache):
    from PIL import Image, ImageOps
    digest=sha256(data).hexdigest()
    if digest not in cache:
        with Image.open(BytesIO(data)) as image:
            if getattr(image,'n_frames',1)>1:
                image.verify()
                cache[digest]=None
            else:
                frame=ImageOps.exif_transpose(image).convert('RGBA')
                cache[digest]=(frame.size,sha256(frame.tobytes()).hexdigest())
    return digest,cache[digest]


def _same_image(first, other):
    return first[0]==other[0] or (first[1] is not None and first[1]==other[1])


def _evidence_image(digest):
    return 'main_reference_images/'+digest+'.bin'


def collect_reference_content(directory, product, *, downloader=None, config_dir=None):
    """Snapshot byte-identical or pixel-identical references before the first save."""
    from PIL import Image
    from mye_c_automation.download_manager import download_unique,load_download_options
    root=Path(directory)
    urls=_reference_urls(product)
    source=product['images']['main'][0]
    cache=root.parent/'image-download-cache' if downloader is None else root/'image_downloads'
    downloads=download_unique(urls,cache,downloader=downloader,workers=4,**load_download_options(config_dir))
    content={};unread=[];matches={};fingerprints={}
    for url in urls:
        try:
            path=downloads[url].get('path')
            if path is None:
                unread.append(url)
                continue
            content[url]=_image_fingerprints(path.read_bytes(),fingerprints)
        except (OSError,ValueError,Image.DecompressionBombError):
            unread.append(url)
    if source in content:
        for url,fingerprint in content.items():
            if not _same_image(content[source],fingerprint):
                continue
            digest=fingerprint[0]
            target=root/_evidence_image(digest)
            target.parent.mkdir(parents=True,exist_ok=True)
            if not target.exists():
                data=downloads[url]['path'].read_bytes()
                if sha256(data).hexdigest()!=digest:
                    raise ValueError('MAIN_REFERENCE_SOURCE_IMAGE_CHANGED')
                target.write_bytes(data)
            matches[url]=digest
    return dict(matched_sha256=matches,unread_urls=unread)


def validate_receipt(value):
    if (not isinstance(value,dict) or set(value)!={'job_id','main_count'} or
        not isinstance(value['job_id'],str) or not value['job_id'].startswith('JOB_') or
        any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_' for c in value['job_id']) or
        type(value['main_count']) is not int or value['main_count']<1):
        raise ValueError('INVALID_MAIN_PREFLIGHT_RECEIPT')
    return value


def count_exception(before,plan):
    from mye_c_automation.product_state import canonical_state_hash
    pre=plan.get('precondition') or {};value=pre.get('main_count_preflight')
    if not value:return False
    validate_receipt(value)
    return (plan.get('schema')=='token-opt-plan/v3' and
        pre.get('state_sha256')==canonical_state_hash(before) and
        value['main_count']==len((before.get('images') or {}).get('main') or []))


def verify_receipt(directory,plan):
    """Bind the continuation to a completed independent preflight readback."""
    from mye_c_automation.product_state import canonical_state_hash
    root=Path(directory);value=validate_receipt(plan['precondition']['main_count_preflight'])
    prior=root.parent/value['job_id']
    def read(name):return json.loads((prior/name).read_text(encoding='utf-8'))
    job=read('job.json');proof=read('main_count_user_rule.json');source=read('audit_product.json')
    expected_after=read('expected_after.json')
    initial_verification=prior/'independent_preflight_verification.json'
    if initial_verification.is_file() and read(initial_verification.name).get('ok') is True:
        verified=True
        observed=read('independent_after.json')
    else:
        recovery=read('preflight_recovery_verification.json')
        verified=(recovery.get('status')=='AUTO_VERIFIED' and recovery.get('write_outcome')=='MATCHED' and
            recovery.get('job_id')==value['job_id'] and recovery.get('retry_save_allowed') is False)
        observed=read('recovery_after.json')
    before=json.loads((root/'audit_product.json').read_text(encoding='utf-8'))
    if proof['recipe']['schema']==CONTENT_RECIPE:
        verify_evidence(prior,read('plan.v2.json'))
    derived=transformed(source,proof['recipe'])
    expected_after.pop('updatedAt',None);observed.pop('updatedAt',None);current=deepcopy(before);current.pop('updatedAt',None);derived.pop('updatedAt',None)
    if (job['pid']!=plan['pid'] or job['shop_id']!=plan['shop'] or
        job.get('account_fingerprint')!=plan['precondition'].get('account_fingerprint') or
        not verified or
        proof.get('policy_sha256')!=plan['automation']['policy_sha256'] or
        proof.get('state_sha256')!=canonical_state_hash(source) or
        derived!=expected_after or
        expected_after!=observed or observed!=current or not count_exception(before,plan)):
        raise ValueError('MAIN_PREFLIGHT_RECEIPT_MISMATCH')


def validate_recipe(value):
    keys={'schema','removed_url','before_count','after_count'}
    if isinstance(value,dict) and value.get('schema')==CONTENT_RECIPE:
        keys.add('reference_urls')
    if (not isinstance(value,dict) or set(value)!=keys or
        value.get('schema') not in {'main-reference-cleanup/v1',CONTENT_RECIPE} or not isinstance(value.get('removed_url'),str) or
        not value['removed_url'] or type(value.get('before_count')) is not int or value['before_count']<=1 or
        type(value.get('after_count')) is not int or not 0<value['after_count']<value['before_count']):
        raise ValueError('INVALID_MAIN_REFERENCE_CLEANUP')
    if value['schema']==CONTENT_RECIPE:
        urls=value['reference_urls']
        if (not isinstance(urls,list) or any(not isinstance(url,str) or not url for url in urls) or
            len(set(urls))!=len(urls) or value['removed_url'] not in urls):
            raise ValueError('INVALID_MAIN_REFERENCE_URLS')
    return value


def can_remove_first_main(before, matched_urls=None):
    urls=(before.get('images') or {}).get('main') or []
    if not urls:
        return False
    targets=matched_urls if matched_urls is not None else {urls[0]}
    return any(url not in targets for url in urls[1:])


def recipe(before, content=None):
    urls=(before.get('images') or {}).get('main') or []
    matches=content['matched_sha256'] if content is not None else None
    if not can_remove_first_main(before,matches):raise ValueError('MAIN_PREFLIGHT_REQUIRES_REMAINING_MAIN')
    targets=matches if matches is not None else {urls[0]}
    cleanup=dict(schema='main-reference-cleanup/v1',removed_url=urls[0],before_count=len(urls),
        after_count=sum(url not in targets for url in urls))
    if matches is not None:
        cleanup.update(schema=CONTENT_RECIPE,reference_urls=list(matches))
    return validate_recipe(cleanup)


def description_deletions(before,value):
    from mye_c_automation.description_images import body_image_nodes
    targets=set(value.get('reference_urls',[value['removed_url']]))
    return list(dict.fromkeys(row['url'] for row in body_image_nodes(before.get('descriptionJson')) if row['url'] in targets))


def transformed(before,value):
    from mye_c_automation.description_images import delete_body_images
    validate_recipe(value)
    urls=(before.get('images') or {}).get('main') or []
    if len(urls)!=value['before_count'] or not urls or urls[0]!=value['removed_url']:
        raise ValueError('MAIN_REFERENCE_SOURCE_MISMATCH')
    targets=set(value.get('reference_urls',[value['removed_url']]))
    if value['schema']==CONTENT_RECIPE and not targets.issubset(_reference_urls(before)):
        raise ValueError('MAIN_REFERENCE_SOURCE_MISMATCH')
    result=deepcopy(before)
    for pool in IMAGE_POOLS:
        if pool in result['images']:result['images'][pool]=[url for url in result['images'][pool] if url not in targets]
    if len(result['images']['main'])!=value['after_count']:raise ValueError('MAIN_REFERENCE_COUNT_MISMATCH')
    for sku in result.get('skus') or []:
        for field in SKU_IMAGE_FIELDS:
            if sku.get(field) in targets:sku[field]=None
    deleted=description_deletions(before,value)
    if deleted:
        result['descriptionJson']=delete_body_images(before['descriptionJson'],deleted)
    return result


def expected(before,plan):
    post=plan.get('post_actions') or {}
    if (set(post)!={FIELD} or plan.get('automation',{}).get('actions')!=['DELETE'] or
        set(plan.get('desired',{}))!={'images'}):raise ValueError('MAIN_REFERENCE_SCOPE_ONLY')
    result=transformed(before,post[FIELD])
    if result['images']!=plan['desired']['images']:raise ValueError('MAIN_REFERENCE_IMAGES_MISMATCH')
    return result


def preflight_readback_matches(expected, observed, plan):
    """Allow the server to discard cutouts belonging to removed main images."""
    wanted, actual = dict(expected), dict(observed)
    wanted.pop('updatedAt', None)
    actual.pop('updatedAt', None)
    wanted_cutouts = wanted.get('mainImageCutouts')
    actual_cutouts = actual.get('mainImageCutouts')
    if isinstance(wanted_cutouts, dict) and isinstance(actual_cutouts, dict):
        cleanup = plan['post_actions'][FIELD]
        removed = set(cleanup.get('reference_urls', [cleanup['removed_url']]))
        remaining = set(wanted['images']['main'])
        allowed_missing = removed - remaining
        wanted['mainImageCutouts'] = {
            url: cutout for url, cutout in wanted_cutouts.items()
            if url not in allowed_missing or url in actual_cutouts
        }
    return wanted == actual


def retained_main_sku_backfills(expected, observed, plan):
    """Recognize a saved removal with only new SKU links to retained main images."""
    adjusted = deepcopy(observed)
    before_rows = expected.get('skus') or []
    after_rows = adjusted.get('skus') or []
    if len(before_rows) != len(after_rows):
        return []
    retained = expected['images']['main']
    indices = []
    for index, (before_row, after_row) in enumerate(zip(before_rows, after_rows)):
        url = after_row.get('skuImageUrl')
        if ('skuImageUrl' in before_row and before_row['skuImageUrl'] is None
                and isinstance(url, str) and url in retained):
            after_row['skuImageUrl'] = None
            indices.append(index)
    return indices if indices and preflight_readback_matches(expected, adjusted, plan) else []


def verify_snapshot(before,plan,after):
    wanted=expected(before,plan);actual=deepcopy(after)
    wanted.pop('updatedAt',None);actual.pop('updatedAt',None)
    from mye_c_automation.product_state import canonical_state_hash
    ok=canonical_state_hash(actual)==canonical_state_hash(wanted)
    return dict(ok=ok,errors=[] if ok else [dict(rule_id='MAIN_REFERENCE_CLEANUP_SCOPE')],
        checks=['MAIN_REFERENCE_CLEANUP_SCOPE'],warnings=[])


def verify_evidence(directory,plan):
    from mye_c_automation.product_state import canonical_state_hash
    root=Path(directory);before=json.loads((root/'audit_product.json').read_text(encoding='utf-8'))
    proof=json.loads((root/'main_count_user_rule.json').read_text(encoding='utf-8'))
    cleanup=plan['post_actions'][FIELD]
    if (proof.get('recipe')!=cleanup or
        proof.get('state_sha256')!=canonical_state_hash(before) or
        proof.get('policy_sha256')!=plan.get('automation',{}).get('policy_sha256')):
        raise ValueError('MAIN_REFERENCE_EVIDENCE_MISMATCH')
    if cleanup['schema']==CONTENT_RECIPE:
        refs={row['path']:row['sha256'] for row in plan['evidence_refs']}
        matches=proof['content']['matched_sha256']
        if (set(matches)!=set(cleanup['reference_urls']) or
            refs.get('main_count_user_rule.json')!=sha256((root/'main_count_user_rule.json').read_bytes()).hexdigest()):
            raise ValueError('MAIN_REFERENCE_EVIDENCE_MISMATCH')
        fingerprints={};verified={}
        for digest in set(matches.values()):
            name=_evidence_image(digest);path=(root/name).resolve()
            if refs.get(name)!=digest or not path.is_relative_to(root.resolve()):
                raise ValueError('MAIN_REFERENCE_IMAGE_UNBOUND')
            evidence=_image_fingerprints(path.read_bytes(),fingerprints)
            if evidence[0]!=digest:
                raise ValueError('MAIN_REFERENCE_SOURCE_IMAGE_CHANGED')
            verified[digest]=evidence
        first=verified[matches[cleanup['removed_url']]]
        if any(not _same_image(first,evidence) for evidence in verified.values()):
            raise ValueError('MAIN_REFERENCE_CONTENT_MISMATCH')
    expected(before,plan)
