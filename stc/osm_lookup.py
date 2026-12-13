"""OpenStreetMap fallback for business-name lookups (2026-11-23).

Used ONLY when Google Places can't answer a term: the Maps key is down (billing off -> REQUEST_DENIED) or the
term was never fetched. Free, no key, no billing.

How: ONE Overpass download per client area of every NAMED business (amenity/shop/office/healthcare/tourism/...)
in a box around the client's targeting, saved under classifier/osm_poi/ and refreshed after POI_MAX_AGE_DAYS.
Every term is then matched LOCALLY against that index -> no per-term network calls, no rate limits, seconds
for thousands of terms. (A per-term geocoder - public Photon - was tried first and refused connections after a
few dozen requests; never depend on per-term public endpoints.)

Rules (mirror the Google path so verdicts mean the same thing):
  * Box = OSM_BOX_KM around every targeting centre, so a same-named US/out-of-province business can't hijack a
    term ('kestrel dental' -> San Jose), while near-out-of-area competitors are still found (LEAK detection).
  * Only POIs count, never streets, transit stops, parking or neighbourhoods.
  * A candidate must pass engine.places_name_matches() AND the stricter all-words test: Google ranks the real
    business first, so one shared word was enough there; OSM often LACKS the real business and would offer a
    namesake ('pinecrest lane dental' -> Forest Heights Dental), so EVERY distinctive word of the term must be in
    the name (neighbourhood words are optional when the term has other distinctive words).
  * Several matches -> the one nearest a targeting centre (Google's location bias did the same).
  * Separate from Google's places_cache.json: once billing is back, a Google answer always wins.
  * An OSM MISS is NOT evidence that the business doesn't exist (OSM has far fewer businesses than Google),
    so a miss is reported as 'not looked up' to the engine -> never triggers a miss-based kill (SMILE-VAGUE).
"""
import hashlib, json, math, os, re, time

import requests

from .engine import places_name_matches, SERVICE_WORD, BRAND_WEAK_GEO

POI_DIR = os.path.join(os.environ.get('STC_DATA_DIR') or os.path.expanduser('~/.cache/search-term-classifier'), 'osm_poi')
OVERPASS = ['https://overpass-api.de/api/interpreter',
            'https://overpass.kumi.systems/api/interpreter',
            'https://maps.mail.ru/osm/tools/overpass/api/interpreter']
UA = {'User-Agent': 'search-term-classifier/0.1 (search-term location fallback)'}
OSM_BOX_KM = 80           # covers satellite towns (Calgary: Airdrie, Cochrane, Okotoks) for LEAK detection
POI_MAX_AGE_DAYS = 30
POI_KEYS = ['amenity', 'shop', 'office', 'healthcare', 'tourism', 'craft', 'leisure', 'club']
NOT_A_BUSINESS = {'parking', 'parking_entrance', 'parking_space', 'bench', 'waste_basket', 'bicycle_parking',
                  'toilets', 'atm', 'vending_machine', 'post_box', 'telephone', 'charging_station',
                  'bus_station', 'bus_stop', 'ferry_terminal', 'taxi', 'shelter', 'platform', 'stop_position',
                  'fountain', 'drinking_water', 'bicycle_rental', 'recycling', 'waste_disposal', 'clock',
                  'picnic_table', 'playground', 'pitch', 'park', 'garden', 'track', 'swimming_pool',
                  'motorcycle_parking', 'loading_dock', 'grit_bin', 'hunting_stand', 'dog_park', 'slipway'}

# OSM tag -> Google-style place types (the review pass rejects resolutions by Google type, e.g. 'lodging')
_TYPE_MAP = {
    'dentist': ['dentist', 'health'], 'doctors': ['doctor', 'health'], 'clinic': ['doctor', 'health'],
    'hospital': ['hospital', 'health'], 'pharmacy': ['pharmacy', 'health'], 'chemist': ['pharmacy', 'store'],
    'physiotherapist': ['physiotherapist', 'health'], 'optometrist': ['health'], 'psychotherapist': ['health'],
    'veterinary': ['veterinary_care'], 'school': ['school'], 'college': ['school'], 'university': ['university'],
    'kindergarten': ['school'], 'place_of_worship': ['church'], 'restaurant': ['restaurant', 'food'],
    'fast_food': ['restaurant', 'food'], 'cafe': ['cafe', 'food'], 'bar': ['bar'], 'pub': ['bar'],
    'hotel': ['lodging'], 'motel': ['lodging'], 'guest_house': ['lodging'], 'hostel': ['lodging'],
    'apartment': ['lodging'], 'camp_site': ['campground'], 'caravan_site': ['rv_park'],
    'townhall': ['city_hall', 'local_government_office'], 'government': ['local_government_office'],
    'car_repair': ['car_repair'], 'car_wash': ['car_wash'], 'fuel': ['gas_station'], 'gym': ['gym'],
    'fitness_centre': ['gym'], 'beauty': ['beauty_salon'], 'hairdresser': ['hair_care'], 'spa': ['spa'],
    'estate_agent': ['real_estate_agency'], 'insurance': ['insurance_agency'], 'lawyer': ['lawyer'],
    'golf_course': ['golf_course'], 'storage_rental': ['storage'], 'car_rental': ['car_rental'],
    'travel_agency': ['travel_agency'],
}


# Google place type -> the OSM-style value the family checks use
_G2OSM = {'dentist': 'dentist', 'doctor': 'doctors', 'hospital': 'hospital', 'pharmacy': 'pharmacy',
          'drugstore': 'pharmacy', 'physiotherapist': 'physiotherapist', 'lodging': 'hotel',
          'veterinary_care': 'veterinary', 'school': 'school', 'university': 'university', 'restaurant': 'restaurant'}


def osm_types(key, value):
    t = list(_TYPE_MAP.get(value, []))
    if key == 'shop' and 'store' not in t:
        t.append('store')
    if key == 'healthcare' and 'health' not in t:
        t.append('health')
    return t + [f'osm:{key}={value}']


def _centres(mf):
    circles = (mf.get('geo_targeting') or {}).get('circles')
    if circles:
        return [(float(c['lat']), float(c['lng'])) for c in circles]
    return [(float(mf['clinic_lat']), float(mf['clinic_lng']))]


def search_box(mf, km=OSM_BOX_KM):
    """(south, west, north, east) covering every targeting centre + km padding."""
    cs = _centres(mf)
    lats = [c[0] for c in cs]
    dlat = km / 111.0
    dlng = km / (111.0 * max(0.2, math.cos(math.radians(sum(lats) / len(lats)))))
    return (round(min(lats) - dlat, 3), round(min(c[1] for c in cs) - dlng, 3),
            round(max(lats) + dlat, 3), round(max(c[1] for c in cs) + dlng, 3))


def _hav(a, b, c, d):
    r = math.radians
    x = math.sin(r(c - a) / 2) ** 2 + math.cos(r(a)) * math.cos(r(c)) * math.sin(r(d - b) / 2) ** 2
    return 12742 * math.asin(math.sqrt(x))


# Words that carry no brand identity: intent, filler, business-type nouns. A term needs >=1 word OUTSIDE these
# (and outside the service families below) before OSM is asked at all - a bare service query never 'resolves'.
GENERIC = set("""near me nearby best top cheap cheapest affordable low cost price prices good great local open now today
tonight same day new find need looking for in at on the a an of and or to my your with by from is are 24 7 hour hours
emergency urgent walk walkin appointment appointments book booking accepting patients clinic clinics centre center
office offices group associates care co inc ltd service services family general cosmetic pediatric paediatric kids kid
children child adult adults senior seniors professional specialist specialists st canada canadian hours hour reviews
review phone number contact location locations address yyc yeg yvr yyz yow yhz ywg yxe yqr
north south east west northwest northeast southwest southeast nw ne sw se downtown uptown midtown central
ave avenue street rd road blvd boulevard trail tr way drive cres crescent hwy highway
treatment treatments procedure procedures repair before after home healthy public free plus
where what how why when which who whom whose go get can could should would does did do is are was were will
there here this that these those it its than then""".split())
CLINIC_WORDS = {'clinic', 'clinics', 'centre', 'center', 'office', 'offices'}
GENERIC -= CLINIC_WORDS


def _is_generic(w):
    # the engine's dental service vocabulary ('cleaning', 'surgery', 'whitening'...) is never a brand word;
    # 'smile(s)' stays a brand word (WEAK, below)
    return w in GENERIC or (SERVICE_WORD.match(w) is not None and not w.startswith('smile'))  # 'smileworks' = brand

# Service families: a term containing one of these words may only resolve to a business that IS that kind of
# business (OSM type) or carries a word of the same family in its name ('crowfoot dental' != Crowfoot Wine & Spirits).
FAMILIES = {
    'dental': ({'dentist'}, set("""dental dentist dentists dentistry denture dentures denturist orthodontist
        orthodontists orthodontic orthodontics ortho braces invisalign teeth tooth oral implant implants endodontist
        endodontics periodontist periodontics prosthodontist prosthodontics prosthodontic veneer veneers crown
        crowns whitening filling fillings extraction extractions wisdom aligner aligners root canal cavity cavities
        checkup checkups xray xrays tmj gum gums dent halitosis sedation hygienist hygienists dentiste dentistes
        dentaire clinique""".split())),
    'pharmacy': ({'pharmacy', 'chemist'}, set('pharmacy pharmacies pharmacist drugstore drug drugs rx apothecary'.split())),
    'physio': ({'physiotherapist'}, set('physio physiotherapy physiotherapist physiotherapists physical therapy therapist rehab rehabilitation chiropractor chiro massage'.split())),
    'medical': ({'doctors', 'clinic', 'hospital'}, set('medical medicine physician physicians hospital'.split())),
    'counselling': ({'psychotherapist', 'psychologist', 'counselling'}, set('counselling counseling counsellor counselor therapy therapist therapists psychologist psychologists psychology psychotherapy psychotherapist mental wellness'.split())),
    'optical': ({'optometrist', 'optician'}, set('optometrist optometry optical optician eye eyes vision glasses'.split())),
    'vet': ({'veterinary'}, set('vet vets veterinary veterinarian animal pet'.split())),
    # 'dr lui' / 'calgary clinic' -> must be a health business ('The Lui' hairdresser, 'Robertson College' no)
    'health': ({'dentist', 'doctors', 'clinic', 'hospital', 'physiotherapist', 'optometrist',
                'psychotherapist', 'podiatrist', 'chiropractor', 'dentures', 'medical_supply', 'hearing_aids'},
               set('dr dre doctor doctors dds dmd clinic clinics'.split())),
    'lodging': ({'hotel', 'motel', 'guest_house', 'hostel', 'apartment'}, set('hotel hotels motel inn suites lodge resort'.split())),
}
_FAMILY_OF = {w: f for f, (_, ws) in FAMILIES.items() for w in ws}
_FAMILY_OF.update({w[:-1]: f for w, f in list(_FAMILY_OF.items()) if w.endswith('s') and len(w) > 4 and w[:-1] not in _FAMILY_OF})
_CLINIC_NAME = {'dr', 'doctor', 'doctors', 'clinic', 'clinics', 'medical', 'medicentre', 'hospital', 'physician',
                'physicians', 'dental', 'dentist', 'dentistry', 'denture', 'dentures'}
_HEALTH_WORDS = set().union(*(ws for f, (_, ws) in FAMILIES.items() if f not in ('lodging', 'pharmacy')))
# Words that CONFIRM a business's kind from its NAME. Narrower than the term-side families: 'crown', 'root',
# 'filling', 'gum' are dental in a search but ordinary words in a name ('Crown School', 'Root Cellar').
NAME_CONFIRM = {
    'dental': set("""dental dentist dentists dentistry denture dentures denturist orthodontist orthodontists
        orthodontic orthodontics ortho braces endodontist endodontics periodontist periodontics prosthodontist
        prosthodontics teeth tooth oral implant implants smile smiles""".split()),
}

# Sub-kinds a service word demands of a NAME on neighbourhood-only terms ('m brace orthodontics airdrie' needs an
# orthodontic name, not West Hill Dental). Words not listed here must appear literally in the name.
_KIND = {}
for _words, _need in (
        ('dental dentist dentists dentistry', 'dental dentist dentists dentistry denture dentures orthodontics orthodontist ortho oral smile smiles'),
        ('orthodontist orthodontists orthodontic orthodontics ortho braces brace invisalign aligner aligners', 'orthodontist orthodontists orthodontic orthodontics ortho braces'),
        ('denture dentures denturist', 'denture dentures denturist'),
        ('pharmacy pharmacist drugstore', 'pharmacy pharmacist drugstore drug'),
        ('physio physiotherapy physiotherapist', 'physio physiotherapy physiotherapist rehab')):
    for _w in _words.split():
        _KIND[_w] = set(_need.split())

# Brand-ish everyday words: required when present, but never enough ON THEIR OWN to resolve a term
# ('smile dental calgary' must not pick the nearest '<X> Smile Dental').
WEAK = {'smile', 'smiles', 'dental', 'care', 'health', 'wellness', 'life', 'city'} | set(BRAND_WEAK_GEO)


_TOK = re.compile(r"[^a-z0-9]+")
_ADDRESS = re.compile(r"\b\d{2,}\w*\b.*\b(ave|avenue|st|street|rd|road|dr|drive|blvd|boulevard|trail|tr|way|cres|crescent|hwy|highway|blackfoot|macleod|crowchild|deerfoot)\b")


def _toks(s):
    s = re.sub(r"['’]s\b", "", (s or '').lower())          # "children's" -> "children" (no stray 's')
    return [w for w in _TOK.split(s) if len(w) > 1]


def _same(a, b):
    return a == b or a + 's' == b or b + 's' == a


def _glued(tok, seq):
    """tok == 2+ adjacent words of seq joined ('docbraces' == 'doc'+'braces'), each piece >= 3 chars."""
    for i in range(len(seq)):
        if len(seq[i]) < 3:
            continue
        acc = seq[i]
        for j in range(i + 1, len(seq)):
            if len(seq[j]) < 3:
                break
            acc += seq[j]
            if acc == tok:
                return True
            if len(acc) >= len(tok):
                break
    return False


_ENG = None


def _english():
    global _ENG
    if _ENG is None:
        f = os.path.join(os.path.dirname(__file__), 'english_words.txt')
        _ENG = {l.strip().lower() for l in open(f)} if os.path.exists(f) else set()
    return _ENG


def _download_tile(box):
    s, w, n, e = box
    sel = ''.join(f'nwr["name"]["{k}"]({s},{w},{n},{e});' for k in POI_KEYS)
    q = f'[out:json][timeout:180];({sel});out center tags;'
    last = None
    for attempt in range(3):
        for ep in OVERPASS:
            try:
                r = requests.post(ep, data={'data': q}, headers=UA, timeout=200)
                if r.status_code == 200 and r.text.lstrip().startswith('{'):
                    return r.json().get('elements', []), None
                last = f'{ep.split("/")[2]}: HTTP {r.status_code}'
            except Exception as ex:  # noqa: BLE001 - try the next mirror
                last = f'{ep.split("/")[2]}: {type(ex).__name__}'
        time.sleep(15 * (attempt + 1))
    return None, last


def _download(box, log=print, tiles=3):
    """Download the box as tiles x tiles pieces (big single queries get 504s on busy mirrors).
    Returns (elements, complete?)."""
    s, w, n, e = box
    dn, de = (n - s) / tiles, (e - w) / tiles
    out, failed = [], []
    for a in range(tiles):
        for b in range(tiles):
            tb = (round(s + a * dn, 4), round(w + b * de, 4), round(s + (a + 1) * dn, 4), round(w + (b + 1) * de, 4))
            els, err = _download_tile(tb)
            if els is None:
                failed.append(err)
            else:
                out.extend(els)
    if failed:
        log(f'   !! {len(failed)}/{tiles * tiles} OSM tiles failed on every mirror ({failed[0]}) -> partial index this run')
    return out, not failed


class OsmLookup:
    def __init__(self, mf, log=print):
        self.mf = mf
        self.log = log
        self.centres = _centres(mf)
        self.box = search_box(mf)
        self.geo_stop = set()
        for w in (mf.get('city'), mf.get('province')):
            self.geo_stop.update(_toks(w))
        self.area = [re.compile(mf[k]) for k in ('in_area_regex', 'out_area_regex') if mf.get(k)]
        self.pois = None          # loaded lazily by ensure_index()
        self.by_tok = {}
        self.memo = {}
        self.errors = []

    # ---- index -------------------------------------------------------------------------------------------
    def _path(self):
        h = hashlib.md5(json.dumps(self.box).encode()).hexdigest()[:10]
        return os.path.join(POI_DIR, f"{self.mf.get('client', 'client')}_{h}.json".replace('/', '_'))

    def ensure_index(self):
        """Load (or download once) the area's named-business index. Returns False if unavailable."""
        if self.pois is not None:
            return bool(self.pois)
        p = self._path()
        # 2026-11-23: PRIMARY source = the province business list built from Geofabrik's full province file
        # (classifier/osm_province.py; built on first use, refreshed after 30 days). It lands in POI_DIR, so the
        # reuse step below picks it up together with any overlapping lists; Overpass is only the last resort.
        from .osm_province import ensure_region
        ensure_region(self.mf, self.log)
        fresh = False
        reused = self._reuse_existing()
        if not reused:
            fresh = os.path.exists(p) and (time.time() - os.path.getmtime(p)) < POI_MAX_AGE_DAYS * 86400
        if fresh:
            self.pois = json.load(open(p))
        elif reused:
            # 2026-11-23 (user): reuse business lists already downloaded for other clients whose area overlaps
            # (one client's box sits inside another's) instead of waiting on the busy public map servers.
            self.pois = reused
        else:
            self.log(f'   downloading OpenStreetMap businesses for box {self.box} (one-off, ~1-3 min)...')
            els, complete = _download(self.box, self.log)
            if not els and os.path.exists(p):
                self.errors.append('overpass download failed')
                self.pois = json.load(open(p))      # stale index beats none
            else:
                pois, seen = [], set()
                for el in els:
                    tags = el.get('tags') or {}
                    co = el.get('center') or el
                    key = next((k for k in POI_KEYS if k in tags), None)
                    name = (tags.get('name') or '').strip()
                    if not key or not name or tags[key] in NOT_A_BUSINESS or 'lat' not in co:
                        continue
                    sig = (name.lower(), round(co['lat'], 4), round(co['lon'], 4))
                    if sig in seen:
                        continue
                    seen.add(sig)
                    pois.append([name, co['lat'], co['lon'], key, tags[key]])
                self.pois = pois
                if complete:
                    os.makedirs(POI_DIR, exist_ok=True)
                    tmp = p + '.tmp'
                    json.dump(pois, open(tmp, 'w'))
                    os.replace(tmp, p)
                    self.log(f'   OSM index: {len(pois)} named businesses saved -> {os.path.basename(p)}')
                else:
                    if not pois:
                        self.errors.append('overpass download failed')
                    self.log(f'   OSM index: {len(pois)} businesses (PARTIAL, not saved - retried next run)')
        self._add_google_cache()
        for i, poi in enumerate(self.pois):
            seq = _toks(poi[0])
            keys = set(seq)
            for a in seq:                       # singular/plural variants
                keys.add(a[:-1] if a.endswith('s') else a + 's')
            for j in range(len(seq) - 1):       # glued adjacent pairs ('doc braces' found by 'docbraces')
                keys.add(seq[j] + seq[j + 1])
            for k in keys:
                self.by_tok.setdefault(k, []).append(i)
        return bool(self.pois)

    def _reuse_existing(self, min_pois=500):
        """Businesses inside this client's box taken from every index already on disk (any client).
        Used when this box has no index of its own; None if they hold too few businesses to be useful."""
        s, w, n, e = self.box
        out, seen, files = [], set(), 0
        for f in sorted(os.listdir(POI_DIR)) if os.path.isdir(POI_DIR) else []:
            if not f.endswith('.json'):
                continue
            try:
                pois = json.load(open(os.path.join(POI_DIR, f)))
            except Exception:  # noqa: BLE001 - a broken file is just skipped
                continue
            hit = 0
            for poi in pois:
                if s <= poi[1] <= n and w <= poi[2] <= e:
                    sig = (poi[0].lower(), round(poi[1], 4), round(poi[2], 4))
                    if sig not in seen:
                        seen.add(sig); out.append(poi); hit += 1
            files += bool(hit)
        if len(out) < min_pois:
            return None
        self.log(f'   OSM index: reusing {len(out)} businesses already downloaded for overlapping areas '
                 f'({files} file(s)) - no new download')
        return out

    def _add_google_cache(self):
        """2026-11-23: also index every business Google Places already returned (places_cache.json, ~30k
        entries with coordinates). They are filed under the search term that first found them, so a new wording
        of the same name ('dr vantasse calgary' vs the cached 'Northfield Dental Centre - Dr. Simon
        Vantasse') never reused them. Same strict matching as OSM; kept only inside this client's box."""
        f = os.path.join(os.environ.get('STC_DATA_DIR') or os.path.expanduser('~/.cache/search-term-classifier'), 'places_cache.json')
        if not os.path.exists(f):
            return
        s, w, n, e = self.box
        seen = {(p[0].lower(), round(p[1], 3), round(p[2], 3)) for p in self.pois}
        added = 0
        for v in json.load(open(f)).values():
            if not v or 'lat' not in v or not v.get('name'):
                continue
            if not (s <= v['lat'] <= n and w <= v['lng'] <= e):
                continue
            sig = (v['name'].lower(), round(v['lat'], 3), round(v['lng'], 3))
            if sig in seen:
                continue
            seen.add(sig)
            gt = v.get('types') or []
            val = next((_G2OSM[t] for t in gt if t in _G2OSM), gt[0] if gt else 'establishment')
            self.pois.append([v['name'], v['lat'], v['lng'], 'google', val, list(gt) + ['src:google-cache']])
            added += 1
        if added:
            self.log(f'   + {added} businesses from earlier Google Places results indexed')

    # ---- matching ----------------------------------------------------------------------------------------
    def _parts(self, term):
        """-> (tseq, required distinctive words, optional neighbourhood words, service families in the term)."""
        tseq = _toks(term)
        fams = {_FAMILY_OF[w] for w in tseq if w in _FAMILY_OF}
        dist = [w for w in tseq if not _is_generic(w) and w not in _FAMILY_OF and w not in self.geo_stop
                and not w.isdigit()]
        # neighbourhood phrases matched by the client's area regexes are optional ('vivo dental tuscany') unless
        # they are the ONLY distinctive words ('crowfoot dental', 'airdrie dental' name real clinics)
        low = ' '.join(tseq)
        geo = set()
        for rx in self.area:
            for m in rx.finditer(low):
                geo.update(_toks(m.group(0)))
        req = [w for w in dist if w not in geo]
        if not any(w not in WEAK for w in req):
            req = dist                 # 'brentwood dental village': 'village' alone can't carry it -> brentwood required
        opt = [w for w in dist if w not in req]
        return tseq, req, opt, fams

    def _geo_only(self, term):
        tseq, req, opt, _ = self._parts(term)
        low = ' '.join(tseq)
        return bool(req) and not opt and all(any(w in _toks(m.group(0)) for rx in self.area for m in rx.finditer(low))
                                             for w in req)

    def _has(self, w, nseq, nset, tseq):
        if any(_same(w, x) for x in nset) or _glued(w, nseq):
            return True
        return any(len(x) >= 6 and _glued(x, tseq) and w in x for x in nset)   # 'doc braces' vs 'Docbraces'

    def strict_match(self, term, name, osm_value=None, osm_key=None):
        """Every required distinctive word of the term is in the name, and the business fits the term's service."""
        tseq, req, _, fams = self._parts(term)
        if not req:
            return False
        if osm_value == 'veterinary' and 'vet' not in fams:
            return False
        nseq = _toks(name)
        nset = set(nseq)
        if all(w in WEAK for w in req):
            return False
        if not all(self._has(w, nseq, nset, tseq) for w in req):
            return False
        if self._geo_only(term) and not fams:
            return False                       # a bare neighbourhood/town name ('crowfoot') is a place, not a business
        if self._geo_only(term):
            # every service word of a neighbourhood-only term must be backed by the name itself
            geo = set(req)
            for w in tseq:
                if w in geo or w in self.geo_stop or (w in GENERIC and w not in _FAMILY_OF) or w.isdigit():
                    continue
                if w in _KIND:
                    if not (nset & _KIND[w]):
                        return False
                elif not any(_same(w, x) for x in nset):
                    return False
            # 'crowfoot dental' names a real clinic, but 'airdrie dental' is closer to a generic local search: the
            # name may hold NOTHING beyond the term's own words + generic/service words ('Crowfoot Dental' ok,
            # 'South Airdrie Smiles' / 'Crowfoot Wine & Spirits' no)
            extra = [x for x in nseq if not _is_generic(x) and _FAMILY_OF.get(x) not in fams | {None} and not any(_same(x, w) for w in tseq)]
            extra += [x for x in nseq if not _is_generic(x) and x not in _FAMILY_OF and not any(_same(x, w) for w in tseq)]
            if extra:
                return False
        for f in fams:
            types, words = FAMILIES[f]
            if f == 'health':
                # 'crowfoot clinic' / 'dr smith' want a doctor or clinic: an optometrist/physio/massage named
                # Crowfoot/Smith is a guess. Clinic-type tag, or a doctor/clinic word in the name.
                if osm_value not in ('doctors', 'clinic', 'hospital', 'dentist') and not (nset & _CLINIC_NAME):
                    return False
            elif osm_value not in types and not (nset & NAME_CONFIRM.get(f, words)):
                return False
        return True

    def lookup(self, term):
        """{'name','lat','lng','types','src':'osm'} for a confident match, else None. Local, no network."""
        k = term.lower()
        if k in self.memo:
            return self.memo[k]
        out = None
        if _ADDRESS.search(k):
            self.memo[k] = None      # a street address ('5504 macleod trail sw') is not a business name
            return None
        if self.ensure_index():
            tseq, req, _, tfams = self._parts(term)
            if req:
                cand = set(self.by_tok.get(req[0], []))
                if len(tseq) > 1:                      # 'doc braces' -> index key 'docbraces'
                    for j in range(len(tseq) - 1):
                        cand |= set(self.by_tok.get(tseq[j] + tseq[j + 1], []))
                best = None
                partial_names = []
                for i in cand:
                    name, lat, lng, key, val = self.pois[i][:5]
                    gtypes = self.pois[i][5] if len(self.pois[i]) > 5 else None
                    if not (places_name_matches(term, name) and self.strict_match(term, name, val, key)):
                        continue
                    d = min(_hav(c[0], c[1], lat, lng) for c in self.centres)
                    extra = sum(1 for x in _toks(name) if not _is_generic(x)
                                and (x not in _FAMILY_OF or (_FAMILY_OF[x] not in tfams
                                                             and (tfams or _FAMILY_OF[x] == 'lodging')))
                                and not any(_same(x, w) for w in tseq))
                    svc_extra = sum(1 for x in _toks(name) if x in _FAMILY_OF and not any(_same(x, w) for w in tseq))
                    rank = (extra, svc_extra, d)   # closest NAME first ('costco' -> Costco, not Costco Pharmacy)
                    if extra:
                        partial_names.append(name)
                    if best is None or rank < best[0]:
                        best = (rank, {'name': name, 'lat': lat, 'lng': lng, 'types': gtypes or osm_types(key, val),
                                      'src': 'google-cache' if gtypes else 'osm'})
                out = best[1] if best else None
                if best and best[0][0] > 0 and len(req) < 2 and req[0] in _english():
                    # ONE everyday word + extra words in the name ('forest dental' -> Forest Heights Dental) = a guess.
                    # A made-up brand/surname ('sayahh', 'dhol', 'smileworks') is distinctive enough on its own.
                    out = None
        self.memo[k] = out
        return out

    # API used by classify.py
    def available(self):
        return self.ensure_index()

    def hit(self, term):
        return self.lookup(term) if self.pois else None

    def cached(self, term):
        """True once the index is loaded (the term has been 'asked' of OSM)."""
        return bool(self.pois)
