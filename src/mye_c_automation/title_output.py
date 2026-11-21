"""Local presentation of generated titles for the process CLI."""
import json
import re

from mye_c_automation.paths import config_root


TITLE_FIELDS = frozenset({'titleEn', 'modelCode', 'warnings'})


def load_title_output(directory=None):
    path = config_root(directory) / 'title-output.local.json'
    try:
        layouts = json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise ValueError('INVALID_TITLE_OUTPUT_CONFIG') from exc

    if not isinstance(layouts, dict):
        raise ValueError('INVALID_TITLE_OUTPUT_CONFIG')
    for shop, fields in layouts.items():
        if not re.fullmatch(r'[1-9][0-9]*', shop):
            raise ValueError(f'INVALID_TITLE_OUTPUT_SHOP: {shop}')
        if (not isinstance(fields, list)
                or any(not isinstance(field, str) or field not in TITLE_FIELDS for field in fields)
                or 'titleEn' not in fields or len(fields) != len(set(fields))):
            raise ValueError(f'INVALID_TITLE_OUTPUT_FIELDS: {shop}')
    return layouts


def format_title_output(result, layouts):
    fields = layouts.get(str(result.get('shop')))
    title = result.get('title', {})
    if fields is None or not title.get('titleEn'):
        return result
    return {**result, 'title': {field: title[field] for field in fields if field in title}}
