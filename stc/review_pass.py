#!/usr/bin/env python3
"""classifier/review_pass.py — second-stage REVIEW PASS (2026-09-28).

The engine is deliberately conservative (owner rules: a NAME is never killed, a SERVICE term is at worst
review, out-of-area geo goes to review). This stage applies the owner's REVIEW rules — the ones applied by
hand for Harbourview on 2026-07-26 and 2026-09-28 — to the engine's NEEDS REVIEW rows only. It is
config-driven (classifier/verticals/<vertical>.json + classifier/geo_gazetteer.json + the client manifest +
the services JSON) and writes rule + evidence into the Audit columns. Order, first match wins:
  R0 own keyword   all tokens of a targeted keyword that carries a distinctive token (a place, a brand,
                   a competitor) -> RELEVANT, unless the term is tourism/short-stay. THE CLIENT'S KEYWORD
                   LIST OUTRANKS THE GEO RULE (owner 2026-09-28: 'you ignored the targeting keyword list');
                   an out-of-area place in it is noted as a targeting conflict, not used to kill the term.
  R1 geo leak      out-of-area place typed, no local place, not resolved inside targeting
                   -> manifest review_pass.out_of_area_verdict (default NEEDS REVIEW = engine behaviour)
  R2 tourism       vertical tourism words              -> NEEDS REVIEW (owner keeps the call)
  R3 purchase      vertical purchase words             -> NEEDS REVIEW
  R7 landlord URL  www/.com/.ca search, not a platform -> NEEDS REVIEW (a business name is never killed)
  R4 kills         listings platform, gov/admin/research, named care (review), generic care, student,
                   off-vertical, other product, services-JSON niche=false per not_offered_action
                   ('flag' = NEEDS REVIEW whenever the client ALSO bids on that niche)
  R5 local entity  Places/competitor resolved INSIDE targeting -> review_pass.in_radius_competitor
                   (default NEEDS REVIEW)
  R6 generic       every token is vertical vocabulary / an offered service from the services JSON
                   (misspelling-tolerant) -> RELEVANT; a Places hit on such a phrase is noise
  R7 keep          named entity outside targeting / unresolved name -> NEEDS REVIEW with the reason
Mutates records in place (verdict + audit) and returns {rule -> [count, cost]}. Self-tests: run_review_selftests().
"""
import json, os, re, unicodedata
from .engine import load_vertical_config, _damerau, svc_offer_blob, topic_rx, topic_literals

HERE = os.path.dirname(os.path.abspath(__file__))
FILLER = set("for to in on at of the a an and or with near me my by from all any à a de du des le la les un une en et pour avec".split())

# words that never make a business name on their own: quality/price/intent modifiers, compass words, business suffixes
OUT_FILLER = set("best top good great cheap cheapest affordable free low cost price prices pricing local area areas city county town downtown "
                 "north south east west northeast northwest southeast southwest nearest closest close around open now today new "
                 "reviews review rated online virtual find get need looking who what where how much is are do does can i s".split())
OUT_TYPE = set("clinic clinics centre center centres centers office offices group practice associates services studio".split())   # interchangeable business-type words

def norm(s):
    s = unicodedata.normalize('NFKD', (s or '').lower()).encode('ascii', 'ignore').decode()
    return re.sub(r'\s+', ' ', re.sub(r"[^a-z0-9$ ]+", ' ', s)).strip()

def has(t, pats):
    """First pattern (regex fragment) matching on whole tokens, else None."""
    for p in pats or []:
        if re.search(r'(?<![a-z0-9])' + p + r'(?![a-z0-9])', t):
            return p
    return None

def _gazetteer():
    try:
        return json.load(open(os.path.join(HERE, 'geo_gazetteer.json')))
    except (OSError, ValueError):
        return {}

def _place_pat(name):
    return re.escape(norm(name)).replace(r'\ ', r'[ -]+')

def _phrase_pat(phrase):
    toks = [x for x in re.split(r'[^a-z0-9àâäéèêëîïôöùûüç]+', phrase.lower()) if x and x not in ('or', 'and', 'the', 'of')]
    return r"\b" + r"\s+".join((re.escape(x[:-1]) if x.endswith('y') and len(x) > 4 else re.escape(x)) + r"\w*" for x in toks) if toks else None

def _niche_rx(key, synonyms=None):
    """services-JSON niche key (+ vertical-config synonyms, e.g. chiro / ostéopathe / pelvien) -> stemmed phrase regex."""
    pats = [p for p in [_phrase_pat(key)] + [_phrase_pat(s) for s in (synonyms or [])] if p]
    return re.compile("(?:" + "|".join(pats) + ")", re.I) if pats else None

# a services-JSON key naming a PERSON'S JOB TITLE (dermatologist, chiropractor, dentist, therapist...) — searchers for a
# title the team does not hold often want a service the client DOES perform, so a bare boolean false must not kill it.
TITLE_RX = re.compile(r"(?:ologists?|ologues?|iatrists?|opractors?|odontists?|icians?|urgeons?|herapists?|ounsell?ors?|octors?"
                      r"|hysicians?|urses?|urists?|dentists?|dietitians?|nutritionists?|pharmacists?|midwi(?:fe|ves)|doulas?"
                      r"|naturopaths?|osteopaths?|podiatrists?|optometrists?|audiologists?|acupuncturists?|rmts?)$")
# niche actions that park a term in NEEDS REVIEW (never kill); 'review' is the legacy vertical not_offered_action value
REVIEW_KINDS = ('title', 'feature', 'brand', 'undecided')
KIND_WHY = {'title': "is a job title nobody on the team holds — searchers often want a service the client does perform; one client decision for the whole cluster (bid with a service angle, or negative)",
            'feature': "is a feature/payment option the client does not offer — client decision",
            'brand': "is a product brand the client does not carry — client decision",
            'undecided': "is marked not offered BUT the account bids on it — undecided keyword conflict: set conflict_decisions.{k} = keep | not_offered in the manifest"}

def parse_location(loc):
    """engine Location string -> (name, dist_km, within) ; (None, None, None) when absent/no-match/not looked up."""
    m = re.match(r'(.+?) — ([\d.]+)km from target \((within|beyond)', loc or '')
    if not m:
        return None, None, None
    return m.group(1), float(m.group(2)), m.group(3) == 'within'


class ReviewPass:
    def __init__(self, mf, services=None, cfg=None):
        self.mf = mf
        self.svc = services or mf.get('services') or {}
        self.cfg = cfg if cfg is not None else (load_vertical_config(mf.get('vertical')) or {})
        c = self.cfg
        rp = mf.get('review_pass') or {}
        self.out_verdict = rp.get('out_of_area_verdict', 'NEEDS REVIEW')
        self.in_radius_verdict = rp.get('in_radius_competitor', 'NEEDS REVIEW')
        self.radius = float(mf.get('radius_km') or 0) or None
        self.in_rx = re.compile(mf.get('in_area_regex') or r'(?!x)x', re.I)
        self.out_rx = re.compile(mf.get('out_area_regex') or r'(?!x)x', re.I)
        self.nearme = c.get('nearme') or ['near me', 'nearby']
        # gazetteer backstop: national place names that are NOT this client's in-area/city/province
        gz = _gazetteer()
        aliases = gz.get('province_aliases') or {}
        own_prov = norm(mf.get('province') or '')
        own = {norm(mf.get('city') or ''), own_prov} | {norm(a) for a in aliases.get(own_prov, [])}
        others = [a for pv, al in aliases.items() if pv != own_prov for a in al if len(a) <= 3 and a not in ('on', 'ab', 'pe', 'nu', 'nt', 'yt')]   # other provinces' abbreviations that are not English words
        self.gaz = [p for p in (gz.get('provinces', []) + gz.get('cities', []) + gz.get('foreign', []) + others)
                    if norm(p) not in own and not self.in_rx.search(p)]
        self.gaz_pats = [_place_pat(p) for p in self.gaz] + list(gz.get('patterns', []))
        # coverage geo (own city/province in any spelling, 'canada') is vocabulary for the generic-phrase test
        self.geo_ok = {w for o in own for w in o.split()} | {'canada', 'canadian'}
        self.own_prov = {own_prov} | {norm(a) for a in aliases.get(own_prov, [])}   # province-level tokens: coverage, NOT a local place
        self.vocab = set(norm(w) for w in (mf.get('vertical_terms') or [])) | set((c.get('vocab') or '').split())
        self.vocab |= {w for ct in (c.get('core_terms') or []) for w in norm(ct).split() if len(w) > 1}   # 2026-12-04 vertical pack head words
        # 2026-09-28 (owner): the services JSON is positive evidence — every word of an offered service/feature and
        # of a TRUE niche is vocabulary, so 'cat friendly apartments' or 'apartment with indoor parking' is generic-offered.
        for item in list(self.svc.get('services_offered') or []) + list(self.svc.get('accepts') or []):
            self.vocab |= {w for w in norm(item).split() if w not in FILLER and len(w) > 1}
        for k, v in list((self.svc.get('niches_offered') or {}).items()) + list((self.svc.get('specialties_offered') or {}).items()):
            if v is True and not str(k).startswith('_'):
                self.vocab |= set(re.split(r'[^a-z0-9]+', str(k).lower())) - {''}
        self.fuzzy_core = c.get('fuzzy_core') or []
        # targeted keywords -> token sets (minus filler); a term containing ALL tokens of one = client's own keyword
        self.kw_all = sorted({norm(k) for k in list(mf.get('targeted_keywords') or []) + list(mf.get('report_keywords') or [])})   # keyword sheet + the report's Keyword column: conflict detection only
        self.kw_sets = []   # (keyword, required token set) — only keywords with a DISTINCTIVE token (place, brand, competitor, product word)
        for k in mf.get('targeted_keywords') or []:   # drive R0; generic ones ('apartments near me' -> {'apartments'}) would match everything
            toks = {w for w in norm(k).split() if w not in FILLER}
            distinct = {w for w in toks if w not in self.vocab and w not in self.geo_ok and not self.in_rx.search(w)}
            if not distinct:
                continue
            named = {w for w in distinct if not self.out_rx.search(w) and not has(w, self.gaz_pats)}   # brand/building words
            self.kw_sets.append((k, named if len(named) >= 2 else toks))   # 'gauvin road dieppe apartments' -> {'gauvin','road'}: the place word is
            # optional only when >=2 brand/building words remain; 'kijiji shediac' or 'house for sale shediac' keep every token
        # services-JSON niches that are FALSE -> (key, regex, action); action 'flag' when the client also bids on it
        self.niches = []
        acts = c.get('not_offered_action') or {}
        n_off = {str(k).lower(): v for k, v in list((self.svc.get('niches_offered') or {}).items()) + list((self.svc.get('specialties_offered') or {}).items()) if not str(k).startswith('_')}
        self.niche_true = {k for k, v in n_off.items() if v}
        syn = c.get('niche_synonyms') or {}
        # 2026-10-01 TYPED NOT-OFFERED (owner: "this always happens with the classifier" — medspa client 'dermatologist'
        # was killed as a not-offered SERVICE although it is a job TITLE the searchers' needs overlap with). Kinds:
        #   service  services_not_offered (+ legacy false keys that are not titles)  -> IRRELEVANT
        #   title    titles_not_held (+ legacy false keys that ARE titles)           -> NEEDS REVIEW, one cluster decision
        #   feature  features_not_offered                                             -> NEEDS REVIEW
        #   brand    brands_not_carried                                               -> NEEDS REVIEW
        # KEYWORD CONFLICT (the account bids on it) needs manifest conflict_decisions[key] = keep | not_offered;
        # undecided -> NEEDS REVIEW (never irrelevant). keep -> not a niche at all (keyword rescue works).
        self.decisions = {str(k).lower(): str(v).lower() for k, v in (mf.get('conflict_decisions') or {}).items() if not str(k).startswith('_')}
        self.niche_kind, self.warnings, self.undecided, self.auto_kept, self.kw_conflicts = {}, [], {}, {}, {}
        entries = {}
        for k, v in n_off.items():
            if v is False:   # 2026-09-28 (tidewaterphysio): None/'unknown' = NOT STATED on the site, never a not-offered kill (absence is not refusal)
                entries[k] = 'title' if TITLE_RX.search(k) else 'service'
                if entries[k] == 'title' and self.decisions.get(k) != 'not_offered':
                    self.warnings.append(f"legacy false key '{k}' is a job title -> treated as titles_not_held (review). "
                                         f"Move it to services_not_offered, or set conflict_decisions.{k}=not_offered, to kill it.")
        for field, kind in (('services_not_offered', 'service'), ('titles_not_held', 'title'),
                            ('features_not_offered', 'feature'), ('brands_not_carried', 'brand')):
            for it in self.svc.get(field) or []:
                k = re.sub(r'[^a-z0-9]+', '_', norm(it)).strip('_')
                if k:
                    entries[k] = kind   # typed list is explicit author intent: wins over the legacy boolean
        for k, kind in entries.items():
            rx = _niche_rx(k, syn.get(k))
            if not rx:
                continue
            dec = self.decisions.get(k)
            if dec == 'keep':
                continue   # owner: the client does want these leads -> not a niche
            act = acts.get(k, 'irrelevant') if kind == 'service' else kind
            hits = [kw for kw in self.kw_all if rx.search(kw)]
            if hits and dec != 'not_offered' and kind != 'service':
                # 2026-10-02 (owner: "isn't it bot's job to do it using json"): the bot decides from the JSON, no human
                # input. A title/feature/brand the account deliberately bids on = the client targets those searchers
                # -> not a niche (own keyword / engine verdict stands); the bid is still reported as a conflict.
                self.kw_conflicts[k] = hits
                self.auto_kept[k] = hits
                continue
            if hits and act != 'review':   # a vertical not_offered_action 'review' (Harbourview for_sale) is kept as configured
                act = 'flag'   # service not offered but bid: IRRELEVANT (owner 2026-09-28 rule), conflict reported
            elif dec == 'not_offered':
                act = 'irrelevant'   # an explicit decision kills a title/feature/brand too
            self.niche_kind[k] = kind
            self.niches.append((k, rx, act))
        # 2026-12-04 (owner: "what is not mentioned in json will stay irrelevant"): a vertical-pack TOPIC (concern / method /
        # title) that the services JSON does not mention is treated like a JSON-false service: IRRELEVANT, over near-me and
        # the in-area city. A topic the JSON does mention is offered vocabulary. Needs a services JSON; names stay in review.
        self.unlisted, self.unlisted_mixed_irrelevant = set(), (c.get('unlisted_mixed_action') == 'irrelevant')
        if self.svc and c.get('topics') and c.get('unlisted_topic_action') == 'irrelevant':
            _blob = svc_offer_blob(self.svc)
            for k, syns in c['topics'].items():
                trx = topic_rx(k, syns)
                if trx.search(_blob):
                    self.vocab |= topic_literals(k, syns)
                    continue
                if k in entries or self.decisions.get(k) == 'keep':
                    continue
                hits = [kw for kw in self.kw_all if trx.search(kw)]
                if hits:
                    self.kw_conflicts[k] = hits
                self.niche_kind[k] = 'service'
                self.niches.append((k, trx, 'flag' if hits else 'irrelevant'))
                self.unlisted.add(k)
        # 2026-09-28 (owner: "bot should filter json false"): a term naming a service the JSON marks FALSE is IRRELEVANT —
        # over near-me, over the in-area city, over the client's own keyword. The one exception is a MIXED term that also
        # names an OFFERED specialty ('physical therapy chiropractor', 'osteopath for vertigo'): owner's service rule keeps it in review.
        # 'offered' = the vertical's core professions (offered_phrases) + every specialty the JSON marks TRUE. Owner HARD rule
        # (Jun 17 + Sep 28 2026): a term naming a service the business performs is NEVER IRRELEVANT — a JSON-false term that also
        # names an offered service is a conflict for the human (-MIXED, NEEDS REVIEW). Payment/feature niches never count.
        self.offered_rx = [re.compile(_phrase_pat(p), re.I) for p in (c.get('offered_phrases') or []) if _phrase_pat(p)]
        self.offered_rx += [_niche_rx(k) for k, v in (self.svc.get('specialties_offered') or {}).items() if v is True and not str(k).startswith('_') and _niche_rx(k)]
        # self.kw_conflicts (niche key -> [keywords the account bids that name it]) is created above; auto-kept titles are already in it
        for k, rx, a in self.niches:
            hits = [kw for kw in self.kw_all if rx.search(kw)]   # a keyword naming the FALSE service is a conflict even when it also says 'physiotherapy'
            if hits:
                self.kw_conflicts[k] = hits
        conflict_kws = {kw for kws in self.kw_conflicts.values() for kw in kws}
        self.kw_sets = [(k, s) for k, s in self.kw_sets if norm(k) not in conflict_kws]   # R0 must not rescue a not-offered service
        self.nearme_beats = bool(rp.get('nearme_beats_not_offered', False))
        # vertical lists that stand in for a niche (list name -> niche key); skipped when the niche is TRUE
        self.niche_lists = {'tourism': 'short_term', 'rooms': 'rooms_for_rent', 'student': 'student_housing',
                            'care': 'senior_housing', 'furnished': 'furnished', 'dog': 'dog_friendly'}
        self.lists = {k: c.get(k) or [] for k in ('tourism', 'purchase', 'admin', 'portal', 'url_tokens', 'care_named', 'care', 'student', 'rooms', 'offvert', 'other_product', 'res_bad', 'res_bad_types')}
        # 2026-12-04: Latin-script languages (Spanish, French ...) are off-language only when the services JSON does not list
        # them — the pack's languages_latin word lists join the off-vertical kill list for the languages NOT offered.
        _langs = {str(x).strip().lower() for x in (self.svc.get('languages_offered') or [])}
        if self.svc.get('languages_offered'):
            for _lang, _pats in (c.get('languages_latin') or {}).items():
                if _lang not in _langs and not (norm(mf.get('province') or '') in ('quebec', 'new brunswick') and _lang == 'french'):
                    self.lists['offvert'] = list(self.lists['offvert']) + list(_pats)
        self.lists['furnished'] = c.get('furnished') or [r'furnished', r'meuble']
        self.lists['dog'] = c.get('dog') or [r'dogs?']
        self.comp_dist = {norm(x['name']): float(x['distance_km']) for x in mf.get('competitors') or [] if x.get('distance_km') not in (None, '')}

    # ── helpers ──────────────────────────────────────────────────────────────
    def _list_action(self, lname):
        """verdict for a vertical list acting as a niche: None=skip (niche true), 'review', 'irrelevant', 'flag'."""
        key = self.niche_lists.get(lname)
        if key in self.niche_true or self.decisions.get(key) == 'keep':
            return None
        act = (self.cfg.get('not_offered_action') or {}).get(key, 'review' if key not in {k for k, _, _ in self.niches} else 'irrelevant')
        for k, rx, a in self.niches:
            if k == key:
                act = a
        if act in ('irrelevant', 'flag', 'undecided'):
            hits = [kw for kw in self.kw_all if has(kw, self.lists[lname])]
            if hits:
                self.kw_conflicts[key] = sorted(set(self.kw_conflicts.get(key, [])) | set(hits))
                dec = self.decisions.get(key)
                if dec == 'keep':
                    return None
                act = 'flag' if dec == 'not_offered' else 'undecided'   # 2026-10-01: undecided conflict -> review, never a kill
                if act == 'undecided':
                    self.undecided[key] = sorted(set(self.undecided.get(key, [])) | set(hits))
        return act

    def kind_reason(self, k, act):
        why = KIND_WHY.get(act, '').replace('{k}', k)
        kws = self.undecided.get(k) or self.kw_conflicts.get(k)
        return f"'{k}' {why}" + (" (account bids " + ", ".join(f"'{x}'" for x in kws[:4]) + ")" if kws else "")

    def niche_act(self, key):
        return next((a for k, rx, a in self.niches if k == key), None)

    def has_offered(self, t, key=None):
        """the term also names a service the business performs (offered_phrases or a TRUE specialty)."""
        return any(rx.search(t) for rx in self.offered_rx)

    EMERG = re.compile(r"\b(emergency|emergencies|urgent|urgence)\b")
    QUESTION = re.compile(r"^(how|what|why|when|where|who|which|can|does|do|is|are|should|will)\b")

    def guarded(self, t, rec):
        """owner HARD rules that outrank a services-JSON-false kill: 'emergency' (non-question) -> engine verdict stands;
        a person/practice NAME (engine G3-* gate) -> never IRRELEVANT."""
        if (rec or {}).get('gate') in ('G0-EMERGENCY',) or (self.EMERG.search(t) and not self.QUESTION.search(t)):
            return 'emergency'
        if str((rec or {}).get('gate') or '').startswith('G3-'):
            # the engine only SUSPECTS a name on G3-*; it is a name when something distinctive is left after removing
            # the not-offered phrase, near-me words and in-area places ('glo orthodontics', 'east coast oral surgery'),
            # not when the rest is generic ('chiropractor bouctouche', 'osteopathe a proximite')
            rest = t
            for k, rx, a in self.niches:
                rest = rx.sub(' ', rest)
            rest = re.sub(r"\b(a|a proximite|proximite|autour|de|moi|pres|near|me|nearby|close|by|open|now|today)\b", ' ', rest)
            rest = self.in_rx.sub(' ', rest)
            if rest.strip() and not self.is_generic(rest.strip()):
                return 'name'
        return None

    def relevant_list_hit(self, t, rec):
        """2026-09-30 (vacuumdepot): vertical opt-in `relevant_row_lists` {list_name: verdict} applies a vertical list to rows
        the ENGINE called RELEVANT — for verticals whose brand/product vocab makes the engine pass off-vertical products
        ('dyson hair dryer') or big-box navigational searches ('shop vac costco'). Names/brand/staff (G3-*) and emergency
        searches are never touched (owner HARD rules). Unset = old behaviour (review pass sees NEEDS REVIEW rows only)."""
        spec = self.cfg.get('relevant_row_lists') or {}
        if not spec or str((rec or {}).get('gate') or '').startswith('G3-') or self.guarded(t, rec) == 'emergency':
            return None
        for lname, verdict in spec.items():
            hit = has(t, self.lists.get(lname) or [])
            if hit and verdict in ('IRRELEVANT', 'NEEDS REVIEW'):
                why = {'offvert': 'a different product (off-vertical), not something the business sells or services',
                       'admin': 'manual/customer-service/jobs/research lookup, not a buying or repair search',
                       'portal': 'navigational search for another retailer/platform; client decision (price-shopper vs negative)'}.get(lname, lname)
                return verdict, f'R8-{lname.upper()}-ON-RELEVANT', f"'{hit}' — {why}"
        return None

    def not_offered(self, t):
        """first services-JSON key that is FALSE and named in the term -> (key, mixed); mixed = an offered service is named too."""
        for k, rx, a in self.niches:
            if a != 'review' and rx.search(t):
                if k in self.unlisted and self.unlisted_mixed_irrelevant:
                    return k, False   # 2026-12-04: not in the JSON = irrelevant, even next to an offered word ('ocd therapy')
                return k, self.has_offered(t, k)
        return None

    def _conf(self, key):
        kws = self.kw_conflicts.get(key)
        return " — CONFLICT: the account bids " + ", ".join(f"'{k}'" for k in kws) + " on it; pause those keywords" if kws else ""

    def toks(self, t):
        return [w for w in re.split(r'[^a-z0-9$]+', t) if w]

    def fuzzy(self, w):
        if len(w) < 6 or not self.fuzzy_core:
            return False
        for h in self.fuzzy_core:
            if w[:2] != h[:2]:
                continue
            thr = 1 if max(len(w), len(h)) <= 7 else 2
            if _damerau(w, h, thr) <= thr:
                return True
        return False

    def is_generic(self, t):
        """Every token is vertical vocabulary, a number/price, a misspelt core noun, or coverage geo
        (own city/province/in-area place) -> a generic rental phrase with no name in it."""
        geo = set(self.geo_ok)
        for mm in self.in_rx.finditer(t):
            geo.update(mm.group(0).split())
        for w in self.toks(t):
            if w in self.vocab or w in geo or re.fullmatch(r'\$?\d+(?:st|nd|rd|th|k|bhk|br|bed|beds|bath|ba|sq|sqft|ft|pi|m2|bdrm|bdr)?', w) or self.fuzzy(w):
                continue
            return False
        return True

    def out_only(self, t, outa, name, gate=None):
        """Owner 2026-12-04 (uniform, every vertical): True when the term is ONLY a service + a place outside the radius —
        nothing is left once service vocabulary, the outside place, coverage geo and filler are removed. Such a term is
        an out-of-area search even when the map returns a business inside the radius ('marriage counseling cumming ga').
        Not out-only (the name rules decide instead):
          - words left over = a possible business/building name ('lakeside estates moncton');
          - the engine already matched a listed competitor (G3-COMP: 'elmwood dental');
          - the returned business carries every word of the term ('atlanta couple therapy' -> Atlanta Couple Therapy);
          - the place word is a local street in the returned address/name ('weldon dentist' -> ... Weldon Street)."""
        if gate == 'G3-COMP':
            return False
        st = lambda w: w[:-1] if len(w) > 3 and w.endswith('s') else w
        place = set(norm(outa).split())
        geo = set(self.geo_ok)
        vocab = {st(v) for v in self.vocab}
        words = [w for w in self.toks(t) if w not in FILLER and len(w) > 2]
        if any(w not in place and w not in geo and w not in OUT_FILLER and st(w) not in vocab
               and not re.fullmatch(r'\$?\d+\w{0,4}', w) and not self.fuzzy(w) for w in words):
            return False
        n = norm(name or '')
        if n:
            nm = {st(w) for w in self.toks(n)}
            core = {st(w) for w in words if w not in geo and w not in OUT_FILLER and w not in OUT_TYPE}
            if core and core <= nm:
                return False
            if re.search(r'\b' + re.escape(norm(outa)) + r'\s+(?:street|st|road|rd|drive|dr|avenue|ave|blvd|boulevard|lane|ln|way|court|ct|crescent|rue|chemin|promenade)\b', n):
                return False
        return True

    def resolved_ok(self, name, types=None):
        if types and set(types) & set(self.lists['res_bad_types']):
            return False
        return not has(norm(name), self.lists['res_bad'])

    @staticmethod
    def is_address(name):
        n = norm(name)
        return bool(re.match(r'^\d+ ', n)) or bool(re.search(r'\b(rue|st|street|crescent|drive|dr|road|rd|avenue|ave|blvd|boulevard|court|ct|lane|ln|way|terrace|place)$', n))

    # ── the decision ─────────────────────────────────────────────────────────
    def decide(self, term, rec, types=None):
        raw = (term or '').lower(); t = norm(term); L = self.lists
        name, dist, within = parse_location(rec.get('location'))
        if within is None and rec.get('gate') == 'G3-COMP':
            try:
                cd = float(rec.get('distance')) if rec.get('distance') not in ('', None) else None
            except ValueError:
                cd = None
            if cd is None:
                cd = self.comp_dist.get(norm(rec.get('qualifier') or ''))
            if cd is not None and self.radius:
                dist, within, name = cd, cd <= self.radius, name or rec.get('qualifier')
        ina = bool(has(t, self.nearme)) or any(norm(mm.group(0)) not in self.own_prov for mm in list(self.in_rx.finditer(raw)) + list(self.in_rx.finditer(t)))
        outa = None
        m = self.out_rx.search(raw) or self.out_rx.search(t)
        if m:
            outa = m.group(0)
        if not outa:
            outa = has(t, self.gaz_pats)
        generic = self.is_generic(t)
        tt = set(t.split()); sq = t.replace(' ', '')
        own = next((k for k, s in self.kw_sets if s <= tt or (len(s) == 1 and next(iter(s)) in sq)), None)
        tour = has(t, L['tourism']) or (name and not generic and has(norm(name), [r'hotel', r'motel', r'cottages?', r'chalets?', r'lodge', r'camping', r'resorts?', r'inn', r'vacation', r'retreat', r'beach', r'rooms', r'guest', r'airbnb']))
        purch = has(t, L['purchase']); portal = has(t, L['portal']); url = has(t, L['url_tokens'])
        caren = has(t, L['care_named']); care = has(t, L['care']); stud = has(t, L['student']); rooms = has(t, L['rooms'])
        dog = has(t, L['dog']); furn = has(t, L['furnished']); offv = has(t, L['offvert']); other = has(t, L['other_product']); admin = has(t, L['admin'])
        R = lambda v, r, e: (v, r, e)
        # R0 — the client's own targeted keyword outranks geo/purchase rules (owner 2026-09-28). Tourism/short-stay
        # still holds: a 'for rent shediac' keyword must not make 'cottages for rent shediac' a lead.
        if own and not tour:
            note = f" — NOTE names out-of-area '{outa}': targeting conflict, add the place to the campaign's locations or pause the keyword" if outa and not ina else ""
            return R('RELEVANT', 'R0-OWN-KEYWORD', f"contains every token of the client's own targeted keyword '{own}'{note}")
        # R1 — geo leak (owner rule B1). Blocked by a local place in the term or a Places hit inside targeting.
        # Owner 2026-12-04 (uniform): a place outside the radius is OUT, even by a small margin, and even when the map
        # lookup returns a business inside the radius — but only when the term is nothing more than service + outside
        # place (out_only). A term with name words left over keeps going to the name rules below.
        if outa and not ina and (not (within is True) or self.out_only(t, outa, name, rec.get('gate'))):
            return R(self.out_verdict, 'R1-GEO-LEAK', f"out-of-area '{outa}' in term, no local place — B1 geo leak (add as campaign negative location)")
        if tour:
            a = self._list_action('tourism')
            if a in ('irrelevant', 'flag'):
                return R('IRRELEVANT', 'R2-TOURISM', f"tourism/short-stay intent ('{tour}') — services JSON short_term/vacation_rental=false" + self._conf('short_term'))
            return R('NEEDS REVIEW', 'R2-TOURISM', f"tourism/short-stay intent ('{tour}') — client leases long-term only; kept in review (owner rule)")
        if purch:
            return R('NEEDS REVIEW', 'R3-PURCHASE', f"purchase/ownership intent ('{purch}') — leasing-only business; kept in review (owner rule)")
        if url and not portal and not admin and not self.is_generic(re.sub(r'\b(?:' + '|'.join(L['url_tokens']) + r')\b', ' ', t)):
            return R('NEEDS REVIEW', 'R7-LANDLORD-URL', f"web-address search ('{url}') for another business's site — navigational, zero conversion chance; kept in review because it is a business name (owner rule). Suggest negative.")
        if (portal or (url and not admin)) and not ina:
            return R('IRRELEVANT', 'R4-PORTAL', f"navigational search for a listings platform ('{portal}') with no local place — not a leasing lead")
        if caren and not generic:
            return R('NEEDS REVIEW', 'R7-CARE-NAMED', f"named seniors'/care residence ('{caren}') — not a rental competitor; kept in review because it is a business name (owner rule)")
        if admin and not any(cn in t for cn in self.comp_dist):
            return R('IRRELEVANT', 'R4-ADMIN-RESEARCH', f"government/subsidised-housing/admin or research query ('{admin}') — no private-leasing intent")
        for lname, hit in (('care', care), ('student', stud), ('offvert', offv)):
            if not hit or (lname != 'offvert' and (rooms if lname == 'care' else ina)):
                continue
            a = 'irrelevant' if lname == 'offvert' else self._list_action(lname)
            if a is None:
                continue
            if a in ('irrelevant', 'flag'):
                return R('IRRELEVANT', f'R4-{lname.upper()}', f"'{hit}' — {'off-vertical rental/product' if lname == 'offvert' else 'not offered (services JSON)'}; not a lead for this business" + self._conf(self.niche_lists.get(lname)))
            return R('NEEDS REVIEW', f'R4-{lname.upper()}', f"'{hit}' — not offered per services JSON; kept in review")
        if other and self.is_generic(re.sub('|'.join(L['other_product']), '', t)):
            return R('IRRELEVANT', 'R4-OTHER-PRODUCT', f"'{other}' — a different housing product; the client offers apartments only")
        if furn and not rooms and self.is_generic(re.sub('|'.join(L['furnished']), '', t)):
            a = self._list_action('furnished')
            if a in ('irrelevant', 'flag'):
                return R('IRRELEVANT', 'R4-FURNISHED', f"furnished-only intent ('{furn}') — every suite is unfurnished (services JSON furnished=false)" + self._conf('furnished'))
        if rooms:
            a = self._list_action('rooms')
            if a in ('irrelevant', 'flag'):
                return R('IRRELEVANT', 'R4-ROOMS', f"room/shared rental ('{rooms}') — whole suites only (services JSON rooms_for_rent=false)" + self._conf('rooms_for_rent'))
            if a is not None:
                return R('NEEDS REVIEW', 'R7-ROOMS', f"room/shared rental ('{rooms}') — not offered per services JSON; kept in review (not_offered_action=review)")
        if dog:
            a = self._list_action('dog')
            if a in ('irrelevant', 'flag'):
                return R('IRRELEVANT', 'R4-DOG', "dog-friendly intent — not offered (services JSON dog_friendly=false)" + self._conf('dog_friendly'))
            if a is not None:
                return R('NEEDS REVIEW', 'R7-DOG', "dog-friendly intent — not offered per services JSON; kept in review (not_offered_action=review)")
        # services-JSON keys that are FALSE (chiropractor, osteopathy, pelvic_floor, low_income, ...) — owner 2026-09-28: IRRELEVANT,
        # unless the term ALSO names an offered service (mixed -> review) or the vertical config says not_offered_action=review
        for k, rx, a in self.niches:
            if rx.search(t) and k not in self.niche_lists.values():
                if a in REVIEW_KINDS:   # title / feature / brand / undecided conflict -> review, never a kill (2026-10-01)
                    return R('NEEDS REVIEW', f'R4-{a.upper()}-{k.upper()}', self.kind_reason(k, a))
                if self.has_offered(t, k) and not (k in self.unlisted and self.unlisted_mixed_irrelevant):
                    return R('NEEDS REVIEW', f'R4-NICHE-{k.upper()}-MIXED', f"'{k}' is false in the services JSON BUT the term also names a service the client performs — never irrelevant (owner rule); client decision" + self._conf(k))
                if a == 'review':
                    return R('NEEDS REVIEW', f'R4-NICHE-{k.upper()}', f"'{k}' is false in the services JSON; kept in review (not_offered_action=review)")
                gd = self.guarded(t, rec)
                if gd == 'emergency':
                    return R('RELEVANT', f'R4-NICHE-{k.upper()}-EMERGENCY', f"'{k}' is false in the services JSON BUT the term is an emergency search — emergency always relevant (owner rule)" + self._conf(k))
                if gd == 'name':
                    return R('NEEDS REVIEW', f'R4-NICHE-{k.upper()}-NAMED', f"'{k}' is false in the services JSON BUT the term names a business/person — never irrelevant (owner rule)")
                if k in self.unlisted:
                    return R('IRRELEVANT', f'R4-NOT-IN-JSON-{k.upper()}', f"'{k}' is not mentioned in the services JSON — not offered (owner rule 2026-12-04)" + self._conf(k))
                return R('IRRELEVANT', f'R4-NICHE-{k.upper()}', f"'{k}' is false in the services JSON — not offered" + self._conf(k))
        if generic:   # 2026-09-28 (owner): offered service / generic phrase beats a spurious Places hit — no name in the term means no business was searched
            return R('RELEVANT', 'R6-GENERIC', "generic rental phrase / offered service, no business or out-of-area signal" + (f" (Places hit {name} at {dist:.0f} km discarded as spurious)" if dist else ""))
        if within is True and name and self.resolved_ok(name, types) and not self.is_address(name):
            return R(self.in_radius_verdict, 'R5-LOCAL-ENTITY', f"resolves to {name} {dist:.1f} km inside targeting — a local building/landlord searched by a local renter (conquest)")
        if within is True and name and self.is_address(name):
            if any(w in self.vocab for w in self.toks(t)):
                return R(self.in_radius_verdict, 'R5-LOCAL-ADDRESS', f"local street/address ({name}, {dist:.1f} km) with a rental word — local listing search")
            return R('NEEDS REVIEW', 'R7-LOCAL-ADDRESS', f"bare local street/address ({name}, {dist:.1f} km), no rental word — intent unclear")
        if name and dist is not None and not within:
            return R('NEEDS REVIEW', 'R7-NAMED-OUTSIDE', f"named entity {name} resolved {dist:.1f} km beyond targeting, no out-of-area town typed — never killed on a name (owner rule)")
        return R('NEEDS REVIEW', 'R7-UNRESOLVED', "unrecognised name/phrase with no confident business match — needs client input")


def run_review_pass(records, terms, costs, mf, services=None, types_lookup=None, cfg=None):
    """Apply the pass to every NEEDS REVIEW record in place. Returns {rule -> [count, cost]}."""
    rp = ReviewPass(mf, services, cfg)
    stats, flips = {}, 0
    for rec, term, cost in zip(records, terms, costs):
        if not rec:
            continue
        if rec.get('verdict') != 'NEEDS REVIEW':
            # PASS 0 (owner 2026-09-28: "bot should filter json false"): a not-offered service is IRRELEVANT whatever the engine said
            # (G0-NEARME, G4-IN, own keyword) — unless the manifest keeps the near-me master rule (review_pass.nearme_beats_not_offered).
            hit = rp.not_offered(norm(term)) if rec.get('verdict') != 'IRRELEVANT' else None
            if not hit and rec.get('verdict') == 'RELEVANT':
                lh = rp.relevant_list_hit(norm(term), rec)   # opt-in per vertical: relevant_row_lists
                if lh:
                    new, rule, ev = lh
                    rec['audit'] = {'result': f"{rule} -> {new}", 'from': rec['verdict'], 'to': new, 'reason': ev}
                    rec['verdict'] = new; flips += 1
                    s = stats.setdefault(f"{rule} → {new}", [0, 0.0]); s[0] += 1; s[1] += cost
                continue
            if not hit or (rec.get('gate') == 'G0-NEARME' and rp.nearme_beats):
                continue
            k, mixed = hit
            gd = rp.guarded(norm(term), rec)
            if gd == 'emergency':
                continue   # owner HARD: emergency beats every kill except 24/7 / question (engine already applied those)
            act = rp.niche_act(k)
            if act in REVIEW_KINDS:   # 2026-10-01: title / feature / brand / undecided keyword conflict -> review, never a kill
                new, rule = 'NEEDS REVIEW', f'R4-{act.upper()}-{k.upper()}'
                rec['audit'] = {'result': f"{rule} -> {new}", 'from': rec['verdict'], 'to': new, 'reason': rp.kind_reason(k, act)}
                rec['verdict'] = new; flips += 1
                s = stats.setdefault(f"{rule} → {new}", [0, 0.0]); s[0] += 1; s[1] += cost
                continue
            if gd == 'name' and not mixed:
                new, rule = 'NEEDS REVIEW', f'R4-NICHE-{k.upper()}-NAMED'
                ev = f"'{k}' is false in the services JSON BUT the term names a business/person — never irrelevant (owner rule)"
                rec['audit'] = {'result': f"{rule} -> {new}", 'from': rec['verdict'], 'to': new, 'reason': ev}
                rec['verdict'] = new; flips += 1
                s = stats.setdefault(f"{rule} → {new}", [0, 0.0]); s[0] += 1; s[1] += cost
                continue
            if mixed:   # names an offered service too -> never IRRELEVANT (owner rule); the human decides
                new, rule = 'NEEDS REVIEW', f'R4-NICHE-{k.upper()}-MIXED'
                ev = f"'{k}' is false in the services JSON BUT the term also names a service the client performs — never irrelevant (owner rule); client decision" + rp._conf(k)
            elif k in rp.unlisted:
                new, rule = 'IRRELEVANT', f'R4-NOT-IN-JSON-{k.upper()}'
                ev = f"'{k}' is not mentioned in the services JSON — not offered (owner rule 2026-12-04)" + rp._conf(k) + (" (beats the near-me rule)" if rec.get('gate') == 'G0-NEARME' else "")
            else:
                new, rule = 'IRRELEVANT', f'R4-NICHE-{k.upper()}'
                ev = f"'{k}' is false in the services JSON — not offered" + rp._conf(k) + (" (beats the near-me rule)" if rec.get('gate') == 'G0-NEARME' else "")
            rec['audit'] = {'result': f"{rule} -> {new}", 'from': rec['verdict'], 'to': new, 'reason': ev}
            rec['verdict'] = new; flips += 1
            s = stats.setdefault(f"{rule} → {new}", [0, 0.0]); s[0] += 1; s[1] += cost
            continue
        types = types_lookup(term) if types_lookup else None
        new, rule, ev = rp.decide(term, rec, types)
        changed = new != rec['verdict']
        rec['audit'] = {'result': f"{rule} -> {new}" if changed else f"{rule} keep", 'from': rec['verdict'], 'to': new, 'reason': ev}
        rec['verdict'] = new
        flips += changed
        s = stats.setdefault(f"{rule} → {new}", [0, 0.0]); s[0] += 1; s[1] += cost
    print(f"Review pass: {flips} flips across {sum(n for n, _ in stats.values())} reviewed rows "
          f"(out_of_area_verdict={rp.out_verdict}, in_radius_competitor={rp.in_radius_verdict})")
    for k, (n, c) in sorted(stats.items(), key=lambda x: -x[1][1])[:14]:
        print(f"    {k}: {n} rows ${c:.2f}")
    if rp.kw_conflicts:
        print("  KEYWORD CONFLICTS — the account bids on services the site does not offer (services JSON = false); pause or confirm with the client:")
        for k, kws in rp.kw_conflicts.items():
            print(f"    {k}: {', '.join(kws)}")
    for w in rp.warnings:
        print(f"  WARNING (services JSON): {w}")
    if rp.auto_kept:
        print("  BID ON BUT NOT HELD (title/feature/brand) — kept as the client's deliberate targeting, verdict left to the keyword/engine:")
        for k, kws in rp.auto_kept.items():
            print(f"    {k}: {', '.join(kws[:6])}")
    if rp.undecided:
        print("  UNDECIDED KEYWORD CONFLICTS — kept in NEEDS REVIEW (never irrelevant) until the manifest records conflict_decisions.<key> = keep | not_offered:")
        for k, kws in rp.undecided.items():
            print(f"    {k}: {', '.join(kws)}")
    stats['__conflicts__'] = rp.kw_conflicts
    stats['__undecided__'] = dict(rp.undecided)
    return stats


# The guard protects JUDGEMENT kills only (not-offered, off-vertical vocab gaps, portals/admin lists).
# OWNER HARD RULES still kill a converting term (owner 2026-10-02: "kill them"): 24/7, non-Latin script, every
# universal G2 kill (question, reviews, insurance, free, jobs, media, DIY, info, public, B2B, CDCP admin) and geo leaks.
GUARD_EXEMPT_GATES = ('G4-OUT', 'G4-COMP-LEAK', 'G0-LANG', 'G0-247')

def apply_pack_blocks(records, terms, mf=None):
    """2026-12-07 owner rule (therapy): a vertical pack's `blocked_topics` ({key: [regex]}) are ALWAYS irrelevant for every
    client of that vertical — over the services JSON, near-me, names and the in-area city ('psychiatrist' / 'psychiatry').
    Runs after the review pass and before the conversion guard. Returns {key -> [n, 0]}."""
    from .engine import load_vertical_config
    vc = load_vertical_config((mf or {}).get('vertical')) or {}
    blocks = [(k, re.compile(r"\b(?:" + "|".join(v) + r")", re.I)) for k, v in (vc.get('blocked_topics') or {}).items() if v]
    stats = {}
    if not blocks:
        return stats
    for rec, term in zip(records, terms):
        if not rec:
            continue
        for k, rx in blocks:
            if rx.search(str(term or '')):
                if rec.get('verdict') != 'IRRELEVANT':
                    rule = f'PACK-BLOCK-{k.upper()}'
                    rec['audit'] = {'result': f"{rule} -> IRRELEVANT", 'from': rec.get('verdict'), 'to': 'IRRELEVANT',
                                    'reason': f"'{k}' is blocked for every client of this vertical (owner rule 2026-12-07)"}
                    rec['verdict'] = 'IRRELEVANT'
                    s = stats.setdefault(k, [0, 0]); s[0] += 1
                break
    if stats:
        print("Pack blocks: " + ", ".join(f"{k} {n} rows" for k, (n, _) in stats.items()))
    return stats


def _hard_kill(gate):
    return gate in GUARD_EXEMPT_GATES or str(gate or '').startswith('G2-')

def apply_conversion_guard(records, terms, convs, mf=None):
    """2026-10-01 CONVERSION GUARD (owner-approved fundamental): no rule may leave a term that CONVERTED as IRRELEVANT —
    it becomes NEEDS REVIEW with the killing rule named, so negatives are never built from converting terms by default.
    Exempt: owner hard-rule kills (24/7, non-Latin, all G2 kill words incl. questions) and geo kills (out-of-area
    gates, R1-GEO-LEAK). Manifest `conversion_guard: false` switches it off. Returns {rule -> [n, conv]}."""
    if (mf or {}).get('conversion_guard') is False:
        return {}
    stats = {}
    for rec, term, cv in zip(records, terms, convs):
        if not rec or rec.get('verdict') != 'IRRELEVANT' or not cv or cv <= 0:
            continue
        au = rec.get('audit') or {}
        res = str(au.get('result') or '')
        if _hard_kill(rec.get('gate')) or res.startswith('R1-GEO-LEAK'):
            continue
        killer = res.split(' ->')[0] if res else rec.get('gate')
        why = f"{killer} would mark it IRRELEVANT, but the term CONVERTED {cv:g}x — client check before negating (conversion guard)"
        rec['audit'] = {'result': 'CONVERSION-GUARD -> NEEDS REVIEW', 'from': 'IRRELEVANT', 'to': 'NEEDS REVIEW',
                        'reason': why + (f" | {au['reason']}" if au.get('reason') else f" | {rec.get('reasoning', '')}")}
        rec['verdict'] = 'NEEDS REVIEW'
        s = stats.setdefault(killer, [0, 0.0]); s[0] += 1; s[1] += cv
    if stats:
        print(f"Conversion guard: {sum(n for n, _ in stats.values())} converting rows kept out of IRRELEVANT")
        for k, (n, c) in sorted(stats.items(), key=lambda x: -x[1][1])[:10]:
            print(f"    {k}: {n} rows, {c:g} conv")
    return stats


# ── self-tests ────────────────────────────────────────────────────────────────
def _fixture(**over):
    mf = {'client': 'Harbourview Estate', 'vertical': 'apartment_rental', 'city': 'shediac', 'province': 'new brunswick',
          'clinic_lat': 46.2108965, 'clinic_lng': -64.5426594, 'radius_km': 16.09,
          'brand_regex': r'\bharbourview\b', 'roster_regex': r'\b__bb_no_staff__\b',
          'in_area_regex': r'\b(shediac|bouctouche|cocagne|kent\s+county|new\s+brunswick|near\s+me|nearby)\b',
          'out_area_regex': r'\b(moncton|dieppe|riverview|mapleton)\b',
          'geo_targeting': {'circles': [{'label': 'Shediac', 'lat': 46.2108965, 'lng': -64.5426594, 'radius_km': 16.09}], 'confirmed': True},
          'competitors': [{'name': 'Place Riverside', 'distance_km': 0.93}, {'name': 'Taylor Court', 'distance_km': 2.2}, {'name': 'Elmwood Apartments', 'distance_km': 20.53}],
          'vertical_terms': ['apartment', 'apartments', 'appartement', 'appartements', 'apt', 'apts', 'bachelor', 'bedroom', 'bedrooms', 'chambre', 'chambres', 'condo', 'condos', 'duplex', 'flat', 'home', 'homes', 'house', 'houses', 'housing', 'landlord', 'lease', 'leasing', 'logement', 'logements', 'louer', 'loyer', 'maison', 'maisons', 'properties', 'property', 'rent', 'rental', 'rentals', 'renting', 'residence', 'room', 'rooms', 'studio', 'suite', 'suites', 'tenant', 'townhouse', 'unit', 'units'],
          'targeted_keywords': ['mapleton apartments', 'rooms for rent shediac', 'dog friendly apartments', 'kijiji shediac', 'apartment for rent in shediac', 'apartments near me', 'rentals near me', 'nuvohill', 'le bercail dieppe', 'for rent in dieppe', 'gauvin road dieppe apartments'],
          'services': {'vertical': 'apartment_rental', 'services_offered': ['1 bedroom apartment rentals'], 'specialties_offered': {},
                       'niches_offered': {'cat_friendly': True, 'pet_friendly': True, 'direct_billing': None, 'dog_friendly': False, 'furnished': False, 'short_term': False, 'vacation_rental': False, 'for_sale': False, 'rooms_for_rent': False, 'low_income': False, 'subsidized': False, 'senior_housing': False, 'student_housing': False},
                       'team': []},
          'conflict_decisions': {'rooms_for_rent': 'not_offered', 'dog_friendly': 'not_offered'},   # owner Sep 28 rulings (JSON false wins over the bid keyword)
          'review_pass': {'enabled': True, 'out_of_area_verdict': 'IRRELEVANT', 'in_radius_competitor': 'RELEVANT'}}
    mf.update(over)
    return mf

def _fixture_physio():
    return {'client': 'Tidewater Physiotherapy', 'vertical': 'physiotherapy', 'city': 'moncton', 'province': 'new brunswick',
            'clinic_lat': 46.1186065, 'clinic_lng': -64.7200698, 'radius_km': 45,
            'brand_regex': r'\btidewater\b', 'roster_regex': r'\b__no_staff__\b',
            'in_area_regex': r'\b(moncton|dieppe|shediac|bouctouche|near\s+me)\b', 'out_area_regex': r'\b(halifax|fredericton)\b',
            'geo_targeting': {'circles': [{'label': 'Moncton', 'lat': 46.0985679, 'lng': -64.8004265, 'radius_km': 45}], 'confirmed': True},
            'competitors': [], 'targeted_keywords': ['chiro clinic moncton', 'pelvic floor physiotherapy', 'physio near me', 'physiotherapy moncton'],
            'vertical_terms': ['physio', 'physiotherapy', 'physiotherapist', 'physiotherapists', 'massage', 'therapy', 'clinic', 'treatment', 'chiro', 'chiropractor', 'osteopath', 'pelvic', 'floor'],
            'services': {'vertical': 'physiotherapy', 'services_offered': ['physiotherapy', 'massage therapy', 'vestibular rehabilitation (vertigo)'],
                         'specialties_offered': {'acupuncture': True, 'vestibular': True, 'massage_therapy': True, 'tmj': True,
                                                 'chiropractic': False, 'chiropractor': False, 'osteopathy': False, 'pelvic_floor': False, 'pelvic_health': False, 'podiatry': False},
                         'niches_offered': {'direct_billing': True, 'home_visits': None}, 'team': []},
            'conflict_decisions': {'chiropractor': 'not_offered', 'pelvic_floor': 'not_offered'},   # owner Sep 28 rulings
            'review_pass': {'enabled': True, 'out_of_area_verdict': 'IRRELEVANT', 'in_radius_competitor': 'NEEDS REVIEW'}}

def _fixture_dental():
    return {'client': 'Maplecrest Dental', 'vertical': 'dental', 'city': 'moncton', 'province': 'new brunswick',
            'clinic_lat': 46.1186065, 'clinic_lng': -64.7200698, 'radius_km': 15,
            'brand_regex': r'\bmaplecrest\b', 'roster_regex': r'\b__no_staff__\b',
            'in_area_regex': r'\b(moncton|dieppe|riverview|near\s+me)\b', 'out_area_regex': r'\b(halifax|shediac)\b',
            'geo_targeting': {'circles': [{'label': 'Moncton', 'lat': 46.0985679, 'lng': -64.8004265, 'radius_km': 10}], 'confirmed': True},
            'competitors': [], 'targeted_keywords': ['direct billing dentist', 'kids dentist', 'emergency dentist moncton'],
            'vertical_terms': ['dentist', 'dental', 'dentistry', 'clinic'],
            'services': {'vertical': 'dental', 'services_offered': ['general dentistry', 'dental extractions', 'dental implants'],
                         'specialties_offered': {'orthodontics': False, 'periodontics': False, 'endodontics': False, 'oral_surgery': False, 'pediatric': False, 'prosthodontics': False},
                         'niches_offered': {'direct_billing': False, 'after_hours': False, 'weekend': False, 'walk_in': None}, 'team': []},
            'conflict_decisions': {'direct_billing': 'not_offered'},
            'review_pass': {'enabled': True, 'out_of_area_verdict': 'IRRELEVANT', 'in_radius_competitor': 'NEEDS REVIEW'}}

def _rec(gate='G3-NAME', qualifier='', distance='', location='no confident business match'):
    return {'verdict': 'NEEDS REVIEW', 'gate': gate, 'qualifier': qualifier, 'distance': distance, 'confidence': 80, 'reasoning': '', 'location': location}

def run_review_selftests():
    """Locks the 2026-09-28 lessons. Raises SystemExit on failure (classify.py refuses to run)."""
    rp = ReviewPass(_fixture())
    B = 'beyond targeting (nearest: Shediac)'; W = 'within targeting (Shediac)'
    cases = [  # (term, record, expected verdict, expected rule prefix)
        ('apartments for rent moncton', _rec('G4-OUT'), 'IRRELEVANT', 'R1'),
        ('appartement à louer moncton 2 chambres', _rec('G4-OUT'), 'IRRELEVANT', 'R1'),
        ('condos for sale in moncton', _rec('G4-OUT'), 'IRRELEVANT', 'R1'),                       # R1 before R3
        ('apartments for rent in halifax', _rec('G4-OUT'), 'IRRELEVANT', 'R1'),                   # gazetteer backstop
        ('logement à louer québec 4 1 2', _rec('G4-OUT'), 'IRRELEVANT', 'R1'),                    # Quebec size notation
        ('apartments shediac moncton', _rec(), 'NEEDS REVIEW', 'R7'),                             # local place blocks R1
        ('house for rent in moncton new brunswick', _rec('G4-OUT'), 'IRRELEVANT', 'R1'),           # province token is coverage, not a local place
        ('seville apartments', _rec('G3-NAME', location=f'Seville Property Group — 21.38km from target ({B})'), 'NEEDS REVIEW', 'R7-NAMED'),   # generic keyword 'apartments near me' must not promote a name
        ('apartments for rent moncton nb', _rec('G4-OUT'), 'IRRELEVANT', 'R1'),                    # generic keyword 'apartment rental' must not shield Moncton
        ('apartments on ryan road', _rec(), 'NEEDS REVIEW', 'R7'),                                 # 'on' is not Ontario
        ('haven stream residence moncton', _rec('G3-NAME', location=f'Haven Stream Residence — 13.61km from target ({W})'), 'NEEDS REVIEW', 'R7-CARE'),
        ('cottages for rent shediac', _rec(), 'NEEDS REVIEW', 'R2'),
        ('short term rentals shediac', _rec('G1-SPECIALTY'), 'NEEDS REVIEW', 'R2'),
        ('homes for sale shediac', _rec(), 'NEEDS REVIEW', 'R3'),
        ('rent to own', _rec(), 'NEEDS REVIEW', 'R3'),
        ('mapleton apartments for rent', _rec('G3-NAME', location=f'Mapleton Apartments — 24.74km from target ({B})'), 'RELEVANT', 'R0'),   # the client bids on it -> relevant, conflict noted
        ('le bercail dieppe', _rec(), 'RELEVANT', 'R0'),                                           # keyword names a BUILDING in Dieppe -> client's conquest choice
        ('rent to own homes dieppe', _rec('G4-OUT'), 'RELEVANT', 'R0'),                             # 'for rent in dieppe' is a targeted keyword -> keyword list wins
        ('apartments for rent dieppe', _rec('G4-OUT'), 'RELEVANT', 'R0'),
        ('apartments for rent moncton', _rec('G4-OUT'), 'IRRELEVANT', 'R1'),                       # no Moncton keyword -> geo rule
        ('cottages for rent shediac', _rec(), 'NEEDS REVIEW', 'R2'),                               # tourism still holds (no keyword)
        ('short term rentals moncton', _rec('G1-SPECIALTY'), 'IRRELEVANT', 'R1'),                  # geo rule before tourism
        ('www apartment for rent', _rec(), 'IRRELEVANT', 'R4-PORTAL'),
        ('25dominion com', _rec(), 'NEEDS REVIEW', 'R7-LANDLORD-URL'),                          # number-prefixed building name, not a number
        ('jane doe realtor moncton', _rec('G4-OUT'), 'IRRELEVANT', 'R1'),
        ('gnb ca renting', _rec(), 'IRRELEVANT', 'R4-ADMIN'),
        ('kijiji shediac apartments', _rec(), 'RELEVANT', 'R0'),                                   # own keyword beats portal kill
        ('kijiji appartement nouveau brunswick', _rec(), 'IRRELEVANT', 'R4-PORTAL'),
        ('zillow apartments', _rec(), 'IRRELEVANT', 'R4-PORTAL'),
        ('www groundfloorpm com', _rec(), 'NEEDS REVIEW', 'R7-LANDLORD-URL'),
        ('nb housing application online', _rec('G3-NAME', location=f'New Brunswick Housing — 22.67km from target ({B})'), 'IRRELEVANT', 'R4-ADMIN'),
        ('student housing', _rec('G1-SPECIALTY'), 'IRRELEVANT', 'R4-STUDENT'),
        ('senior housing apartments for rent', _rec(), 'IRRELEVANT', 'R4-CARE'),
        ('o bon soins shediac', _rec('G3-NAME', location=f'Residence O Bon Soins — 1.43km from target ({W})'), 'NEEDS REVIEW', 'R7-CARE'),
        ('fully furnished apartment for rent', _rec('G1-SPECIALTY'), 'IRRELEVANT', 'R4-FURNISHED'),
        ('rooms for rent', _rec('G1-SPECIALTY'), 'IRRELEVANT', 'R4-ROOMS'),                        # JSON false wins even though the client bids 'rooms for rent shediac' (conflict reported)
        ('chambre à louer nouveau brunswick', _rec(), 'IRRELEVANT', 'R4-ROOMS'),
        ('appartement une chambre', _rec(), 'RELEVANT', 'R6'),                                     # bedroom count, not a room rental
        ('apartments that allow dogs', _rec('G4-COMP-LEAK', location=f'Kendra Street Apartments — 23.24km from target ({B})'), 'IRRELEVANT', 'R4-DOG'),
        ('mini homes for rent', _rec(), 'IRRELEVANT', 'R4-OTHER'),
        ('apartments with pools', _rec(), 'IRRELEVANT', 'R4-OFFVERT'),
        ('apartments for rent all utilities included', _rec('G4-COMP-LEAK', location=f'Mapleton Apartments — 24.74km from target ({B})'), 'RELEVANT', 'R6'),   # generic + spurious Places hit -> relevant
        ('cat friendly apartments', _rec('G4-COMP-LEAK', location=f'Kendra Street Apartments — 23.24km from target ({B})'), 'RELEVANT', 'R6'),   # JSON: cat_friendly true
        ('gauvin road apartments', _rec('G3-NAME', location=f'Gauvin Estates — 18.43km from target ({B})'), 'RELEVANT', 'R0'),   # keyword 'gauvin road dieppe apartments', place word optional
        ('place riverside shediac', _rec('G3-COMP', 'Place Riverside', '0.93', f'Place Riverside — 0.93km from target ({W})'), 'RELEVANT', 'R5'),
        ('taylor court apartments', _rec('G3-COMP', 'Taylor Court', '', 'not looked up (cache-only run)'), 'RELEVANT', 'R5'),   # manifest distance
        ('elmwood apartments for rent', _rec('G3-COMP', 'Elmwood Apartments', '', 'not looked up (cache-only run)'), 'NEEDS REVIEW', 'R7-NAMED'),
        ('apartmentd for rent', _rec(), 'RELEVANT', 'R6'),                                         # misspelling-tolerant generic
        ('aprtaments for rent', _rec(), 'RELEVANT', 'R6'),
        ('nuvo hill apartment', _rec(), 'RELEVANT', 'R0'),                                         # squashed single-token keyword
        ('ksquared rentals', _rec(), 'NEEDS REVIEW', 'R7-UNRESOLVED'),                             # fuzzy must NOT eat names
        ('harlow properties', _rec('G3-NAME', location=f'Harlow Properties — 21.07km from target ({B})'), 'NEEDS REVIEW', 'R7-NAMED'),
        ('quinn court apartments', _rec('G3-NAME', location=f'Quinn Court Apartments — 26.54km from target ({B})'), 'NEEDS REVIEW', 'R7-NAMED'),  # 'inn' boundary
        ('maison a louer shediac nouveau brunswick', _rec('G3-NAME', location=f'Chalets Shediac — 2.51km from target ({W})'), 'RELEVANT', 'R6'),   # spurious tourism hit on a generic phrase
        ('cheap apartments in new brunswick', _rec('G4-COMP-LEAK', location=f'New Brunswick Apartments — 1020.92km from target ({B})'), 'RELEVANT', 'R6'),
        ('lakeside estates moncton', _rec('G4-OUT', location=f'Lakeside Estates — 12.02km from target ({W})'), 'NEEDS REVIEW', 'R7'),
        ('apartment for rent in kent county nb', _rec(), 'RELEVANT', 'R6'),
        ('direct billing apartments', _rec(), 'NEEDS REVIEW', 'R7'),                                # niche = None (not stated) must not kill
    ]
    fails = []
    for term, rec, exp_v, exp_r in cases:
        types = ['lodging', 'rv_park'] if 'lakeside' in term else None
        v, r, ev = rp.decide(term, rec, types)
        if v != exp_v or not r.startswith(exp_r):
            fails.append((term, f'{v}/{r}', f'expected {exp_v}/{exp_r}*'))
    # defaults: with no review_pass block the geo leak stays NEEDS REVIEW and a local entity stays NEEDS REVIEW
    mf2 = _fixture(); del mf2['review_pass']; rp2 = ReviewPass(mf2)
    for term, rec, exp in [('apartments for rent moncton', _rec('G4-OUT'), 'NEEDS REVIEW'), ('place riverside shediac', _rec('G3-COMP', 'Place Riverside', '0.93'), 'NEEDS REVIEW')]:
        v, r, _ = rp2.decide(term, rec)
        if v != exp:
            fails.append((term + ' [defaults]', f'{v}/{r}', f'expected {exp}'))
    # run_review_pass mutates in place + tags the audit fields
    recs = [_rec('G4-OUT'), _rec()]; run_review_pass(recs, ['apartments for rent moncton', 'ksquared rentals'], [1.0, 2.0], _fixture())
    if recs[0]['verdict'] != 'IRRELEVANT' or not recs[0]['audit']['result'].startswith('R1-GEO-LEAK -> IRRELEVANT') or recs[1]['audit']['result'] != 'R7-UNRESOLVED keep':
        fails.append(('run_review_pass', f"{recs[0]['verdict']}/{recs[0]['audit']['result']} | {recs[1]['audit']['result']}", 'expected IRRELEVANT/R1-GEO-LEAK -> IRRELEVANT | R7-UNRESOLVED keep'))
    # the conflict text names the client's keyword on a JSON-false kill
    v, r, ev = rp.decide('rooms for rent', _rec('G1-SPECIALTY'))
    if 'CONFLICT' not in ev or 'rooms for rent shediac' not in ev:
        fails.append(('rooms for rent [conflict text]', ev[:80], "expected CONFLICT naming 'rooms for rent shediac'"))
    # physiotherapy vertical (tidewaterphysio 2026-09-28): services-JSON false = IRRELEVANT over near-me / in-area / own keyword; mixed stays
    rpp = ReviewPass(_fixture_physio())
    for term, rec, exp_v, exp_r in [
        ('chiropractor bouctouche', _rec('G3-COMP', location='Centre Chiropratique Bouctouche — 42.94km from target (within targeting (Moncton))'), 'IRRELEVANT', 'R4-NICHE-CHIROPRACTOR'),
        ('osteopath moncton', _rec('G1-SPECIALTY'), 'IRRELEVANT', 'R4-NICHE-OSTEOPATHY'),
        ('ostéopathe à proximité', _rec(), 'IRRELEVANT', 'R4-NICHE-OSTEOPATHY'),                 # synonym stem
        ('physio plancher pelvien', _rec(), 'NEEDS REVIEW', 'R4-NICHE-PELVIC_FLOOR-MIXED'),      # names physio = a service the client performs -> never irrelevant
        ('pelvic floor exercises', _rec(), 'IRRELEVANT', 'R4-NICHE-PELVIC_FLOOR'),
        ('chiro clinic moncton', _rec('G1-SPECIALTY'), 'IRRELEVANT', 'R4-NICHE-CHIROPRACTOR'),   # own keyword must NOT rescue a not-offered service
        ('physical therapy chiropractor', _rec('G1-SPECIALTY'), 'NEEDS REVIEW', 'R4-NICHE-CHIROPRACTOR-MIXED'),
        ('chiropractor and massage', _rec('G1-SPECIALTY'), 'NEEDS REVIEW', 'R4-NICHE-CHIROPRACTOR-MIXED'),
        ('osteopath for vertigo', _rec('G1-SPECIALTY'), 'NEEDS REVIEW', 'R4-NICHE-OSTEOPATHY-MIXED'),   # vertigo = vestibular (offered) -> review
        ('tmj chiropractor', _rec('G1-SPECIALTY'), 'NEEDS REVIEW', 'R4-NICHE-CHIROPRACTOR-MIXED'),      # tmj is a TRUE specialty -> review
        ('direct billing chiropractor', _rec('G1-SPECIALTY'), 'IRRELEVANT', 'R4-NICHE-CHIROPRACTOR'),  # a payment niche is not a service
        ('podiatrist moncton', _rec('G1-SPECIALTY'), 'IRRELEVANT', 'R4-NICHE-PODIATRY'),
        ('direct billing physiotherapy', _rec(), 'RELEVANT', 'R6'),                                # niche TRUE -> generic offered phrase
    ]:
        v, r, ev = rpp.decide(term, rec)
        if v != exp_v or not r.startswith(exp_r):
            fails.append((term + ' [physio]', f'{v}/{r}', f'expected {exp_v}/{exp_r}*'))
    # dental guards (maplecrestdental 2026-09-29): emergency beats a JSON-false kill; names never irrelevant; specialty keys -> review
    rpd = ReviewPass(_fixture_dental())
    for term, rec, exp_v, exp_r in [
        ('emergency dentist moncton weekend', _rec('G0-EMERGENCY'), 'RELEVANT', ''),          # own keyword or emergency guard - either way never killed
        ('emergency weekend dentist dieppe', _rec('G0-EMERGENCY'), 'RELEVANT', 'R4-NICHE-WEEKEND-EMERGENCY'),
        ('dentist open on weekends', _rec('G1-HOURS'), 'IRRELEVANT', 'R4-NICHE-WEEKEND'),
        ('east coast oral surgery moncton', _rec('G3-COMP'), 'NEEDS REVIEW', 'R4-NICHE-ORAL_SURGERY'),
        ('pediatric dentist moncton', _rec('G1-SPECIALTY'), 'NEEDS REVIEW', 'R4-NICHE-PEDIATRIC'),
        ('direct billing dentist', _rec('G1-SERVICE'), 'IRRELEVANT', 'R4-NICHE-DIRECT_BILLING'),
        ('glo orthodontics', _rec('G3-NAME'), 'NEEDS REVIEW', 'R4-NICHE-ORTHODONTICS'),
    ]:
        v, r, ev = rpd.decide(term, rec)
        if v != exp_v or not r.startswith(exp_r):
            fails.append((term + ' [dental]', f'{v}/{r}', f'expected {exp_v}/{exp_r}*'))
    recs = [{'verdict': 'RELEVANT', 'gate': 'G0-EMERGENCY'}, {'verdict': 'RELEVANT', 'gate': 'G0-NEARME'}, {'verdict': 'RELEVANT', 'gate': 'G3-COMP'}]
    run_review_pass(recs, ['emergency after hours dental', 'after hours dentist near me', 'dr smith direct billing dental'], [1.0, 1.0, 1.0], _fixture_dental())
    if [x['verdict'] for x in recs] != ['RELEVANT', 'IRRELEVANT', 'NEEDS REVIEW']:
        fails.append(('pass 0 [dental]', str([x['verdict'] for x in recs]), 'expected [RELEVANT (emergency), IRRELEVANT, NEEDS REVIEW (name)]'))
    # opt-in relevant_row_lists (vacuumdepot 2026-09-30): off-vertical/admin kill, big-box portal -> review; names + emergency untouched;
    # a vertical without the key keeps the old behaviour (physio fixture: no change to a RELEVANT row)
    vac_cfg = {'offvert': ['hair dryer', 'lawn mower'], 'admin': ['manual', 'customer service'], 'portal': ['costco', 'canadian tire'],
               'relevant_row_lists': {'offvert': 'IRRELEVANT', 'admin': 'IRRELEVANT', 'portal': 'NEEDS REVIEW'}}
    recs = [{'verdict': 'RELEVANT', 'gate': g} for g in ('G4-IN', 'G4-IN', 'G0-NEARME', 'G3-BRAND', 'G4-IN', 'G4-IN')]
    run_review_pass(recs, ['dyson hair dryer', 'kirby vacuum manual', 'shop vac costco near me', 'vacuum depot customer service',
                           'emergency vacuum repair canadian tire', 'central vac repair moncton'], [1.0] * 6, _fixture_physio(), cfg=vac_cfg)
    got = [x['verdict'] for x in recs]
    if got != ['IRRELEVANT', 'IRRELEVANT', 'NEEDS REVIEW', 'RELEVANT', 'RELEVANT', 'RELEVANT']:
        fails.append(('relevant_row_lists [vacuum]', str(got), 'expected [IRR offvert, IRR admin, REVIEW portal, own brand kept, emergency kept, service kept]'))
    recs = [{'verdict': 'RELEVANT', 'gate': 'G4-IN'}]; run_review_pass(recs, ['massage therapy costco'], [1.0], _fixture_physio())
    if recs[0]['verdict'] != 'RELEVANT' or 'audit' in recs[0]:
        fails.append(('relevant_row_lists off by default', recs[0]['verdict'], 'expected RELEVANT untouched (vertical without the key)'))
    # 2026-10-01 fundamentals: typed not-offered, recorded keyword decisions, conversion guard
    def _fx_med(**over):
        m = _fixture_physio(); m.update({'client': 'Medspa', 'vertical': 'medical_aesthetics', 'conflict_decisions': {},
              'targeted_keywords': ['dermatologist near me', 'laser hair removal', 'tattoo removal places'],
              'vertical_terms': ['laser', 'facial', 'botox', 'clinic', 'dermatologist', 'tattoo', 'removal', 'dentist', 'waxing'],
              'services': {'vertical': 'medical_aesthetics', 'services_offered': ['laser hair removal', 'facials', 'botox'],
                           'specialties_offered': {'dermatologist': False, 'waxing': False, 'tattoo_removal': False},
                           'services_not_offered': ['dentist'], 'features_not_offered': ['direct billing'], 'niches_offered': {}, 'team': []}})
        m.update(over); return m
    mfm = _fx_med()
    T = ['dermatologist quispamsis', 'waxing near me', 'tattoo removal saint john', 'dentist quispamsis', 'direct billing facial']
    recs = [{'verdict': 'RELEVANT', 'gate': 'G4-IN'} for _ in T]
    st = run_review_pass(recs, T, [1.0] * len(T), mfm, cfg={})
    got = [(r['verdict'], (r.get('audit') or {}).get('result', '').split(' ->')[0]) for r in recs]
    exp = [('RELEVANT', ''),                                     # TITLE the account bids on -> client's deliberate targeting, bot keeps it
           ('IRRELEVANT', 'R4-NICHE-WAXING'),                   # legacy false service, no bid -> kill (unchanged)
           ('IRRELEVANT', 'R4-NICHE-TATTOO_REMOVAL'),           # SERVICE not offered but bid -> kill + conflict reported (owner Sep 28 rule)
           ('IRRELEVANT', 'R4-NICHE-DENTIST'),                  # explicit services_not_offered title -> author intent, kill
           ('NEEDS REVIEW', 'R4-FEATURE-DIRECT_BILLING')]       # feature, not bid -> review
    if got != exp:
        fails.append(('typed not-offered [medspa]', str(got), str(exp)))
    if st.get('__undecided__'):
        fails.append(('no human decisions needed', str(st.get('__undecided__')), '{} (bot decides from the JSON)'))
    mfk = _fx_med(conflict_decisions={'dermatologist': 'keep', 'tattoo_removal': 'not_offered'})
    recs = [{'verdict': 'RELEVANT', 'gate': 'G4-IN'} for _ in T[:3]]
    run_review_pass(recs, T[:3], [1.0] * 3, mfk, cfg={})
    got = [r['verdict'] for r in recs]
    if got != ['RELEVANT', 'IRRELEVANT', 'IRRELEVANT'] or 'audit' in recs[0]:
        fails.append(('conflict_decisions keep/not_offered', str(got), "['RELEVANT' (keep, untouched), 'IRRELEVANT', 'IRRELEVANT' (decided)]"))
    mft = _fx_med(targeted_keywords=[]); mft['services']['specialties_offered'] = {'dermatologist': False}
    recs = [{'verdict': 'RELEVANT', 'gate': 'G4-IN'}]; run_review_pass(recs, ['dermatologist moncton'], [1.0], mft, cfg={})
    if recs[0]['verdict'] != 'NEEDS REVIEW' or not recs[0]['audit']['result'].startswith('R4-TITLE-DERMATOLOGIST'):
        fails.append(('legacy false title, no bid', recs[0]['verdict'], 'NEEDS REVIEW R4-TITLE-DERMATOLOGIST'))
    recs = [{'verdict': 'IRRELEVANT', 'gate': 'G1-SERVICE', 'reasoning': 'q'}, {'verdict': 'IRRELEVANT', 'gate': 'G4-IN', 'audit': {'result': 'R1-GEO-LEAK -> IRRELEVANT', 'reason': 'x'}},
            {'verdict': 'IRRELEVANT', 'gate': 'G1-SERVICE'}, {'verdict': 'RELEVANT', 'gate': 'G4-IN'},
            {'verdict': 'IRRELEVANT', 'gate': 'G2-QUESTION'}, {'verdict': 'IRRELEVANT', 'gate': 'G0-247'}, {'verdict': 'IRRELEVANT', 'gate': 'G2-REVIEWS'},
            {'verdict': 'IRRELEVANT', 'gate': 'G4-IN', 'audit': {'result': 'R4-NICHE-WAXING -> IRRELEVANT', 'reason': 'w'}}]
    apply_conversion_guard(recs, ['dermatology', 'vacuum repair halifax', 'sushi', 'x', 'how to relieve tooth pain', '24 hour emergency dental', 'prisma dental reviews', 'waxing near me'],
                           [2.0, 1.0, 0.0, 3.0, 15.0, 1.0, 7.0, 2.0], {})
    got = [r['verdict'] for r in recs]
    if got != ['NEEDS REVIEW', 'IRRELEVANT', 'IRRELEVANT', 'RELEVANT', 'IRRELEVANT', 'IRRELEVANT', 'IRRELEVANT', 'NEEDS REVIEW'] or recs[0]['audit']['result'] != 'CONVERSION-GUARD -> NEEDS REVIEW':
        fails.append(('conversion guard', str(got), "[REVIEW judgement kill, IRR geo, IRR 0 conv, REL untouched, IRR question/24-7/reviews (owner hard rules kill), REVIEW not-offered]"))
    recs = [{'verdict': 'IRRELEVANT', 'gate': 'G1-SERVICE'}]; apply_conversion_guard(recs, ['q'], [5.0], {'conversion_guard': False})
    if recs[0]['verdict'] != 'IRRELEVANT':
        fails.append(('conversion guard off', recs[0]['verdict'], 'IRRELEVANT (manifest conversion_guard: false)'))
    if rpp.not_offered('home visits physiotherapy') is not None:   # (returns None: no FALSE key named)                                   # niche None (not stated) never kills
        fails.append(('home visits physiotherapy [physio]', 'not_offered hit', 'expected None (absence is not refusal)'))
    v, r, ev = rpp.decide('chiro clinic moncton', _rec('G1-SPECIALTY'))
    if 'CONFLICT' not in ev or 'chiro clinic moncton' not in ev:
        fails.append(('chiro clinic moncton [conflict text]', ev[:80], "expected CONFLICT naming 'chiro clinic moncton'"))
    # pass 0: JSON-false beats the engine's RELEVANT (near-me, in-area city); untouched rows keep their verdict and get no audit
    recs = [{'verdict': 'RELEVANT', 'gate': 'G0-NEARME'}, {'verdict': 'RELEVANT', 'gate': 'G4-IN'}, {'verdict': 'RELEVANT', 'gate': 'G1-SERVICE'}, {'verdict': 'IRRELEVANT', 'gate': 'G2-QUESTION'}]
    st = run_review_pass(recs, ['chiropractor near me', 'pelvic floor physiotherapy moncton', 'physiotherapy near me', 'how to fix pelvic floor'], [1.0, 1.0, 1.0, 0.0], _fixture_physio())
    got = [x['verdict'] for x in recs]
    if got != ['IRRELEVANT', 'NEEDS REVIEW', 'RELEVANT', 'IRRELEVANT'] or not recs[0]['audit']['result'].startswith('R4-NICHE-CHIROPRACTOR -> IRRELEVANT') or not recs[1]['audit']['result'].startswith('R4-NICHE-PELVIC_FLOOR-MIXED -> NEEDS REVIEW') or 'audit' in recs[2] or 'audit' in recs[3]:
        fails.append(('pass 0 [physio]', f"{got} | {recs[0].get('audit', {}).get('result')} | {recs[1].get('audit', {}).get('result')}", "expected [IRRELEVANT, NEEDS REVIEW, RELEVANT, IRRELEVANT]; pelvic + physiotherapy = MIXED review (service rule), no audit on untouched rows"))
    if not st.get('__conflicts__', {}).get('chiropractor') or 'pelvic floor physiotherapy' not in st['__conflicts__'].get('pelvic_floor', []):
        fails.append(('pass 0 conflicts', str(st.get('__conflicts__')), "expected chiropractor + pelvic_floor keyword conflicts"))
    mfp = _fixture_physio(); mfp['review_pass']['nearme_beats_not_offered'] = True
    recs = [{'verdict': 'RELEVANT', 'gate': 'G0-NEARME'}]; run_review_pass(recs, ['chiropractor near me'], [1.0], mfp)
    if recs[0]['verdict'] != 'RELEVANT':
        fails.append(('nearme_beats_not_offered', recs[0]['verdict'], 'expected RELEVANT (manifest keeps the near-me master rule)'))
    # engine fuzzy vocab (non-dental): a misspelt generic phrase is a service term, a real name is not
    try:
        from .engine import Engine
        eng = Engine(_fixture())
        for term, exp_v, bad_gate in [('apartmentd for rent', 'RELEVANT', 'G3-NAME'), ('ksquared rentals', 'NEEDS REVIEW', None), ('harlow properties', 'NEEDS REVIEW', None)]:
            res = eng.classify(term)
            if res['verdict'] != exp_v or (bad_gate and res['gate'] == bad_gate):
                fails.append((f'engine {term}', f"{res['verdict']}/{res['gate']}", f'expected {exp_v}, not {bad_gate}'))
        engp = Engine(_fixture_physio())   # glued vertical roots -> business name (review), never off-vertical
        for term, exp_v, exp_gate in [('physiofirst', 'NEEDS REVIEW', 'G3-NAME'), ('massageaddict', 'NEEDS REVIEW', 'G3-NAME'), ('physiocare at home', 'NEEDS REVIEW', 'G3-NAME'), ('physiology degree', 'IRRELEVANT', None)]:
            res = engp.classify(term)
            if res['verdict'] != exp_v or (exp_gate and res['gate'] != exp_gate):
                fails.append((f'engine physio {term}', f"{res['verdict']}/{res['gate']}", f'expected {exp_v}/{exp_gate}'))
    except Exception as e:  # noqa: BLE001
        fails.append(('engine fuzzy vocab', repr(e), 'Engine(fixture) must construct and classify'))
    if fails:
        for f in fails:
            print('REVIEW-PASS SELFTEST FAIL:', f)
        raise SystemExit('Review-pass self-tests failed — refusing to run.')
    print(f"Review-pass self-tests passed ({len(cases) + 3} cases).")

if __name__ == '__main__':
    run_review_selftests()
