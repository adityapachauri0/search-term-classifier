"""search-term-classifier command line.

    stc classify --manifest examples/demo_dental/manifest.json \
                 --services examples/demo_dental/services.json \
                 --input examples/demo_dental/search_terms.csv --output out.csv

    stc selftest          # run the built-in regression suites

Input: a CSV search-terms report (Google Ads export works). Needs a search-term column; Cost, Clicks and
Conversions columns are used when present. Output: the same rows plus Verdict / Gate / Qualifier / Confidence /
Reasoning / Distance / Location / Review rule columns.
"""
import argparse
import csv
import json
import math
import os
import sys

from .engine import Engine, run_selftests

HERE = os.path.dirname(os.path.abspath(__file__))
DEMO_DIR = os.path.join(HERE, '..', 'examples', 'demo_dental')

TERM_COLS = ('search term', 'search_term', 'term', 'query', 'search query')


def _haversine(lat1, lng1, lat2, lng2):
    rl1, rl2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((rl2 - rl1) / 2) ** 2 + math.cos(rl1) * math.cos(rl2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(a))


def _num(v):
    try:
        return float(str(v).replace(',', '').replace('$', '').replace('£', '').replace('€', '').strip() or 0)
    except ValueError:
        return 0.0


def load_manifest(path, services=None, keywords=None):
    mf = json.load(open(path))
    mf.setdefault('competitors', [])
    if services:
        mf['services'] = json.load(open(services))
    if keywords:
        mf['targeted_keywords'] = json.load(open(keywords))
    gt = mf.get('geo_targeting') or {}
    if gt.get('circles'):
        mf['radius_km'] = max(float(c['radius_km']) for c in gt['circles'])
    elif gt.get('radius_km'):
        mf['radius_km'] = float(gt['radius_km'])
    if not mf.get('radius_km'):
        sys.exit('manifest needs radius_km or geo_targeting (your campaign\'s real location targeting)')
    return mf


def make_location_lookup(mf, use_osm):
    """Returns a lookup(term) -> {name, distance, within, ...} | False, backed by OpenStreetMap (optional)."""
    if not use_osm:
        return None
    from .osm_lookup import OsmLookup
    osm = OsmLookup(mf)
    if not osm.available():
        print(f"  OpenStreetMap index unavailable ({'; '.join(osm.errors) or 'empty'}) - running without lookups")
        return None
    circles = (mf.get('geo_targeting') or {}).get('circles')

    def lookup(term):
        e = osm.hit(term)
        if not e or 'lat' not in e:
            return False   # a miss is 'not looked up', never 'no such business'
        if circles:
            ds = [(_haversine(c['lat'], c['lng'], e['lat'], e['lng']), c) for c in circles]
            d, near = min(ds, key=lambda x: x[0])
            return {'name': e['name'], 'distance': round(d, 2), 'types': e.get('types'), 'src': 'osm',
                    'within': any(dd <= c['radius_km'] for dd, c in ds),
                    'near': near.get('label') or f"{near['radius_km']:g}km circle"}
        return {'name': e['name'], 'types': e.get('types'), 'src': 'osm',
                'distance': round(_haversine(mf['clinic_lat'], mf['clinic_lng'], e['lat'], e['lng']), 2)}
    lookup.osm = osm
    return lookup


def read_terms(path):
    with open(path, newline='', encoding='utf-8-sig') as f:
        rows = list(csv.DictReader(f))
    if not rows:
        sys.exit(f'{path}: no rows')
    cols = {c.lower().strip(): c for c in rows[0].keys()}
    tcol = next((cols[c] for c in TERM_COLS if c in cols), None)
    if not tcol:
        sys.exit(f"{path}: no search-term column (expected one of: {', '.join(TERM_COLS)})")
    pick = lambda *names: next((cols[n] for n in names if n in cols), None)
    return rows, tcol, pick('cost', 'spend', 'cost (usd)'), pick('conversions', 'conv.', 'conv')


def classify(args):
    mf = load_manifest(args.manifest, args.services, args.keywords)
    rows, tcol, ccol, vcol = read_terms(args.input)
    eng = Engine(mf)
    if not args.skip_selftest and eng.is_dental:
        run_selftests(Engine(load_manifest(os.path.join(DEMO_DIR, 'manifest.json'),
                                           os.path.join(DEMO_DIR, 'services.json'))))
    lookup = make_location_lookup(mf, args.osm)
    terms = [(r.get(tcol) or '').strip() for r in rows]
    costs = [_num(r.get(ccol)) if ccol else 0.0 for r in rows]
    convs = [_num(r.get(vcol)) if vcol else 0.0 for r in rows]
    records = [eng.classify(t, places_lookup=lookup) if t else None for t in terms]

    if args.review_pass or (mf.get('review_pass') or {}).get('enabled'):
        from .review_pass import run_review_pass, run_review_selftests
        if not args.skip_selftest:
            run_review_selftests()
        types_lookup = (lambda t: ((lookup.osm.hit(t) or {}).get('types'))) if lookup else None
        stats = run_review_pass(records, terms, costs, mf, mf.get('services') or {}, types_lookup=types_lookup)
        conflicts = stats.pop('__conflicts__', None) or {}
        stats.pop('__undecided__', None)
        for k, v in conflicts.items():
            print(f'  CONFLICT (you bid on something the services file says you do not offer): {k}: {v}', file=sys.stderr)
    if args.semantic:
        from .matcher import apply_semantic_net
        apply_semantic_net(records, terms, mf, mf.get('services') or {})
    from .review_pass import apply_pack_blocks, apply_conversion_guard
    apply_pack_blocks(records, terms, mf)
    if vcol:
        apply_conversion_guard(records, terms, convs, mf)

    extra = ['Verdict', 'Gate', 'Qualifier', 'Confidence', 'Reasoning', 'Distance (km)', 'Location', 'Review rule']
    out_rows, tally = [], {}
    for r, rec, cost in zip(rows, records, costs):
        rec = rec or {}
        au = rec.get('audit') or {}
        v = rec.get('verdict', '')
        t = tally.setdefault(v or '(blank)', [0, 0.0]); t[0] += 1; t[1] += cost
        out_rows.append({**r, 'Verdict': v, 'Gate': rec.get('gate', ''), 'Qualifier': rec.get('qualifier', ''),
                         'Confidence': rec.get('conf', rec.get('confidence', '')), 'Reasoning': rec.get('reasoning', ''),
                         'Distance (km)': rec.get('distance', ''), 'Location': rec.get('location', ''),
                         'Review rule': au.get('result', '')})
    out = open(args.output, 'w', newline='') if args.output else sys.stdout
    w = csv.DictWriter(out, fieldnames=list(rows[0].keys()) + extra)
    w.writeheader(); w.writerows(out_rows)
    if args.output:
        out.close()
        print(f'\n{len(rows)} terms -> {args.output}')
    for v, (n, c) in sorted(tally.items()):
        print(f'  {v:<13} {n:>6} terms   {c:>10.2f} spend', file=sys.stderr)


def selftest(_args):
    mf = load_manifest(os.path.join(DEMO_DIR, 'manifest.json'), os.path.join(DEMO_DIR, 'services.json'))
    run_selftests(Engine(mf))
    from .review_pass import run_review_selftests
    run_review_selftests()
    print('All self-tests passed.')


def main(argv=None):
    ap = argparse.ArgumentParser(prog='stc', description='Classify paid-search search terms as RELEVANT / IRRELEVANT / NEEDS REVIEW for a local business.')
    sub = ap.add_subparsers(dest='cmd', required=True)
    c = sub.add_parser('classify', help='classify a search-terms CSV')
    c.add_argument('--manifest', required=True, help='client manifest JSON (location, brand, roster, competitors)')
    c.add_argument('--services', help='services JSON (what the business does / does not offer, team)')
    c.add_argument('--keywords', help='JSON list of keywords the account bids on (protected from kills)')
    c.add_argument('--input', required=True, help='search terms CSV')
    c.add_argument('--output', help='output CSV (default: stdout)')
    c.add_argument('--review-pass', action='store_true', help='apply vertical review rules to NEEDS REVIEW rows')
    c.add_argument('--osm', action='store_true', help='resolve business names via OpenStreetMap (downloads a regional extract once)')
    c.add_argument('--semantic', action='store_true', help='local embedding safety net (pip install .[semantic])')
    c.add_argument('--skip-selftest', action='store_true')
    c.set_defaults(fn=classify)
    s = sub.add_parser('selftest', help='run the built-in regression suites')
    s.set_defaults(fn=selftest)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == '__main__':
    main()
