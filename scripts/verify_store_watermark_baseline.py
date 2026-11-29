"""Check named historical approvals, shop isolation and leave-one-original-out matching."""
import argparse
from collections import defaultdict
from pathlib import Path

from mye_c_automation.global_styles import HISTORICAL_STORE_STYLES, frozen, inventory, matches
from mye_c_automation.job_manager import atomic_json


def overlaps(left, right):
    a, b, c, d = left
    l, t, r, bottom = right
    intersection = max(0, min(c, r)-max(a, l)) * max(0, min(d, bottom)-max(b, t))
    union = (c-a)*(d-b) + (r-l)*(bottom-t) - intersection
    return intersection >= .5*union


def covered(approved, hits):
    return sum(any(rule['style'] == hit['style'] and overlaps(rule['bbox'], hit['bbox'])
                   for hit in hits) for rule in approved)


def audit(library):
    approved = inventory(library)
    rules = frozen(library)
    stores = {}
    for owner, styles in HISTORICAL_STORE_STYLES.items():
        expected = [r for r in approved if r['status']=='active' and r['style'] in styles and r['source_store']==owner]
        owned = [r for r in rules if r.get('id') and r.get('style') in styles and r.get('source_store')==owner]
        originals = defaultdict(list)
        for rule in owned:
            originals[rule['source']].append(rule)
        cases = []
        for sha, group in sorted(originals.items()):
            path = Path(group[0]['path'])
            exact = matches(path, owned, source_store=owner, search_other_styles=False)
            foreign = matches(path, owned, source_store='foreign store negative control')
            other = [r for r in owned if r['source']!=sha and not r['source_only']]
            held_out = matches(path, other, source_store=owner) if other else []
            cases.append(dict(source_sha256=sha, positions=len(group), exact_positions=covered(group, exact),
                              wrong_store_hits=len(foreign), held_out_positions=covered(group, held_out),
                              other_reference_count=len(other)))
        available = {r['id'] for r in owned}
        manifest = [dict(id=r['id'], style=r['style'], source_sha256=r['source'], sample_sha256=r['stamp'],
                         bbox=r['bbox'], source_only=r['source_only']) for r in expected]
        stores[owner] = dict(styles=sorted({r['style'] for r in expected}), approvals=manifest,
                             missing_references=[r['id'] for r in expected if r['id'] not in available],
                             cases=cases)
    return stores


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--library', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    stores = audit(args.library)
    ok = all(store['cases'] and not store['missing_references'] and
             all(case['exact_positions']==case['positions'] and case['wrong_store_hits']==0 for case in store['cases'])
             for store in stores.values())
    atomic_json(args.output, dict(ok=ok, stores=stores))
    for owner, store in stores.items():
        cases = store['cases']
        print(owner, 'originals', len(cases), 'positions', sum(c['positions'] for c in cases),
              'exact', sum(c['exact_positions'] for c in cases), 'held-out', sum(c['held_out_positions'] for c in cases),
              'wrong-store', sum(c['wrong_store_hits'] for c in cases))
    return 0 if ok else 1


if __name__=='__main__':
    raise SystemExit(main())
