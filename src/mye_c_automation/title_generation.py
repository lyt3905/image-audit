"""DeepSeek title rules adapted solely from the standalone title-rewriter reference."""
import hashlib,json,re,time,urllib.error
from pathlib import Path
from mye_c_automation.resources import resource_path
from mye_c_automation.paths import config_root
from mye_c_automation.job_manager import atomic_json
from mye_c_automation.product_state import canonical_state_hash
from mye_c_automation.ai_judge.client import parse_json_content
from mye_c_automation.title_rules import (
    MAX_TITLE_LENGTH, PREFIX, SMALL_SCALE_ALIASES, SUFFIX, extract_models, mappings, normalize_model, source_match,
)
GENERIC_TITLE_TERMS = ('Transformation', 'Upgrade Kit', 'Figure Set', 'Action Figures', 'Figure',
                       'Collection', 'Gifts', 'In Stock', 'Hot Sale', 'Small Scale')


class TitleOutputError(ValueError):
    def __init__(self, code, detail=''):
        super().__init__(code)
        self.detail = detail


def required_title_terms(product):
    original = product['title']
    models = extract_models(original)
    identity = product.get('identityJson')
    if isinstance(identity, str):
        try:
            identity = json.loads(identity)
        except ValueError:
            identity = None
    model = identity.get('modelCode') if isinstance(identity, dict) else None
    if not models and isinstance(model, str) and model.strip():
        models = [normalize_model(model)]
    if not models:
        sku_models = set()
        for sku in product.get('skus') or []:
            if not isinstance(sku, dict):
                continue
            code = sku.get('modelCode')
            if isinstance(code, str) and code.strip():
                sku_models.add(normalize_model(code))
            else:
                sku_models.update(extract_models(str(sku.get('skuName') or sku.get('name') or '')))
        if len(sku_models) == 1:
            models = list(sku_models)

    terms = models[:1]
    roles = {target for alias, target in mappings()['角色'] if target and source_match(alias, original)}
    if source_match('Megatron', original):
        roles.add('Megatank')
    if len(roles) == 1:
        terms.extend(roles)
    for aliases, term in (
        (('配件包', '升级件', '改造件', 'Upgrade Kit'), 'Upgrade Kit'),
        (('手办摆件周边', 'Figure Set'), 'Figure Set'),
        (SMALL_SCALE_ALIASES, 'Small Scale'),
    ):
        if any(source_match(alias, original) for alias in aliases):
            terms.append(term)
    return terms


def includes_title_term(title, term):
    if not re.fullmatch(r'(?=.*[A-Z])(?=.*[0-9])[A-Z0-9]+(?:-[A-Z0-9]+)*', term):
        return bool(source_match(term, title))
    tokens = re.findall(r'[A-Z0-9]+(?:-[A-Z0-9]+)*', title.upper())
    compact_term = term.replace('-', '')
    return any(token.replace('-', '') == compact_term for token in tokens)


def output_feedback(error, required, layout):
    prefix, suffix = layout
    constraints = (f'请返回完整 JSON，titleEn 最多 {MAX_TITLE_LENGTH} 字符，保留商品名，'
                   f'以 {prefix} 开头，且以 {suffix} 结尾。')
    if required:
        constraints += '必须保留：' + '、'.join(required) + '。'
    return f'上次输出未通过校验（{error}）。{error.detail}{constraints}'

def prompt(shop=None):
    shared = resource_path('prompts/title_rewrite.deepseek.md').read_text(encoding='utf-8')
    if shop is None:
        return shared
    if shop not in PREFIX:
        raise ValueError('UNKNOWN_SHOP')
    path = config_root() / 'title-prompts' / f'{shop}.md'
    try:
        shop_rules = path.read_text(encoding='utf-8-sig').strip()
    except FileNotFoundError:
        return shared
    except (OSError, UnicodeError) as exc:
        raise ValueError(f'INVALID_SHOP_TITLE_PROMPT: {shop}') from exc
    if not shop_rules:
        return shared
    return (
        f'{shared.rstrip()}\n\n# 当前店铺的补充规则\n'
        '以下规则可调整通用翻译偏好。输出协议、商品事实、完整标题字数和商品数据中的前后缀仍须遵守。\n\n'
        f'{shop_rules}\n'
    )

def title_layout(shop):
    if shop not in PREFIX:
        raise ValueError('UNKNOWN_SHOP')
    path = config_root() / 'title-prompts' / f'{shop}.json'
    try:
        overrides = json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        overrides = {}
    except (OSError, ValueError) as exc:
        raise ValueError(f'INVALID_SHOP_TITLE_LAYOUT: {shop}') from exc
    if not isinstance(overrides, dict) or set(overrides) - {'prefix', 'suffix'}:
        raise ValueError(f'INVALID_SHOP_TITLE_LAYOUT: {shop}')
    prefix, suffix = overrides.get('prefix', PREFIX[shop]), overrides.get('suffix', SUFFIX)
    if (any(not isinstance(part, str) or not part or part != part.strip()
            or any(char in part for char in '\r\n') for part in (prefix, suffix))
            or len(prefix) + len(suffix) + 2 >= MAX_TITLE_LENGTH):
        raise ValueError(f'INVALID_SHOP_TITLE_LAYOUT: {shop}')
    return prefix, suffix


def make_messages(product,shop,*,confirmed_facts=(),layout=None):
    if shop not in PREFIX:raise ValueError('UNKNOWN_SHOP')
    if not isinstance(product.get('title'),str) or not product['title'].strip():raise ValueError('ORIGINAL_TITLE_MISSING')
    data={k:product[k] for k in ('title','titleEn','identityJson') if k in product}
    data['skus']=[{k:row[k] for k in ('skuName','name','modelCode') if k in row} for row in (product.get('skus') or []) if isinstance(row,dict)]
    prefix, suffix = title_layout(shop) if layout is None else layout
    data.update(shop_prefix=prefix, shop_suffix=suffix, max_title_chars=MAX_TITLE_LENGTH)
    if confirmed_facts:data['confirmed_facts']=list(confirmed_facts)
    return [{'role':'system','content':prompt(shop)},{'role':'user','content':json.dumps(data,ensure_ascii=False)}]

def parse_result(raw, shop, *, required=None, layout=None):
    if not isinstance(raw, dict) or not isinstance(raw.get('choices'), list) or not raw['choices'] or not isinstance(raw['choices'][0], dict):
        raise TitleOutputError('INVALID_COMPLETION_RESPONSE')
    choice = raw['choices'][0]
    if choice.get('finish_reason') != 'stop' or not isinstance(choice.get('message'), dict):
        raise TitleOutputError('MODEL_OUTPUT_INCOMPLETE')
    try:
        result = parse_json_content(choice['message'].get('content'))
    except (ValueError, TypeError) as exc:
        raise TitleOutputError('INVALID_TITLE_JSON') from exc
    if not isinstance(result, dict):
        raise TitleOutputError('MODEL_OUTPUT_NOT_OBJECT')
    title = result.get('titleEn')
    if not isinstance(title, str) or not title.strip() or title != title.strip() or any(c in title for c in '\r\n'):
        raise TitleOutputError('INVALID_TITLE_FORMAT')
    prefix, suffix = title_layout(shop) if layout is None else layout
    prefix, suffix = f'{prefix} ', f' {suffix}'
    if not title.startswith(prefix) or not title.endswith(suffix):
        raise TitleOutputError('INVALID_TITLE_FORMAT', '请保留完整前后缀。')
    body = title[len(prefix):-len(suffix)]
    if len(title) > MAX_TITLE_LENGTH:
        raise TitleOutputError('TITLE_TOO_LONG', f'上次标题有 {len(title)} 字符。')
    if re.search(r'\b(?:Megatron|Hasbro)\b', title, re.I):
        raise TitleOutputError('FORBIDDEN_TITLE_WORD')
    identity = body
    for term in GENERIC_TITLE_TERMS:
        match = source_match(term, identity)
        while match:
            identity = identity[:match.start()] + ' ' + identity[match.end():]
            match = source_match(term, identity)
    if not any(char.isalnum() for char in identity):
        raise TitleOutputError('TITLE_PRODUCT_IDENTITY_MISSING')
    if required is not None and 'Small Scale' not in required and source_match('Small Scale', ' '.join(body.split())):
        raise TitleOutputError('TITLE_UNSUPPORTED_SMALL_SCALE', '原标题没有小比例描述，请省略 Small Scale。')
    missing = [term for term in (required or ()) if not includes_title_term(body, term)]
    if missing:
        raise TitleOutputError('TITLE_REQUIRED_CONTENT_MISSING', '缺少：' + '、'.join(missing) + '。')
    warnings, model = result.get('warnings', []), result.get('modelCode')
    if not isinstance(warnings, list) or any(not isinstance(w, str) for w in warnings):
        raise TitleOutputError('INVALID_WARNINGS')
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise TitleOutputError('INVALID_MODEL_CODE')
    return dict(titleEn=title, modelCode=model, warnings=warnings)

def _candidate(record,product):
    source=dict(type='DEEPSEEK_TITLE',sha256=canonical_state_hash(product))
    base=dict(remedy_id='V2_TITLE',item_id='V2_TITLE',target={'field':'titleEn'},source=source,checks={},evidence_ids=['title_generation.json'],v2_contract=True,title_generation=True)
    if record['status']=='FAILED':return dict(base,action='WEB_DEFER',reason_codes=['TITLE_'+record['status']]+record.get('reason_codes',[]))
    if record['result']['titleEn']==product.get('titleEn'):return dict(base,action='KEEP',reason_codes=['TITLE_UNCHANGED'])
    return dict(base,action='TITLE_REWRITE',titleEn=record['result']['titleEn'],checks={'title_rules_pass':True,'source_bound':True,'first_valid_response':True},reason_codes=['DEEPSEEK_REFERENCE_TITLE_RULES'])

def prepare_title(directory,job,policy,judge=None):
    if not policy.permits('TITLE_REWRITE'):return []
    root=Path(directory);product=json.loads((root/'audit_product.json').read_text(encoding='utf-8'));record_path=root/'title_generation.json'
    owned=None;start_call=len(judge.metrics['calls']) if judge is not None else 0
    try:
        if judge is None:
            from mye_c_automation.budget_manager import BudgetManager
            from mye_c_automation.ai_judge import JudgeClient
            owned=BudgetManager(job['budget'],root/'budget.sqlite')
            if 'model_budget' in job:owned.configure_model_budget(job['model_budget'],job['job_id'])
            judge=JudgeClient(owned,root/'judge_cache',**({'config':job['model_config']} if 'model_config' in job else {}))
        facts=policy.config.get('title_rewrite',{}).get('confirmed_facts',[])
        try:
            layout = title_layout(job['shop_id'])
            messages = make_messages(product, job['shop_id'], confirmed_facts=facts, layout=layout)
        except (ValueError,TypeError,KeyError) as exc:
            record=dict(status='FAILED',reason_codes=[str(exc)],calls=[],source_state_sha256=canonical_state_hash(product));atomic_json(record_path,record);return [_candidate(record,product)]
        settings=dict(base_url=judge.base_url,models=list(judge.models),max_tokens=judge.max_output_tokens,reasoning_effort=judge.reasoning_effort,timeout=judge.timeout)
        fingerprint=hashlib.sha256(json.dumps(dict(messages=messages,settings=settings),sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        if record_path.exists():
            record=json.loads(record_path.read_text(encoding='utf-8'))
            if record.get('shop')!=job['shop_id'] or record.get('fingerprint')!=fingerprint or record.get('source_state_sha256')!=canonical_state_hash(product):raise ValueError('TITLE_FROZEN_INPUT_CHANGED')
            if record['status'] in {'GENERATED','REVIEW_REQUIRED'}:
                row=_candidate(record,product)
                if row['action']=='TITLE_REWRITE':verify_title(root,row,product)
                return [row]
        else:record=dict(status='FAILED',fingerprint=fingerprint,source_state_sha256=canonical_state_hash(product),shop=job['shop_id'],prompt_sha256=hashlib.sha256(messages[0]['content'].encode()).hexdigest(),settings=settings,confirmed_facts=facts,calls=[])
        options = policy.config.get('title_rewrite', {})
        attempt_limit = 1 + min(options.get('retries', 1), 1)
        if len(record['calls']) >= attempt_limit:
            return [_candidate(record, product)]
        prompt_path = root / 'title_generation.prompt.md'
        required = required_title_terms(product)
        retry_feedback = next((c['validation_feedback'] for c in reversed(record['calls'])
                               if 'validation_feedback' in c), None)
        for attempt in range(len(record['calls']) + 1, attempt_limit + 1):
            if attempt > 1:
                last_error = record['calls'][-1].get('error', '')
                http_error = re.fullmatch(r'HTTP_(\d+)', last_error)
                if http_error:
                    code = int(http_error[1])
                    if code < 500 and code not in {408, 409, 425, 429}:
                        break
                time.sleep(options.get('retry_delay', 1))
            if not prompt_path.exists():
                prompt_path.write_text(messages[0]['content'], encoding='utf-8')
            call = dict(attempt=attempt, status='STARTED', usage=None)
            record['calls'].append(call)
            attempt_messages = messages
            if retry_feedback:
                call['retry_feedback'] = retry_feedback
                attempt_messages = [*messages, {'role': 'user', 'content': retry_feedback}]
            # Reserve this attempt before dispatch so a resume cannot repeat it.
            record['reason_codes'] = ['TITLE_ATTEMPT_INTERRUPTED']
            atomic_json(record_path, record)
            try:
                raw=judge.generate_title(attempt_messages,pid=job['pid'],attempt=attempt);call['raw_response']=raw;call['usage']=raw.get('usage') if isinstance(raw,dict) else None
                result=parse_result(raw,job['shop_id'],required=required,layout=layout);call['status']='SUCCEEDED'
                record.update(result=result,status='GENERATED');record.pop('reason_codes',None)
                atomic_json(record_path,record);break
            except (OSError,ValueError,TypeError,KeyError,IndexError,RuntimeError) as exc:
                error='HTTP_'+str(exc.code) if isinstance(exc,urllib.error.HTTPError) else type(exc).__name__
                if isinstance(exc, TitleOutputError):
                    error = str(exc)
                    retry_feedback = output_feedback(exc, required, layout)
                    call['validation_feedback'] = retry_feedback
                call.update(status='FAILED', error=error)
                record['reason_codes'] = [error]
                atomic_json(record_path, record)
        return [_candidate(record,product)]
    finally:
        if judge is not None:
            fresh=[c for c in judge.metrics['calls'][start_call:] if c.get('task_type')=='title_rewrite']
            if fresh:
                path=root/'title_ai_metrics.json'
                previous=json.loads(path.read_text(encoding='utf-8'))['calls'] if path.exists() else []
                atomic_json(path,dict(calls=previous+fresh))
        if owned is not None:owned.close()

def validate_title_candidate(row):
    if row.get('action')!='TITLE_REWRITE' or row.get('title_generation') is not True or row.get('target')!={'field':'titleEn'} or any(row.get('checks',{}).get(k) is not True for k in ('title_rules_pass','source_bound','first_valid_response')):raise ValueError('TITLE_CANDIDATE_INVALID')
    return row

def verify_title(directory,row,product):
    validate_title_candidate(row);root=Path(directory);record=json.loads((root/'title_generation.json').read_text(encoding='utf-8'))
    if record['status'] not in {'GENERATED','REVIEW_REQUIRED'} or record['source_state_sha256']!=canonical_state_hash(product) or row['source']!={'type':'DEEPSEEK_TITLE','sha256':canonical_state_hash(product)}:raise ValueError('TITLE_SOURCE_UNBOUND')
    layout = title_layout(record['shop'])
    messages = make_messages(product, record['shop'], confirmed_facts=record.get('confirmed_facts', []), layout=layout)
    expected_prompt = messages[0]['content']
    if (record['prompt_sha256'] != hashlib.sha256(expected_prompt.encode()).hexdigest()
            or (root / 'title_generation.prompt.md').read_text(encoding='utf-8') != expected_prompt):
        raise ValueError('TITLE_PROMPT_CHANGED')
    fingerprint=hashlib.sha256(json.dumps(dict(messages=messages,settings=record['settings']),sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    if record['fingerprint']!=fingerprint:raise ValueError('TITLE_INPUT_BINDING')
    first=None
    required = required_title_terms(product)
    for call in record['calls']:
        if 'raw_response' not in call:continue
        try:first=parse_result(call['raw_response'],record['shop'],required=required,layout=layout);break
        except (ValueError,TypeError,KeyError,IndexError):continue
    if first!=record['result'] or first is None or first['titleEn']!=row['titleEn']:raise ValueError('TITLE_RESPONSE_UNBOUND')
    return first

def summary(directory):
    root=Path(directory);path=root/'title_generation.json'
    if not path.exists():return {'status':'DISABLED'}
    r=json.loads(path.read_text(encoding='utf-8'))
    read=lambda name:json.loads((root/name).read_text(encoding='utf-8')) if (root/name).exists() else {}
    proposed=r.get('result',{}).get('titleEn');plan=read('plan.v2.json');checked=read('independent_verification.json')
    applied=('TITLE_REWRITE' in plan.get('automation',{}).get('actions',[]) and read('apply_receipt.json').get('apply_status')=='APPLY_MATCHED' and checked.get('ok') is True and checked.get('title_exact') is True)
    return dict(status=r['status'],attempts=len(r['calls']),**r.get('result',{}),reason_codes=r.get('reason_codes',[]),changed=proposed is not None and proposed!=read('audit_product.json').get('titleEn'),applied=applied)
