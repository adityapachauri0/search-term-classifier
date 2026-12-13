"""Province-level OpenStreetMap business lists (2026-11-23).

Replaces the busy public Overpass servers as the source for the classifier's location fallback
(classifier/osm_lookup.py). Geofabrik publishes a complete, daily-refreshed OSM file per province/region; we
download it ONCE, pull out every named business locally, save a compact list to classifier/osm_poi/region_<slug>.json
and delete the big file. Refreshed when older than REGION_MAX_AGE_DAYS. No rate limits, no busy servers, and one
file covers every client in that province.

CLI:
  python -m stc.osm_province --manifest my_client.json         build/refresh the region for one client
  python -m classifier.osm_province --region north-america/canada/alberta
  python -m classifier.osm_province --all                        every region used by a manifest (big: Ontario 1 GB)

Region per client: manifest `osm_region` (Geofabrik path, e.g. "europe/united-kingdom/england/staffordshire")
wins; else the manifest `province` via REGIONS below.
"""
import argparse, glob, hashlib, json, os, re, sys, time

import requests

ROOT = os.environ.get('STC_DATA_DIR') or os.path.expanduser('~/.cache/search-term-classifier')
POI_DIR = os.path.join(ROOT, 'osm_poi')
PBF_DIR = os.path.join(ROOT, 'osm_pbf')      # downloads only; deleted after extraction
BASE = 'https://download.geofabrik.de/'
REGION_MAX_AGE_DAYS = 30
UA = {'User-Agent': 'search-term-classifier/0.1 (province business list)'}

REGIONS = {
    'alberta': 'north-america/canada/alberta',
    'british columbia': 'north-america/canada/british-columbia',
    'manitoba': 'north-america/canada/manitoba',
    'new brunswick': 'north-america/canada/new-brunswick',
    'newfoundland and labrador': 'north-america/canada/newfoundland-and-labrador',
    'nova scotia': 'north-america/canada/nova-scotia',
    'northwest territories': 'north-america/canada/northwest-territories',
    'nunavut': 'north-america/canada/nunavut',
    'ontario': 'north-america/canada/ontario',
    'prince edward island': 'north-america/canada/prince-edward-island',
    'quebec': 'north-america/canada/quebec',
    'saskatchewan': 'north-america/canada/saskatchewan',
    'yukon': 'north-america/canada/yukon',
}
POI_KEYS = ('amenity', 'shop', 'office', 'healthcare', 'tourism', 'craft', 'leisure', 'club')


def region_for(mf):
    r = mf.get('osm_region')
    if r:
        return r.strip('/')
    return REGIONS.get((mf.get('province') or '').strip().lower())


def region_file(region):
    return os.path.join(POI_DIR, 'region_' + region.replace('/', '_') + '.json')


def is_fresh(region, max_age_days=REGION_MAX_AGE_DAYS):
    p = region_file(region)
    return os.path.exists(p) and (time.time() - os.path.getmtime(p)) < max_age_days * 86400


def _download(region, log):
    os.makedirs(PBF_DIR, exist_ok=True)
    name = region.split('/')[-1] + '-latest.osm.pbf'
    url, dst = BASE + region + '-latest.osm.pbf', os.path.join(PBF_DIR, name)
    want_md5 = None
    try:
        want_md5 = requests.get(url + '.md5', headers=UA, timeout=30).text.split()[0]
    except Exception:  # noqa: BLE001 - md5 is a bonus check
        pass
    log(f'   downloading {url} ...')
    t0, md5 = time.time(), hashlib.md5()
    with requests.get(url, headers=UA, stream=True, timeout=60) as r:
        r.raise_for_status()
        total = int(r.headers.get('content-length') or 0)
        got, next_report = 0, 0.25
        with open(dst + '.part', 'wb') as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk); md5.update(chunk); got += len(chunk)
                if total and got / total >= next_report:
                    log(f'     {got / total:.0%} of {total / 1e6:.0f} MB'); next_report += 0.25
    if want_md5 and md5.hexdigest() != want_md5:
        os.remove(dst + '.part')
        raise RuntimeError(f'checksum mismatch for {name}')
    os.replace(dst + '.part', dst)
    log(f'   downloaded {got / 1e6:.0f} MB in {time.time() - t0:.0f}s' + (' (checksum ok)' if want_md5 else ''))
    return dst


def _extract(pbf, log):
    """Every named node/way with a business key -> [name, lat, lng, key, value]. Ways use the mean of their node
    coordinates (two passes, so only the needed node locations are kept in memory)."""
    import osmium
    t0 = time.time()
    pois, ways = [], {}
    names_only = osmium.filter.KeyFilter('name')
    for o in osmium.FileProcessor(pbf, osmium.osm.NODE | osmium.osm.WAY).with_filter(names_only):
        tags = o.tags
        key = next((k for k in POI_KEYS if k in tags), None)
        if not key:
            continue
        name = tags.get('name').strip()
        if not name:
            continue
        if o.is_node():
            if o.location.valid():
                pois.append([name, round(o.location.lat, 6), round(o.location.lon, 6), key, tags.get(key)])
        else:
            ways[o.id] = (name, key, tags.get(key), [n.ref for n in o.nodes])
    need = {ref for _, _, _, refs in ways.values() for ref in refs}
    log(f'   pass 1: {len(pois)} business points + {len(ways)} business buildings/areas ({time.time() - t0:.0f}s)')
    loc = {}
    for n in osmium.FileProcessor(pbf, osmium.osm.NODE).with_filter(osmium.filter.IdFilter(need)):
        if n.location.valid():
            loc[n.id] = (n.location.lat, n.location.lon)
    for name, key, val, refs in ways.values():
        pts = [loc[r] for r in refs if r in loc]
        if pts:
            pois.append([name, round(sum(p[0] for p in pts) / len(pts), 6), round(sum(p[1] for p in pts) / len(pts), 6), key, val])
    seen, out = set(), []
    for p in pois:
        sig = (p[0].lower(), round(p[1], 4), round(p[2], 4))
        if sig not in seen:
            seen.add(sig); out.append(p)
    log(f'   pass 2 done: {len(out)} named businesses ({time.time() - t0:.0f}s total)')
    return out


def build_region(region, log=print, keep_pbf=False):
    pbf = _download(region, log)
    try:
        pois = _extract(pbf, log)
    finally:
        if not keep_pbf and os.path.exists(pbf):
            os.remove(pbf)
    if len(pois) < 100:
        raise RuntimeError(f'only {len(pois)} businesses extracted from {region} - refusing to save')
    os.makedirs(POI_DIR, exist_ok=True)
    dst = region_file(region)
    json.dump(pois, open(dst + '.tmp', 'w'))
    os.replace(dst + '.tmp', dst)
    log(f'   saved {len(pois)} businesses -> {os.path.relpath(dst, ROOT)}')
    return dst


def ensure_region(mf, log=print):
    """Region list for this client: True if present/fresh (building it when missing/stale), False if unknown."""
    region = region_for(mf)
    if not region:
        log(f"   (no OSM region known for province {mf.get('province')!r}; set manifest osm_region)")
        return False
    if is_fresh(region):
        return True
    try:
        build_region(region, log)
        return True
    except Exception as e:  # noqa: BLE001 - a failed build must not stop classification
        log(f'   !! province business list for {region} failed: {e}')
        return os.path.exists(region_file(region))     # stale list still usable


def _manifests():
    for f in sorted(glob.glob(os.path.join(os.environ.get('STC_MANIFEST_DIR', 'manifests'), '*.json'))):
        b = os.path.basename(f)
        if re.search(r'_services|_keywords|\.bak', b):
            continue
        try:
            yield b[:-5], json.load(open(f))
        except Exception:  # noqa: BLE001
            continue


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--manifest', help='path to a client manifest JSON')
    g.add_argument('--region')
    g.add_argument('--all', action='store_true')
    ap.add_argument('--force', action='store_true', help='rebuild even if the list is fresh')
    a = ap.parse_args()
    if a.region:
        regions = [a.region.strip('/')]
    elif a.manifest:
        regions = [region_for(json.load(open(a.manifest)))]
    else:
        regions = sorted({r for _, m in _manifests() for r in [region_for(m)] if r})
    for r in regions:
        if not r:
            sys.exit('no region for that client (set manifest osm_region)')
        if is_fresh(r) and not a.force:
            print(f'{r}: fresh, skipped'); continue
        print(f'{r}:'); build_region(r)
