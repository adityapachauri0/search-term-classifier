"""Keyword classification engine — RULES v4.0 (owner-rule simplification 2026-06-14).
Frozen encoding of the rules doc. Self-tests run on import via run_selftests().

v4.0 three-bucket model (location is ATTACH-ONLY, never verdict-deciding):
  • IRRELEVANT   = off-vertical (animal / wrong industry) OR non-buyer junk (kill words,
                  questions, 'free') OR a GENERIC out-of-area location (no entity). No location lookup.
  • RELEVANT     = own brand / own staff, an OFFERED service, or keyword RESONANCE. Distance attached.
  • NEEDS REVIEW = every other in-vertical entity — names, brand names, competitors, known/national
                  brands, not-offered specialties/niches, unmet hours, insurance/compare. Distance attached.
classify() = _classify_text() (text-only verdict) then _enrich_location() (Places distance + a
plain-English explanation written to its own Location field, for RELEVANT/NEEDS REVIEW only).
"""
import re
import unicodedata, os, json

# ── result helper ──
def R(verdict, gate, qualifier, conf, reasoning, distance='', location=''):
    return {'verdict': verdict, 'gate': gate, 'qualifier': qualifier,
            'confidence': conf, 'reasoning': reasoning, 'distance': distance, 'location': location}

DENTAL = re.compile(r"\b(dent(al|ists?|istes?|istry|aires?)?|tooth|teeth|oral|gums?\b|jaw|maxillofacial|orthognathic|bite\b|implants?|crowns?\b|bridges?\b|dentures?|braces\b|aligners?|invisalign|veneers?|fillings?\b|cleanings?\b|whitening|bleaching|extractions?|root canals?|wisdom (tooth|teeth)|retainers?|sealants?|fluoride|cavit(y|ies)|check ?ups?|hygien\w*|smiles?\b|cdcp|nihb|orthodon\w*|endodon\w*|prosthodon\w*|periodon\w*|scaling|halitosis|bad breath|sedation|tmj|snor(e|ing)|sleep apnea|bone graft\w*|mouth ?guard|night ?guard|sports ?guard|porcelain|composite bond\w*|gum contouring|gingivitis|pericoronitis|abscess|tooth ?ache|dental (pain|emergency)|(broken|chipped|cracked) tooth|lost (filling|crown)|space maintainers?|laser gum|gum (graft|surgery|disease)|root plan\w*|molars?|enamel)\b", re.I)
TITLE = re.compile(r"\b(periodontist|oral surgeon|maxillofacial surgeon|endodontist|prosthodontist|orthodontist|pedodontist|p(e|ae)diatric dentist)s?\b", re.I)
SILENT = re.compile(r"\b(holistic|biological?|mercury.?free|amalgam.?free|ozone|myofunctional|naturopath\w*|homeopath\w*|ayurved\w*)\b", re.I)
# "Holistic" + a dental suffix is a BUSINESS NAME in practice ("Holistic Dental", "Holistic Smiles"),
# NOT a philosophy niche (owner rule Jun 14) -> route to brand recognition, not the G1-NICHE gate.
HOLISTIC_BRAND = re.compile(r"\bholistic\s+(smiles?|dental|dentists?|dentistry)\b", re.I)
ANIMAL = re.compile(r"\b(veterinar\w*|(animal|pet|dog|cat|horse|equine)\s+(dent\w*|teeth|tooth))\b", re.I)

CDCP = re.compile(r"\b(cdcp|nihb|canad(?:a|ian)\s+dental\s+(?:care(?:\s+plan|\s+program)?|plan|program)|canada\s+(?:ca\s+)?my\s+dental|canada\s+ca\s+dental|dental\s+care\s+plan|dental\s+(?:care\s+)?plan\s+canada\b(?!\s+life)|(government|federal) dental (plan|benefit|program|coverage)|first nations dental|non.?insured health|alberta dental benefit)\b", re.I)
# 2026-08-11: regex was too literal — 'canada dental plan login' (≠ 'canadian dental care plan')
# bypassed the admin kill below and classified as a service term.
# 2026-08-12 (client A conversions review): added word-order forms the sheet leaked —
# 'canadian dental PROGRAM', 'dental plan CANADA', 'canada MY dental' (no 'ca').
# CDCP/government-plan PURE ACCOUNT ADMIN (managing your enrolment — not a patient booking) -> kill.
# 2026-08-12: + sun life (program administrator), helpline/hotline, bare call/phone/number —
# safe because the kill still requires NO dental service word left after stripping the plan phrase.
CDCP_ADMIN = re.compile(r"\b(appl(y|ication|ying)|sign ?up|register\w*|registration|enrol\w*|log ?in|login|sign ?in|portal|my account|status|renew\w*|expir\w*|deadline|canada\s*\.?\s*ca\b|service canada|\bcra\b|customer service|support (line|number)|phone number|contact number|sun ?life|helpline\w*|hotline\w*|toll.?free|\bcall(?:s|ing|back)?\b|\bphone\b|\bnumber\b)\b", re.I)
# CDCP coverage / eligibility QUESTION (a patient researching what's covered) -> review, never kill.
CDCP_COVERAGE = re.compile(r"\b(cover(s|ed|age)?|covered by|eligib\w*|qualif\w*|reimburs\w*|claim\b|income|fee guide|grid|benefit\w*|checker)\b", re.I)
FREE_CONSULT = re.compile(r"\bfree (consultation|consult|estimate|assessment|exam)\b", re.I)
# 2026-10-08 (client E): "<material/feeling>-free" is a SERVICE attribute, not a freebie — mercury-free / amalgam-free /
# fluoride-free / metal-free / pain-free / needle-free / interest-free. The bare-free kill must not fire on these.
FREE_COMPOUND = re.compile(r"\b(mercury|amalgam|metal|fluoride|bpa|latex|nickel|gluten|pain|needle|drill|gag|anxiety|stress|worry|hassle|interest)\s*-?\s*free\b", re.I)

# 2026-08-12 (client A: 'montgomery dental centre KESTREL AVENUE nw'): a brand token that is
# immediately followed by a street-type word is an ADDRESS, not the practice name -> not own-brand.
STREET_SUFFIX = re.compile(r"^\s+(avenue|ave|street|st|road|rd|drive|dr|boulevard|blvd|way|crescent|cres|court|ct|lane|ln|trail|tr)\b", re.I)

# Canadian provinces for the far-province geo check (2026-08-12, 'bc dental plan' leak). The client's
# OWN province (manifest 'province') is excluded at init; no 'province' in manifest -> check disabled.
PROVINCE_FORMS = {
    'alberta':               r"alberta",
    'british columbia':      r"british\s+columbia|\bbc\b",
    'ontario':               r"ontario",
    'quebec':                r"quebec|québec",
    'manitoba':              r"manitoba",
    'saskatchewan':          r"saskatchewan|\bsask\b",
    'nova scotia':           r"nova\s+scotia",
    'new brunswick':         r"new\s+brunswick",
    'newfoundland':          r"newfoundland(?:\s+and\s+labrador)?",
    'prince edward island':  r"prince\s+edward\s+island|\bpei\b",
    'yukon':                 r"yukon",
    'northwest territories': r"northwest\s+territories|\bnwt\b",
    'nunavut':               r"nunavut",
}

G2_KILLS = [
 # owner rule 2026-06-18: the word 'insurance' ANYWHERE in the phrase -> IRRELEVANT (insurance-shopper, not a booking).
 ('G2-INSURANCE', re.compile(r"\binsurances?\b", re.I)),
 # owner rule 2026-06-18: the word 'review'/'reviews' ANYWHERE -> IRRELEVANT (researching reviews, not a booking).
 ('G2-REVIEWS', re.compile(r"\breviews?\b", re.I)),
 ('G2-RELIGION', re.compile(r"\b(christian|catholic|biblical|pastoral|faith.?based|muslim|islamic|halal|jewish|kosher|hindu|sikh)\b", re.I)),
 ('G2-FREE', re.compile(r"\b(for free|no cost|at no charge|pro bono|donation|charit\w+|ngo\b|non.?profit|government.?funded|publicly.?funded|subsidi(z|s)ed|sliding scale|low.?income|hardship|voucher|waived|grants?\s+(for|to|toward\w*|program\w*|fund\w*|scheme|available|application)|funding for)\b", re.I)),
 ('G2-PUBLIC', re.compile(r"\b(ohip|medicare|medicaid|nhs|community (centre|center)|social services|helpline|hotline|crisis line)\b", re.I)),
 ('G2-JOBS', re.compile(r"\b(jobs?\b|hiring|vacanc\w+|salar\w+|wages?\b|career in|become a|how to become|training course|certification|diploma|degree\b|internship|practicum|volunteer\w*|dental school|dental assist(ant (course|program)|ing))\b", re.I)),
 ('G2-INFOHARD', re.compile(r"\b(meaning|definition|difference between|types of|signs of|symptoms of|stages of|statistics|history of|pdf\b|worksheet|essay|assignment|case study|quiz|wikipedia)\b|\bvs\.?\b", re.I)),
 ('G2-DIY', re.compile(r"\b(diy|at.?home (braces|filling|extraction|whitening kit)|do it yourself|self.?help|homemade|workbook|template|kit\b|strips\b|app for|online course|youtube|reddit)\b", re.I)),
 ('G2-MEDIA', re.compile(r"\b(movie|show\b|series\b|netflix|episode|cast\b|season \d|lyrics|song\b|documentary|imdb|filters?\b|emoji|instagram|tiktok|snapchat)\b", re.I)),  # socials/AR-filter added 2026-08-11 ('invisalign filter')
 ('G2-REP', re.compile(r"\b(complaints?|scam|lawsuit|sued|refund|negligence|malpractice)\b", re.I)),
 ('G2-B2B', re.compile(r"\b(wholesale|bulk|supplier|distributor|white label|franchise|reseller|for (clinics|businesses))\b", re.I)),
]
JOBS_RX = dict(G2_KILLS)['G2-JOBS']   # reused by the early own-brand gate (brand + hiring -> review)
NO_INSURANCE = re.compile(r"\b(no|without|w ?/ ?o|not? using|dont have|don t have|do not have)\b(?: \w+){0,2} insurances?\b|\buninsured\b", re.I)
G2_REVIEW = [
 ('G2-INSURE', re.compile(r"\b(benefits?\b|blue cross|sun ?life|manulife|great.?west|canada ?life|health and dental|direct bill\w*|coverage|covered by)\b", re.I)),  # 'insurance' moved to G2_KILLS (hard kill); canada life + 'health and dental' added 2026-08-11
 ('G2-DOUBT', re.compile(r"\b(does .{1,30}(work|hurt|help|last)|is .{1,30}(worth it|safe|painful|effective|necessary)|actually (work|help))\b", re.I)),
 # G2-COMPARE removed (owner 2026-06-29): 'best/top dentist' is a high-intent local buyer search, so it
 # now falls through to the normal relevance gates (G4-IN / G0-NEARME) instead of parking in review.
 # ('reviews' still hard-kills via G2_KILLS, so 'best dentist reviews' stays IRRELEVANT.)
]
QUESTION = re.compile(r"^(why|whats?|how|should|can|does|do|is|are|when|which|who|if)\b", re.I)
# v3.3 (owner rule 2026-06-13): question-word terms are IRRELEVANT, not review.
# wh-words kill ANYWHERE in the term; auxiliaries (does/can/is/...) kill at term start.
# 2026-08-11: glued 'whats' (no apostrophe) + 'if ...' conditionals were leaking past both forms.
WH_ANY = re.compile(r"\b(why|whats?|how|when|where|which|who|whose)\b", re.I)

# ── Brand-context guard (owner rule 2026-08-11, client A): a geo-named practice's brand token
# rides on searches for OTHER businesses sharing the name ('kestrel medical clinic' = the walk-in
# 30m away; $2.4k mis-tagged own-brand). Brand + an explicitly off-vertical head noun, with no
# vertical context in the term, is NOT an own-brand search — it falls to the name gates (review).
OFF_VERTICAL_HEAD = re.compile(
    r"\b(medical|medicine|physio\w*|chiropract\w*|optometr\w*|vision|veterinar\w*|vet\b|pharmac\w*|"
    r"school|church|massage|walk.?in|urgent care|family (practice|physician)|physicians?\b|doctors?\b|"
    r"gp\b|p(e|ae)diatrician\w*|podiatr\w*|dermatolog\w*|psycholog\w*|counsell\w*|salon|barber|spa\b|"
    r"grocery|gas station|liquor|restaurant|hotel|bank\b|realtor\w*|lawyer\w*|notary|optical)\b", re.I)
# Same idea for a RESOLVED business name (Places hit): explicitly another trade, no dental word.
OFF_VERTICAL_BIZ = re.compile(
    r"\b(medical|medicine|physio\w*|chiropract\w*|optometr\w*|vision|veterinar\w*|pharmac\w*|school|"
    r"church|massage|walk.?in|urgent care|family practice|physicians?\b|p(e|ae)diatric (clinic|consultants?|associates?)|"
    r"home care|health (centre|center|care)|community health|respiratory|sleep (centre|center|clinic)|insurance|"
    r"mall\b|post\b|gas station|liquor|part(y|ies)|societ(y|ies)|grocery|supermarket|salon|barber|spa\b|"
    r"college|university|financial|equipment|beauty)\b", re.I)
# Auto-body context for DENTAL's bare-'dent' form ('dent repair calgary' is a car, not a molar).
AUTO_BODY = re.compile(r"\b(repairs?|scratch\w*|dings?|paintless|bumper|cars?\b|autos?\b|vehicles?)\b", re.I)

# ── MASTER RULE (owner, 2026-06-20): the phrase "near me" ANYWHERE in a term makes it RELEVANT,
#    overriding EVERY other gate (off-vertical, insurance, free, reviews, name, geo — all of it).
#    Local-intent "near me" is treated as an unconditional buyer signal. Checked first in _classify_text.
NEAR_ME = re.compile(r"\bnear\s+me\b|\bcerca\s+de\s+m[ií]\b", re.I)  # incl. Spanish 'cerca de mí' (owner 2026-07-18)
# Owner master rule: 'emergency' (incl. plural + common typo) ANYWHERE -> RELEVANT, overrides every gate.
EMERGENCY = re.compile(r"\bemerg[ae]nc(?:y|ies)\b|\bemergencias?\b", re.I)  # incl. Spanish 'emergencia' (owner 2026-07-18)
# Owner master rule (highest priority): '24/7' family ANYWHERE -> IRRELEVANT, overrides even emergency/near-me.
# Matches 24/7 24*7 24x7 24×7 24.7 24-7 '24 7' and 'twenty four seven'; NOT bare '247' (needs a separator).
TWENTYFOUR_SEVEN = re.compile(r"\b24\s*[/*x×.\-]\s*7\b|\b24\s+7\b|\btwenty[\s-]?four[\s-]?seven\b", re.I)

# ── LANGUAGE RULE (owner, 2026-06-20): a term written in a NON-Latin script — i.e. a language other
#    than English/French (Arabic, Chinese, Japanese, Korean, Hindi/Devanagari, Punjabi/Gurmukhi,
#    Cyrillic, Hebrew, Thai, Greek, ...) — is IRRELEVANT. Latin-script accents are explicitly allowed
#    (French é è à ç î ô û ; Spanish á í ñ ü ¿ ¡ ; plus decomposed combining marks), so English and
#    French pass straight through. Returns True iff the term contains a non-Latin-script character.
def _foreign_script(raw):
    for ch in raw:
        o = ord(ch)
        if o <= 0x024F:            # ASCII + Latin-1 Supplement + Latin Extended-A/B (covers English/French/Spanish)
            continue
        if 0x0300 <= o <= 0x036F:  # combining diacritical marks (decomposed Latin accents: e + ́  -> é)
            continue
        # NOTE (owner 2026-07-18): Latin Extended Additional (0x1E00-0x1EFF) is deliberately NOT
        # allowed — English/French/Spanish never need it, but Vietnamese diacritics (ồ ế ạ ...)
        # live there and were slipping past the off-language kill.
        if 0x2000 <= o <= 0x206F:  # general punctuation (curly quotes ’ “ ”, en/em dashes, ellipsis)
            continue
        return True                # anything else (CJK, Arabic, Cyrillic, Devanagari, Gurmukhi, ...) -> foreign
    return False

# ── Fuzzy dental-vocabulary rescue (BALANCED): map a misspelled / language-variant token to a
#    canonical dental head-word BEFORE the gates run, so a real dental search is not off-vertical
#    killed for a typo. Safety = (1) curated head-word list, (2) shared-prefix anchor, (3) length-
#    aware edit distance. A rescued term still runs every other gate (junk is still killed).
FUZZY_DENTAL = (
    'dentist', 'dentists', 'dentistry', 'denture', 'dentures',
    'orthodontist', 'orthodontics', 'endodontist', 'periodontist', 'prosthodontist',
    'hygienist', 'invisalign', 'extraction', 'extractions', 'veneers',
    'dentiste', 'dentistes', 'dentaire', 'dentaires', 'orthodontiste',
    'dental',
)
def _damerau(a, b, maxd):
    """Bounded Damerau-Levenshtein (a transposition counts as 1 edit). Returns maxd+1 if exceeded."""
    la, lb = len(a), len(b)
    if abs(la - lb) > maxd:
        return maxd + 1
    prev2, prev = None, list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        rowbest = cur[0]
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
            rowbest = min(rowbest, cur[j])
        if rowbest > maxd:
            return maxd + 1
        prev2, prev = prev, cur
    return prev[lb]
def has_fuzzy_dental(t):
    """True if any token is a misspelled / language-variant dental head-word (prefix-anchored,
    length-aware edit distance). Used ONLY to mark a term as in-vertical so a typo isn't
    off-vertical killed — the ORIGINAL token is left untouched, so brand/name detection still
    sees it (e.g. 'dentl smiles' stays G3-NAME instead of being flattened to a generic service).
    Guards block rental/mental->dental, brakes->braces, filing->filling, dancer->dentist."""
    for w in t.split():
        if len(w) < 5 or DENTAL.search(w):
            continue
        for h in FUZZY_DENTAL:
            pfx = 4 if len(h) <= 6 else 3
            if w[:pfx] != h[:pfx]:
                continue
            thr = 1 if max(len(w), len(h)) <= 7 else 2
            if _damerau(w, h, thr) <= thr:
                return True
        # 2026-12-04: a one-keystroke slip INSIDE the 4-letter prefix ('desntist', 'demtist', 'dwntist', 'denral',
        # 'denatl') missed the prefix anchor above. Same first letter + edit distance 1 against the core d-words only;
        # the first-letter anchor still blocks rental/mental -> dental.
        if len(w) >= 6:
            for h in ('dentist', 'dentists', 'dental', 'dentistry', 'denture', 'dentures'):
                if w[0] == h[0] and abs(len(w) - len(h)) <= 1 and _damerau(w, h, 1) <= 1:
                    return True
    return False

# Compound BRAND tokens: a dental head-word fused (no space) with another part -> almost always a clinic
# name. Caught as a PREFIX ("dentalife", "dentalcare", "smilesdental") OR a SUFFIX ("sundental",
# "citydental", "brightdental"). A blocklist keeps ordinary English words that merely END in "-dental"
# (accidental, incidental, transcendental...) off-vertical instead of mis-routing them to a name.
DENTAL_COMPOUND_ROOTS = ('dental', 'dentist')           # matched ANYWHERE inside a longer glued token
DENTAL_COMPOUND_AFFIX = ('denture', 'smiles', 'smile')  # prefix/suffix only (shorter / more ambiguous)
DENTAL_WORD_BLOCKLIST = frozenset((
    'accidental', 'incidental', 'coincidental', 'occidental', 'transcendental',
    'indenture', 'indentures', 'indentured',
))
def is_dental_compound(w):
    """True if token w fuses a dental head-word (no space) ANYWHERE inside a longer token -> almost always
    a clinic name ('dentalcare','smilesdental','sundental','mydentalclinic'). The blocklist keeps ordinary
    English words ('accidental','indenture') out. Routes to G3-NAME (review), never off-vertical IRRELEVANT."""
    if len(w) < 7 or DENTAL.search(w) or w in DENTAL_WORD_BLOCKLIST:
        return False
    if any(root in w and len(w) - len(root) >= 2 for root in DENTAL_COMPOUND_ROOTS):
        return True
    return any((w.startswith(a) or w.endswith(a)) and len(w) - len(a) >= 2 for a in DENTAL_COMPOUND_AFFIX)
BUYING = re.compile(r"\b(cost|price|how much|fees?\b|rates?\b|book\w*|near me|close by|open (today|now|late|sunday|saturday)|hours\b|accepting( new)? patients?|direct bill|same.?day|emergency|urgent|affordable|appointments?\b|walk.?in|consult\w*|find a|need a?)\b", re.I)

GENERIC_TOKENS = set("dental dentistry dentist dentists clinic clinics centre center centres centers care wellness family smiles smile inc dr dds the a an and or for in at of my your on - calgary se sw ne nw alberta ab south southeast".split())
# honorifics/credentials stripped from Service-JSON team names (and ignored as staff-adjacent words)
_TITLE_STOP = {'dr', 'dds', 'dmd', 'bds', 'msc', 'prof', 'mr', 'mrs', 'ms', 'the', 'and',
               'dental', 'clinic', 'dentist', 'dentistry', 'office', 'associates'}
# Universal geo qualifier words (directions + generic location stopwords) — NO city/province names, so the
# city floor stays client-agnostic. The client's OWN city/province come from self.weak_in (per-manifest).
GEO_QUALIFIERS = frozenset("ne nw se sw n s e w north south east west northeast northwest southeast southwest central greater near me nearby close by in at of the a an and area areas region district county metro downtown uptown city".split())
# Service/specialty words that are NOT distinctive when matching a COMPETITOR's name.
# Without stripping these, a clinic like "Central Calgary Dental & Orthodontics" collapses to
# the single token {orthodontics} (geo+dental already stripped) and then WILDCARD-MATCHES any
# term containing "orthodontics" — e.g. a DIFFERENT, 18km-away "Deerfoot Meadows Orthodontics".
# Stripping them means an all-generic/all-service competitor yields no usable token and is
# skipped from token-matching (it gets resolved by real distance via Places/geo instead).
SERVICE_CAT = set("orthodontics orthodontist orthodontists ortho endodontics endodontist endodontists endo periodontics periodontist periodontists perio prosthodontics prosthodontist prosthodontists pedodontics pedodontist pediatric paediatric denture dentures denturist implant implants implantology cosmetic aesthetic aesthetics emergency urgent braces aligners invisalign oral maxillofacial surgery surgeon surgical hygiene hygienist sedation whitening veneer veneers".split())
COMP_STOP = GENERIC_TOKENS | SERVICE_CAT | set("group associates office offices co ltd pc llp practice studio house spa lounge boutique collective gallery hub".split())

def make_competitor_tokens(name):
    """Distinctive tokens of a competitor's business name for token-subset matching.
    Strips generic business words AND service/specialty words, so a competitor can never be
    matched by a bare service word alone. Returns [] for all-generic/all-service names AND for
    common-word-only names ("Double Care Dental" -> 'double', "West Dental Care" -> 'west') — a
    lone everyday word would subset-match every term containing it (owner rule 2026-06-20); those
    competitors get resolved by real Places distance instead of by token. (BRAND_COMMON resolved at call time.)"""
    toks = [w for w in re.split(r"[^a-z0-9]+", (name or '').lower()) if w and w not in COMP_STOP]
    if not any(w not in BRAND_COMMON for w in toks):
        return []
    return toks


def _glue_token_hit(singles, parts):
    """True if any distinctive token in `singles` equals the concatenation of 2+ ADJACENT tokens in
    ordered `parts`, each piece >=3 chars (e.g. 'highstreet' == 'high'+'street'). Whitespace-only
    relaxation — exact string after dropping a space — so it can't cross a brand boundary the way a
    typo/edit-distance match could. Consulted ONLY after the exact-overlap tests fail (additive)."""
    n = len(parts)
    for s in singles:
        if len(s) < 6 or s in PLACES_STOP:            # 2 pieces x >=3 chars => a real glued token is >=6
            continue
        for i in range(n):
            if len(parts[i]) < 3:
                continue
            acc = parts[i]
            for j in range(i + 1, n):                 # j>i guarantees the match spans 2+ tokens
                if len(parts[j]) < 3:
                    break
                acc += parts[j]
                if len(acc) > len(s):
                    break
                if acc == s:
                    return True
    return False


def places_name_matches(term, name):
    """True if a Google Places business `name` is a CONFIDENT match for search `term`.
    Owner rule (Jun 14): match on the PRIMARY name (text OUTSIDE any parentheses). Only fall
    back to a parenthetical alias/branch when the term's distinctive tokens number >=2 AND all
    appear in the name. This rejects coincidental single-token collisions with acronyms /
    marketing text stashed inside parentheses — e.g. 'scoped dental' -> '... (SCOPed Dentistry)',
    'hollywood smile' -> a Turkey clinic — while keeping real aliases like 'Vivo Dental
    (Currie Barracks)' or 'Amara Dental (32 Ave Dental)'."""
    tset = {w for w in re.split(r"[^a-z0-9]+", (term or '').lower()) if w}
    full = {w for w in re.split(r"[^a-z0-9]+", (name or '').lower()) if w}
    primary = {w for w in re.split(r"[^a-z0-9]+", re.sub(r"\(.*?\)", " ", name or '').lower()) if w}
    if (tset & primary) - PLACES_STOP:
        return True                                   # overlaps the real (primary) name on a DISTINCTIVE word
    q_dist = tset - PLACES_STOP
    if len(q_dist) >= 2 and q_dist <= full:
        return True                                   # strong full alias/branch match only
    # GLUED-TOKEN recovery (owner-approved 2026-06-29): a no-space search token ('highstreet') that
    # reconstructs adjacent words of the real primary name ('High Street') is the SAME brand. Bounded
    # to whitespace-only relaxation (each piece >=3 chars) so it can't bind to a different business the
    # way a typo/edit-distance match could. Reached only after the exact-overlap tests above fail.
    primary_seq = [w for w in re.split(r"[^a-z0-9]+", re.sub(r"\(.*?\)", " ", name or '').lower()) if w]
    term_seq = [w for w in re.split(r"[^a-z0-9]+", (term or '').lower()) if w]
    return (_glue_token_hit(q_dist, primary_seq)
            or _glue_token_hit({w for w in primary_seq if w not in PLACES_STOP}, term_seq))
SERVICE_WORD = re.compile(r"^(dental|dentist\w*|tooth|teeth|oral|gum|jaw|implant\w*|crown\w*|bridge\w*|denture\w*|brace\w*|aligner\w*|invisalign|veneer\w*|filling\w*|cleaning\w*|whitening|extraction\w*|root|canal|wisdom|retainer\w*|sealant\w*|fluoride|cavity|cavities|checkup\w*|hygien\w*|smile\w*|guard\w*|cosmetic|general|family|emergency|urgent|p(e|ae)diatric|kids?|child\w*|sedation|surger\w*|surgeon\w*|surgical|anxiet\w*|anxious|phobi\w*|nervous|scared|afraid|fear\w*|tmj|snore|sleep|apnea|bone|graft\w*|scaling|halitosis|breath|grind\w*|cancer|screening|composite|bonding|contouring|porcelain|affordable|best|top|good|cheap|new|local|near|me|nearby|same|day|walk|emergency|24|hour|appointment\w*|book\w*|booked|accepting|patients?|schedul\w*|reserv\w*|cost|price|exam\w*|xray\w*|x-ray\w*|senior\w*|adult\w*|laser|gentle|painless|female|male|open|today|now|late|weekend|saturday|sunday|clinic\w*|office\w*|care|centre|center|in|the|a|an|and|or|for|my|your|of|on|at|to|with|without|that|is|are|do|does|how|what|where|find|need|looking)$", re.I)

# Brand-bank tokenization: distinctive tokens of a business name. Strips only true
# business-type words (keeps 'smiles'/'family'/'wellness' so "Brightwater Smiles" stays
# distinctive). Returns [] for location/generic-only names (unsafe to pattern-match).
BRAND_GENERIC = {'dental','dentistry','dentist','dentists','clinic','clinics','centre','center',
                 'care','co','inc','ltd','pc','group','associates','office','offices','the','of','and'}
BRAND_WEAK_GEO = {'north','south','east','west','central','downtown','nw','ne','sw','se','city',
                  'calgary','lake','valley','park','market','square','crossing','village','hill',
                  'hills','ridge','point','gate','common','commons','plaza','mall','place','heights',
                  'meadows','glen','creek','bay','town','towne','area','region'}
# Common English words that are NOT a distinctive brand identity ON THEIR OWN. A clinic name that
# collapses to a SINGLE one of these — "One Dental" -> 'one', "Family Dental" -> 'family',
# "Smile Dental" -> 'smile', "Gentle Dental" -> 'gentle' — would otherwise pattern-match EVERY term
# containing that everyday word ("one teeth filling cost", "implants in one day"). Such a name is
# unbankable (make_brand_tokens -> []) and is never bank-matched (match_bank skips it). MULTI-token
# names keep all their tokens — the all-tokens-present rule already makes those safe (owner rule 2026-06-20).
BRAND_COMMON = frozenset((
    'one','two','three','four','five','six','seven','eight','nine','ten','first','second','third',
    'single','double','new','my','your','our','best','top','good','great','prime','premier','plus',
    'pro','max','total','complete','perfect','quality','advanced','elite','ideal','simple','pure',
    'true','real','vital','gentle','bright','smart','easy','happy','modern','healthy','active','caring',
    'trusted','friendly','smile','smiles','family','wellness','health','local','open','now','today',
    # 2026-09-28: everyday words that ride in ORDINARY dental searches ('service canada dental', 'emergency
    # dentist', 'general dentist', 'clear aligners', 'full mouth implants', 'no insurance dentist'). The
    # One client run (Sep 6) banked 'Dental Service Group' as the lone token 'service', which then sent
    # every 'dental service ...' term to G3-NAME in EVERY dental client — the engine self-test caught it.
    'service','services','canada','canadian','general','emergency','street','start','clear','go','no','core',
    'method','brush','enjoy','shine','universal','signature','dynamic','advance','discover','imagine',
    'progressive','express','full','love','twin','peak','academy','direct',
    # 2026-10-03 (client G, bilingual NB): French head nouns are as generic as 'dental clinic'.
    # 'Clinic Dentaire / Dental Clinic' was banked as the lone token 'dentaire' and G3-NAME-matched every
    # 'clinique dentaire moncton' / 'implant dentaire' / 'blanchiment dentaire' search.
    'dentaire','dentaires','clinique','cliniques','cabinet','dentiste','dentistes','soins','centre','cliniquedentaire',
)) | GENERIC_TOKENS | BRAND_WEAK_GEO

# ── Common-English-word oracle (owner rule A, 2026-06-20): the name-detector must require REAL evidence
#    of a name, not just a word the dental vocab doesn't know. A token that IS a common English word is
#    NOT a distinctive person/clinic name on its own ('service','canada','full','one','express','love').
#    A token that is NOT in the dictionary is proper-noun-ish ('meadowlark','charanduk','seaton') = name
#    evidence. Bundled english_words.txt (copied from the system dict) keeps this deterministic; fall back
#    to the OS dict, then to empty (which degrades to MORE names flagged — the SAFE direction).
def _load_english_words():
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, 'english_words.txt'), '/usr/share/dict/words'):
        try:
            with open(p, encoding='utf-8', errors='ignore') as f:
                return frozenset(w.strip().lower() for w in f if w.strip())
        except OSError:
            continue
    return frozenset()
ENGLISH_WORDS = _load_english_words()

def load_vertical_config(vertical):
    """classifier/verticals/<vertical>.json if present (review-pass rules, fuzzy core nouns, sweep keywords),
    else None. 2026-09-28: first file is apartment_rental.json (Harbourview). Dental stays hard-coded."""
    vdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'verticals')
    p = os.path.join(vdir, f"{vertical or ''}.json")
    if not os.path.exists(p):
        # 2026-12-04: verticals/_aliases.json maps a manifest vertical name to its pack ('therapy' -> 'counselling')
        try:
            alias = json.load(open(os.path.join(vdir, '_aliases.json'))).get(str(vertical or '').lower())
        except (OSError, ValueError):
            alias = None
        if alias:
            p = os.path.join(vdir, f"{alias}.json")
    try:
        return json.load(open(p))
    except (OSError, ValueError):
        return None


def _load_first_names():
    try:
        return frozenset(l.strip().lower() for l in open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'first_names.txt')) if l.strip())
    except OSError:
        return frozenset()
FIRST_NAMES = _load_first_names()   # tools/build_first_names.py (system list + map cache + reviewed sheets)
STREET_ADDR = re.compile(r"^\d{2,6} [a-z0-9 ]*\b(rd|road|st|street|ave|avenue|blvd|boulevard|dr|drive|hwy|highway|pkwy|parkway|ln|lane|way|ct|court|pl|place|circle|cir|trail|trl)\b", re.I)


def svc_offer_blob(svc):
    """Lower-case text of everything the services JSON says the client OFFERS (2026-12-04): services_offered, TRUE
    specialty/niche keys and the practitioners' modalities / training / focus areas. Not-offered lists and notes are
    left out. Used to decide whether a vertical-pack topic is 'mentioned in the JSON'."""
    out = []
    def walk(x):
        if isinstance(x, str): out.append(x)
        elif isinstance(x, (list, tuple)): [walk(i) for i in x]
        elif isinstance(x, dict): [walk(v) for k, v in x.items() if k != 'name']
    svc = svc or {}
    walk(svc.get('services_offered') or [])
    walk(svc.get('practitioner_credentials') or [])
    for fld in ('specialties_offered', 'niches_offered'):
        for k, v in (svc.get(fld) or {}).items():
            if v is True and not str(k).startswith('_'):
                out.append(str(k).replace('_', ' '))
    return ' | '.join(out).lower()


def topic_rx(key, syns):
    pats = [re.escape(str(key).replace('_', ' '))] + [str(x) for x in (syns or [])]
    return re.compile(r"\b(?:" + "|".join(pats) + r")\b", re.I)


def topic_literals(key, syns):
    """plain words of a topic's key + synonyms (regex synonyms are skipped) -> vocabulary when the topic is offered."""
    out = set()
    for ph in [str(key).replace('_', ' ')] + [str(x) for x in (syns or [])]:
        if re.fullmatch(r"[a-z0-9 ]+", ph):
            out |= {w for w in ph.split() if len(w) > 1}
    return out


# scripts of the languages a client can list in languages_offered (2026-12-04: a Farsi search was G0-LANG killed for a
# practice that offers Farsi sessions)
LANG_SCRIPTS = {'arabic': [(0x0600, 0x06FF), (0x0750, 0x077F), (0xFB50, 0xFDFF), (0xFE70, 0xFEFF)],
                'devanagari': [(0x0900, 0x097F)], 'gurmukhi': [(0x0A00, 0x0A7F)], 'hangul': [(0xAC00, 0xD7AF), (0x1100, 0x11FF), (0x3130, 0x318F)],
                'cjk': [(0x4E00, 0x9FFF), (0x3040, 0x30FF), (0x3400, 0x4DBF)], 'cyrillic': [(0x0400, 0x04FF)],
                'bengali': [(0x0980, 0x09FF)], 'tamil': [(0x0B80, 0x0BFF)], 'gujarati': [(0x0A80, 0x0AFF)], 'thai': [(0x0E00, 0x0E7F)],
                'hebrew': [(0x0590, 0x05FF)], 'greek': [(0x0370, 0x03FF)]}
LANG_TO_SCRIPT = {'farsi': 'arabic', 'persian': 'arabic', 'dari': 'arabic', 'urdu': 'arabic', 'arabic': 'arabic', 'pashto': 'arabic',
                  'hindi': 'devanagari', 'marathi': 'devanagari', 'nepali': 'devanagari', 'punjabi': 'gurmukhi', 'korean': 'hangul',
                  'chinese': 'cjk', 'mandarin': 'cjk', 'cantonese': 'cjk', 'japanese': 'cjk', 'russian': 'cyrillic', 'ukrainian': 'cyrillic',
                  'bengali': 'bengali', 'tamil': 'tamil', 'gujarati': 'gujarati', 'thai': 'thai', 'hebrew': 'hebrew', 'greek': 'greek'}


def offered_script(raw, languages):
    """name of the offered language whose script the (non-Latin) term is written in, else None."""
    for lang in languages or []:
        sc = LANG_TO_SCRIPT.get(str(lang).strip().lower())
        if sc and any(lo <= ord(ch) <= hi for ch in raw for lo, hi in LANG_SCRIPTS[sc]):
            return str(lang)
    return None
def _is_namelike(w):
    """True if token w is a distinctive NAME token: longer than 2 chars and NOT a common English word
    (system dictionary) nor a common/geo brand word. Surnames/coined clinic words are namelike; everyday
    words are not. NB: common surnames that are dictionary words (patel, smith, grant) are NOT namelike —
    those are caught instead by the honorific path ('dr patel') when present."""
    return len(w) > 2 and w not in ENGLISH_WORDS and w not in BRAND_COMMON

# Stoplist for confirming a Google Places business match: generic words + INSTITUTIONAL/government words.
# Without the institutional words, a dental term coincidentally sharing 'service'+'canada' with a "Service
# Canada Centre" (a government office) was wrongly confirmed as a business match (owner-reported 2026-06-20).
# NOTE: deliberately does NOT include geo/neighbourhood words (market, mall, temple, square, west, ...) —
# those ARE distinctive in real clinic names ("Market Mall Dental", "Temple Square Dental").
PLACES_STOP = GENERIC_TOKENS | frozenset(
    "service services canada canadian government federal provincial registry agency association "
    "society foundation".split())
# Stop-words for TARGETED-KEYWORD resonance: generic + geo + common intent words, so a generic
# keyword like "dentist near me" yields NO distinctive tokens (it must not resonate with everything).
RESONANCE_STOP = GENERIC_TOKENS | BRAND_WEAK_GEO | set(
    "near me nearby best top cheap affordable find need good local new open now today same day "
    "in to with on at by from a an the of for my your and or is are do does how what where when "
    "which who looking want get book booking booked appointment appointments "
    # generic measure/quality words that ride in on keyword phrases (e.g. 'implants cost',
    # 'health care', 'braces price') — they carry no vertical meaning and must not enter the
    # service vocab, or off-vertical terms ('car rental cost', 'mental health') read as relevant.
    # 2026-08-11 (client A): 'plan'/'care'/'check' rode in from targeted keywords ('canadian
    # dental plan', 'complete dental care') and made bare 'plan' / 'medical check' / 'home care for
    # seniors' read as offered services.
    "cost costs price prices pricing fee fees rate rates quote quotes health "
    # audience words are who, not what — alone they must not make a term read as a service
    # ('home care for seniors' rode in on 'seniors' from 'canadian dental plan for seniors')
    "plan plans care check checks senior seniors adult adults kid kids child children "
    "family families home homes government governments federal provincial assistance program programs "
    "canada canadian ca".split())

def make_brand_tokens(name):
    toks = [w for w in re.split(r'[^a-z0-9]+', (name or '').lower()) if w and not w.isdigit()]
    core = [w for w in toks if w not in BRAND_GENERIC]
    # Need >=1 token that is genuinely distinctive — not geo, not a common English word. A name whose
    # only token(s) are common/geo words ("One Dental" -> 'one', "Family Dental" -> 'family') is unsafe:
    # its lone token would subset-match every term containing that word. (BRAND_COMMON ⊇ BRAND_WEAK_GEO.)
    if not any(w not in BRAND_COMMON for w in core):
        return []   # nothing distinctive / location-only / common-word-only -> unsafe to pattern-match
    return core

def make_brand_pattern(name):
    """Adjacency phrase regex for a business's distinctive tokens (used for own-brand regex)."""
    core = [w for w in re.split(r'[^a-z0-9]+', (name or '').lower()) if w and w not in BRAND_GENERIC] \
        or [w for w in re.split(r'[^a-z0-9]+', (name or '').lower()) if w]
    parts = []
    for i, w in enumerate(core):
        if i == len(core) - 1:
            base = w[:-1] if (w.endswith('s') and len(w) > 3) else w
            parts.append(re.escape(base) + 's?')
        else:
            parts.append(re.escape(w))
    return r'\b' + r'\s+'.join(parts) + r'\b' if parts else r'\b' + re.escape((name or '').lower()) + r'\b'


# Specialist title (TITLE regex) -> service-config specialty key.
TITLE_SPECIALTY = {
    'orthodontist': 'orthodontics', 'periodontist': 'periodontics', 'endodontist': 'endodontics',
    'prosthodontist': 'prosthodontics', 'oral surgeon': 'oral_surgery',
    'maxillofacial surgeon': 'oral_surgery', 'pedodontist': 'pediatric',
    'pediatric dentist': 'pediatric', 'paediatric dentist': 'pediatric',
}
# Procedure PHRASE (not a practitioner-title noun) -> service-config specialty key. The TITLE regex
# only matches the practitioner ("oral surgeon"); the procedure form ("oral surgery", "oral and
# maxillofacial surgery") bypasses it and would leak to RELEVANT even when the practice doesn't offer
# the specialty. This routes those phrases through the SAME service-first gate (owner rule 2026-06-25,
# client A: "south calgary oral surgery" must hit the oral_surgery specialty gate, not auto-relevant).
PROCEDURE_SPECIALTY = [
    # 'maxillofacial' / 'orthognathic' are unambiguous oral-surgery-specialty markers on their own;
    # 'oral surgery/surgical' is the procedure form of the 'oral surgeon' title. ('oral' alone is NOT a
    # marker — it's general dental vocab, so a bare 'oral' must require the surgery word to qualify.)
    (re.compile(r"\b(maxillofacial|orthognathic|oral\s+surger(y|ies|ical)|oral\s+(and\s+|&\s+)maxillofacial)\b", re.I), 'oral_surgery'),
]
# Availability / business-hours intent in a search term (the literal round-the-clock demand).
HOURS_24 = re.compile(r"\b(24[\s/-]?7|24[\s-]?hours?|24[\s-]?hrs?|24[\s-]?h\b|twenty.?four hour|round.the.clock|all.?night|overnight)\b", re.I)  # '24 h'/'24h' (incl. French 'ouverte 24h') added 2026-07-22

# 2026-08-14 (client B): a denturist / denture clinic is a distinct specialty from a
# general dentist — denturists are separately licensed and don't do fillings/crowns/whitening.
# Someone typing "denture clinic calgary" wants a denturist, NOT a GP dental practice that
# happens to make dentures. Fires early (before service+geo rescue) so the "denture" service
# word in DIRECT_SVC can't rescue it. G6-DENTURIST review verdict — never irrelevant (still
# in-vertical) but also never routes to a GP dental practice as-relevant.
DENTURIST_ONLY = re.compile(r"\b(denture\s+clinic|denturist|denture\s+cent(re|er)|denture\s+studio)\b", re.I)


class Engine:
    def __init__(self, manifest):
        m = manifest
        self.radius = m['radius_km']
        self.brand = re.compile(m['brand_regex'], re.I)
        self.roster = re.compile(m['roster_regex'], re.I)
        self.team_toks = set()  # single tokens harvested from the Service JSON team (weak alone; see _staff_match)
        # True when roster_regex is still the create_client.py placeholder = team NEVER populated, so the
        # MANDATORY TEAM CHECK matches nothing and every staff name falls to G3-NAME review (owner-reported
        # 2026-06-21, client A). Callers (classify.py / server boot) surface this loudly.
        self.roster_empty = '__no_roster__' in (m.get('roster_regex') or '') or not (m.get('roster_regex') or '').strip()
        self.in_area = re.compile(m['in_area_regex'], re.I)
        self.out_area = re.compile(m['out_area_regex'], re.I)
        # weakest in-area tokens (bare city/province) — overridden by any specific out-area match
        self.weak_in = {x.lower() for x in (m.get('city'), m.get('province')) if x}
        self.city = (m.get('city') or '').strip()   # client's own city -> drives the G4-CITY local floor
        # far-province check (2026-08-12): any OTHER Canadian province in a term is out-of-area
        # ('bc dental plan' for a Calgary client). Disabled when the manifest has no 'province'.
        _own_prov = (m.get('province') or '').lower().strip()
        if _own_prov:
            _far = [rx for name, rx in PROVINCE_FORMS.items()
                    if name != _own_prov and not re.fullmatch(rx, _own_prov, re.I)]
            self.far_prov = re.compile(r"\b(" + "|".join(_far) + r")\b", re.I) if _far else None
        else:
            self.far_prov = None
        # competitors: list of {name, distance_km, tokens(set of distinctive words)}
        # Client-geo tokens are NEVER distinctive in a competitor name. The generic stoplist
        # filters 'calgary' but can't know every client's city: an Edmonton client got
        # 'Edmonton Emergency Dentists' -> ['edmonton'], which then G3-COMP-matched EVERY
        # term containing the client's own city. Subtract manifest city/province tokens; a
        # name that reduces to geo-only is skipped (Places still resolves it by full name).
        _geo_toks = set()
        for _g in (m.get('city'), m.get('province')):
            for _t in re.split(r'[^a-z0-9]+', (_g or '').lower()):
                if _t:
                    _geo_toks.add(_t)
        # 2026-08-27 (therapy client, therapy vertical): a manifest may list vertical-generic words that are
        # NOT distinctive inside a competitor name ('psychology', 'counselling', 'services'...) — the dental
        # COMP_STOP can't know every vertical's head nouns, and a lone 'psychology' left over from 'Waterloo
        # Psychology Group' would G3-COMP-match every psychology term. Subtracted exactly like geo tokens;
        # a name that reduces to nothing is skipped (Places still resolves it by full name). Default: no-op.
        _geo_toks |= {str(_t).lower().strip() for _t in (m.get('competitor_stop_tokens') or []) if str(_t).strip()}
        self._client_geo_toks = set(_geo_toks)
        self.competitors = []
        for c in m.get('competitors', []):
            toks = [t for t in make_competitor_tokens(c['name']) if t not in _geo_toks]
            if toks:
                self.competitors.append({'name': c['name'], 'distance': c['distance_km'], 'tokens': toks})
        # known brands: shared seed file (auto-applies to EVERY client) + optional manifest additions.
        # Matched as adjacency phrases, BEFORE the name-suspect test. National/online chains that
        # the local Places sweep can't catch (e.g. "Affordable Dentures", "SmileDirect").
        self.known_brands = []
        seed = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'known_brands.json')
        entries = []
        if os.path.exists(seed):
            entries += json.load(open(seed)).get('brands', [])
        entries += m.get('known_brands', [])
        for b in entries:
            try:
                self.known_brands.append({'name': b['name'], 're': re.compile(b['pattern'], re.I),
                                          'disp': b.get('disposition', 'review')})
            except re.error:
                pass
        # BRAND BANK: per-vertical, shared, accumulating. Token-subset matched. Recognizes
        # brand names harvested from OTHER clients' sheets (the cross-client memory).
        self.vertical = manifest.get('vertical', 'dental')
        self.bank_brands = []
        bankf = os.path.join(os.environ.get('STC_BRAND_BANK_DIR') or os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'brand_bank'), f'{self.vertical}.json')
        if os.path.exists(bankf):
            try:
                for b in json.load(open(bankf)).get('brands', []):
                    toks = b.get('tokens') or make_brand_tokens(b['name'])
                    if toks:
                        self.bank_brands.append({'name': b['name'], 'tokens': toks, 'sources': b.get('sources', [])})
            except (ValueError, KeyError):
                pass
        # ── SERVICE CONFIG (crawled per-client offerings) + TARGETED KEYWORDS ──
        # When present, drives the service-first gate: a niche/specialty the client does NOT
        # offer -> IRRELEVANT (or NEEDS REVIEW if the term resonates with a keyword they target).
        svc = m.get('services') or {}
        self.has_svc = bool(svc)
        # ── TEAM ROSTER from the uploaded Service JSON ──────────────────────────────
        # The Service JSON may carry the team as "team"/"roster"/"dentists": a list of
        # names ("Dr. Jane Example"). We tokenize each to distinctive words and OR
        # them with the manifest's roster_regex, so ONE upload populates and utilizes
        # the team — no separate wizard field needed. roster_empty stays True only when
        # BOTH sources are empty (preserving the mandatory-team-check abort gate).
        team_toks = []
        for _name in (svc.get('team') or svc.get('roster') or svc.get('dentists') or []):
            for _tok in re.split(r'[^a-z0-9]+', str(_name).lower()):
                if len(_tok) >= 3 and _tok not in _TITLE_STOP:
                    team_toks.append(re.escape(_tok))
                    self.team_toks.add(_tok)
        team_toks = sorted(set(team_toks))
        _manifest_rx = (m.get('roster_regex') or '')
        _manifest_empty = '__no_roster__' in _manifest_rx or not _manifest_rx.strip()
        _parts = ([] if _manifest_empty else [_manifest_rx]) + ([r'\b(' + '|'.join(team_toks) + r')\b'] if team_toks else [])
        self.roster = re.compile('|'.join(_parts), re.I) if _parts else re.compile(r'\b__no_roster__\b', re.I)
        self.roster_empty = not _parts
        self.specialties_offered = {str(k).lower(): bool(v) for k, v in (svc.get('specialties_offered') or {}).items()}
        self.niches_offered = {str(k).lower(): bool(v) for k, v in (svc.get('niches_offered') or {}).items()}
        self.hours = svc.get('hours') or {}
        # 2026-08-14: emergency_policy is a first-class schema block ({same_day_appointments,
        # after_hours_line, on_call_dentist, walk_in_accepted, handles: [...]}). The 24-hour
        # gate reads after_hours_line/on_call_dentist here too, not just from hours.
        self.emergency_policy = svc.get('emergency_policy') or {}
        self.has_after_hours = bool(self.hours.get('after_hours_line') or self.hours.get('is_24_hour')
                                    or self.emergency_policy.get('after_hours_line')
                                    or self.emergency_policy.get('on_call_dentist'))
        # 2026-11-29 (owner): same_day_appointments is NOT after-hours cover. It used to count here, which
        # switched the G0-247 hard kill off for nearly every client (several clients).
        # Does this client accept CDCP / government dental plans? (drives the CDCP intent gate)
        # Accept both legacy 'accepts' and newer 'programs_accepted' schema for the services JSON.
        self.accepts_cdcp = any(CDCP.search(str(a)) for a in (svc.get('accepts') or svc.get('programs_accepted') or []))
        # 2026-08-27 (therapy client): resonance must ignore the VERTICAL'S OWN head nouns and the client's geo,
        # exactly as 'dentist'/'calgary' are ignored via GENERIC_TOKENS — otherwise a 1-token keyword like
        # 'therapist' or 'therapy waterloo' resonates with EVERY term and bypasses the not-offered gates.
        rstop = set(RESONANCE_STOP)
        rstop |= {'service', 'services', 'support', 'supports', 'supporting'}   # 2026-08-27: never distinctive in a keyword ('family therapy services' -> {})
        rstop |= {w for w in re.split(r"[^a-z0-9]+", str(self.vertical).lower()) if w}
        for vt in (m.get('vertical_terms') or []):
            rstop |= {w for w in re.split(r"[^a-z0-9]+", str(vt).lower()) if w}
        rstop |= {w for g in (m.get('city'), m.get('province')) for w in re.split(r"[^a-z0-9]+", (g or '').lower()) if w}
        self.kw_tokens = []
        # keywords may be supplied separately (manifest 'targeted_keywords', set by classify.py from
        # {client}_keywords.json) OR embedded in the uploaded Service JSON ('keywords'/'targeted_keywords')
        # so ONE JSON can carry team + hours + services + keywords and all of it is utilized.
        for kw in (m.get('targeted_keywords') or svc.get('keywords') or svc.get('targeted_keywords') or []):
            toks = {w for w in re.split(r"[^a-z0-9]+", str(kw).lower()) if w and w not in rstop and not w.isdigit()}
            if toks:
                self.kw_tokens.append(toks)
        # PROTECTED SET (owner rule 2026-07-07): terms the business actively targets as
        # keywords can never be auto-killed — an IRRELEVANT verdict flows into negative
        # lists and would strangle the client's own keyword (found live on a client
        # run: '[docbraces calgary]' and '[how much is braces in calgary]' are deliberately
        # targeted, engine killed both). Kills on an EXACT targeted match become
        # G5-TARGET-CONFLICT review. Protection covers the KEYWORD STRING itself, never
        # the queries it attracted.
        self.protected = set()
        for kw in (m.get('targeted_keywords') or svc.get('keywords') or svc.get('targeted_keywords') or []):
            k = re.sub(r'^[\[\"\']+|[\]\"\']+$', '', str(kw).strip().lower()).strip()
            k = re.sub(r'\s+', ' ', k)
            if k:
                self.protected.add(k)
        # VERTICAL VOCABULARY (config-driven detection): the vertical is defined by what's uploaded —
        # offered services + specialty/niche keys + targeted keywords. The hardcoded DENTAL detector
        # is kept ONLY as the dental seed (vertical == 'dental'); any other vertical runs on this vocab.
        self.is_dental = (self.vertical == 'dental')
        vocab = set()
        for s in (svc.get('services_offered') or []):
            vocab |= {w for w in re.split(r"[^a-z0-9]+", str(s).lower()) if w}
        vocab |= set(self.specialties_offered) | set(self.niches_offered)
        for toks in self.kw_tokens:
            vocab |= toks
        # Vertical head-nouns are ALWAYS in-vocab: the vertical name's own tokens plus an optional
        # manifest 'vertical_terms' list. Without this, a keyword-less non-dental client whose scraped
        # service names never contain the industry noun ('pharmacy') G1-kills its own head term
        # (found live on the Maplecrest run: bare 'pharmacy' -> off-vertical; owner rule 2026-07-22).
        vocab |= {w for w in re.split(r"[^a-z0-9]+", str(self.vertical).lower()) if w}
        for vt in (m.get('vertical_terms') or []):
            vocab |= {w for w in re.split(r"[^a-z0-9]+", str(vt).lower()) if w}
        # 2026-10-08 (client D): a targeted keyword like 'dental medical clinic' put 'medical' into
        # vocab, so OFF_VERTICAL_HEAD terms gained 'vertical context' and the brand-hijack guard stopped firing
        # ('<brand> medical clinic' -> own-brand RELEVANT). Dental clients get vertical context from the DENTAL
        # regex, so off-vertical head nouns never belong in their vocab. Non-dental verticals are untouched
        # (their own head noun — physio, pharmacy, psychology — IS in OFF_VERTICAL_HEAD).
        self.vocab = {w for w in vocab if len(w) > 1 and not w.isdigit() and w not in RESONANCE_STOP
                      and not (self.is_dental and OFF_VERTICAL_HEAD.fullmatch(w))}
        self.svc_words = {w for s_ in (svc.get('services_offered') or []) for w in re.split(r"[^a-z0-9]+", unicodedata.normalize('NFKD', str(s_).lower()).encode('ascii', 'ignore').decode()) if len(w) > 3}
        # 2026-08-27 (therapy client): vocab is token-exact, so 'psychologists waterloo' / 'counsellors waterloo'
        # were G1-killed while 'psychologist'/'counsellor' passed. Add simple plural/singular variants.
        self.vocab |= {w + 's' for w in self.vocab} | {w[:-1] for w in self.vocab if w.endswith('s') and len(w) > 4}
        self.vocab -= RESONANCE_STOP
        # 2026-08-27 (therapy client): the client's OWN city/province tokens ride in on targeted keywords
        # ('therapy waterloo') and made '<anything> waterloo' read as an offered service. Geo is never vocab.
        # (Calgary clients were shielded only because 'calgary' is hard-coded in GENERIC_TOKENS.)
        self.vocab -= {w for g in (m.get('city'), m.get('province')) for w in re.split(r"[^a-z0-9]+", (g or '').lower()) if w}
        # 2026-09-29 (medspa client, medspa + orthodontics): RESONANCE_STOP holds 'dental'/'dentist' (a 1-token keyword
        # must not resonate with every term), but stripping them from VOCAB G1-killed 'dentist dieppe' / 'dental clinic'
        # for a non-dental client whose manifest lists them as vertical_terms. Vertical head nouns are always vocab.
        # 2026-10-02 (owner, eval harness): OPT-IN per manifest — applied to every non-dental client it re-added
        # 'home'/'clinic' and regressed Harbourview ('homes for sale shediac' -> RELEVANT) and Tidewater ('walk in clinic').
        if not self.is_dental and m.get('vertical_terms_beat_stoplist'):
            self.vocab |= {w for vt in (m.get('vertical_terms') or []) for w in re.split(r"[^a-z0-9]+", str(vt).lower())
                           if len(w) > 1 and not w.isdigit()}
        # 2026-09-28 (harbourview review pass): non-dental analog of has_fuzzy_dental. Misspellings of the
        # vertical's CORE nouns ('apartmentd', 'appartment') count as vocab so a typo'd generic phrase is a
        # service term, not a name suspect. Restricted to >=6-char tokens + 3-char prefix + bounded Damerau,
        # because a loose matcher read 'ksquared rentals' / 'harlow properties' / 'quest apartments' as generic.
        # 2026-12-04 VERTICAL PACK (classifier/verticals/<vertical>.json, non-dental): the pack teaches the engine the
        # industry — core_terms (head words + common misspellings) are always vocabulary; a pack TOPIC (concern / method /
        # title) is vocabulary only when the client's services JSON mentions it, otherwise it is 'not in the JSON' (owner
        # rule Dec 4 2026: not in the JSON = irrelevant). person_titles / name_context / credential_tokens feed name
        # detection, so 'alison smith psychologist' or 'southern oak wellness' is a NAME (review), never off-vertical.
        _vc = {} if self.is_dental else (load_vertical_config(self.vertical) or {})
        self.vcfg = _vc
        self.languages_offered = [str(x) for x in (svc.get('languages_offered') or [])]
        self.pay_blob = ' | '.join(str(x) for fld in ('payment_options', 'programs_accepted') for x in (svc.get(fld) or [])).lower()
        self.self_pay = bool(re.search(r"\b(self.?pay|private.?pay|out.of.pocket|cash)\b", self.pay_blob))
        self.sliding_scale = 'sliding scale' in self.pay_blob
        self.pay_words = set(re.split(r"[^a-z0-9]+", self.pay_blob)) - {''}   # the client's own payment wording is never name evidence
        self.vocab |= {w for ct in (_vc.get('core_terms') or []) for w in re.split(r"[^a-z0-9]+", str(ct).lower())
                       if len(w) > 1 and not w.isdigit()} - RESONANCE_STOP
        self.person_titles = set(_vc.get('person_titles') or [])
        self.name_context = set(_vc.get('name_context') or [])
        self.credential_tokens = set(_vc.get('credential_tokens') or [])
        self.name_stop = set(_vc.get('name_stop') or [])
        self.practice_nouns = set(_vc.get('practice_nouns') or [])
        self.topics_unlisted, self.topics_listed = {}, []
        if self.has_svc and _vc.get('topics'):
            _blob = svc_offer_blob(svc)
            for _k, _syn in _vc['topics'].items():
                _rx = topic_rx(_k, _syn)
                if _rx.search(_blob):
                    self.vocab |= topic_literals(_k, _syn) - RESONANCE_STOP
                    self.topics_listed.append(_rx)   # stems too: 'depressed', 'traumatized', 'cptsd' read as the offered topic
                else:
                    self.topics_unlisted[_k] = _rx
        for _b in (_vc.get('known_brands') or []):   # pack-level platforms / directories (Psychology Today, BetterHelp ...)
            try:
                self.known_brands.append({'name': _b['name'], 're': re.compile(_b['pattern'], re.I), 'disp': _b.get('disposition', 'review')})
            except (KeyError, re.error):
                pass
        self.fuzzy_core = [] if self.is_dental else (_vc.get('fuzzy_core') or [])
        # 2026-09-28 (tidewaterphysio): non-dental analog of is_dental_compound. A token that fuses a vertical core root
        # ('physio', 'massag') with >=2 more letters and is neither vocab nor an English word ('physiofirst',
        # 'massageaddict', 'physiocare') is a glued BUSINESS NAME -> G3-NAME review, never off-vertical IRRELEVANT
        # (owner: a service term is never irrelevant). Roots come from classifier/verticals/<vertical>.json glued_roots.
        self.glued_roots = [] if self.is_dental else (_vc.get('glued_roots') or [])
        # 2026-08-27: CONFIG-DRIVEN not-offered specialties/niches for NON-dental verticals. The TITLE/PROCEDURE/
        # SILENT clusters are dental-keyed, so a therapy client's specialties_offered {'psychiatrist': false,
        # 'child_therapy': false} was never enforced. Each false key becomes a stemmed phrase regex.
        self.not_offered_rx = []
        if not self.is_dental:
            for _k, _v in list(self.specialties_offered.items()) + list(self.niches_offered.items()):
                if _v or _k.startswith('_'):
                    continue
                _toks = [x for x in re.split(r'[^a-z0-9]+', _k) if x and x not in ('or', 'and', 'the', 'of')]
                if _toks:
                    self.not_offered_rx.append(re.compile(r"\b" + r"\s+".join(
                        (re.escape(x[:-1]) if x.endswith('y') and len(x) > 4 else re.escape(x)) + r"\w*" for x in _toks), re.I))

    def match_competitor(self, t):
        words = set(re.split(r"[^a-z0-9]+", t))
        best = None
        for c in self.competitors:
            toks = c['tokens']
            # Skip empty or common-word-only token sets (defense in depth): all() of [] is True, which would
            # otherwise match EVERY term, and a lone common word ('double','east') over-matches the same way.
            if not toks or not any(tok not in BRAND_COMMON for tok in toks):
                continue
            if all(tok in words for tok in toks):
                if best is None or c['distance'] < best['distance']:
                    best = c
        return best

    def match_bank(self, t):
        words = set(re.split(r"[^a-z0-9]+", t))
        for b in self.bank_brands:
            toks = b['tokens']
            if not toks:
                continue
            # Skip a bank brand whose tokens are ALL common/geo words ("One Dental" -> ['one']): it would
            # subset-match every term containing that everyday word. Neutralises stale bad entries already
            # in the bank without needing a file migration (owner rule 2026-06-20).
            if not any(tok not in BRAND_COMMON for tok in toks):
                continue
            # 2026-10-03 (client G): a banked name whose tokens are only the CLIENT'S OWN geo
            # ('Riverview Dentistry' -> ['riverview'], 'Shediac Dental Clinic' -> ['shediac'], 'Family Dental
            # Moncton' -> ['family','moncton']) is not distinctive here: it G3-NAME-matched every plain
            # '<town> dentist' search. Same rule as competitor tokens (client geo is never distinctive).
            if all(tok in BRAND_COMMON or tok in self._client_geo_toks or self.in_area.search(tok) for tok in toks):
                continue
            if all(tok in words for tok in toks):
                return b
        return None

    def resonates(self, t):
        """True if the term contains ALL distinctive tokens of any targeted keyword."""
        words = set(re.split(r"[^a-z0-9]+", t))
        return any(toks <= words for toks in self.kw_tokens)

    def _fuzzy_vocab_tokens(self, t):
        """Tokens of t that are misspellings of a vertical core noun (non-dental only; see __init__ note)."""
        if not self.fuzzy_core:
            return set()
        out = set()
        for w in re.split(r"[^a-z0-9]+", t):
            if len(w) < 6 or w in self.vocab:
                continue
            for h in self.fuzzy_core:
                if w[:3] != h[:3]:
                    continue
                thr = 1 if max(len(w), len(h)) <= 7 else 2
                if _damerau(w, h, thr) <= thr:
                    out.add(w)
                    break
        return out

    def _in_vocab(self, t):
        """True if the term contains any vertical-vocabulary word (config-driven service detection)."""
        return (bool(self.vocab & set(re.split(r"[^a-z0-9]+", t))) or bool(self._fuzzy_vocab_tokens(t))
                or any(rx.search(t) for rx in getattr(self, 'topics_listed', ())))

    def _has_vertical_context(self, t):
        """The term itself carries a vertical word (dental vocab for dental, config vocab otherwise)."""
        return bool(self.is_dental and DENTAL.search(t)) or self._in_vocab(t)

    def _brand_hijack(self, t):
        """Owner rule 2026-08-11 (client A): brand token + off-vertical head noun and NO
        vertical context -> the searcher wants a DIFFERENT business sharing the client's (usually
        geo) name ('kestrel medical clinic'), not the client. Falls to the name gates (review).
        2026-08-12: ALSO hijacked when every brand hit is followed by a street-type word — the
        brand token is an ADDRESS ('montgomery dental centre KESTREL AVENUE nw'), not the name."""
        if bool(OFF_VERTICAL_HEAD.search(t)) and not self._has_vertical_context(t):
            return True
        hits = list(self.brand.finditer(t))
        return bool(hits) and all(STREET_SUFFIX.match(t[h.end():]) for h in hits)

    def _entity_off_vertical(self, name):
        """A RESOLVED business name that is explicitly another trade (medical clinic, school,
        physio, party shop...) with no vertical word of its own — that business's traffic."""
        n = (name or '').lower()
        if self.is_dental and DENTAL.search(n):
            return False
        if not self.is_dental and self._in_vocab(n):
            return False
        return bool(OFF_VERTICAL_BIZ.search(n))

    def _local_only(self, t):
        """True if t is a PURE local-location term within the client's own city/in-area (config-driven,
        not hardcoded): it matches an in-area location (incl. the bare city), and after removing in-area
        locations EVERY remaining token is a generic/geo stopword. A foreign service token ('sushi' in
        'sushi calgary') leaves a leftover -> False, so off-vertical/junk is NOT rescued (owner rule
        2026-06-18, option A). Drives the G4-CITY relevant floor for the client's own city."""
        if not self.in_area.search(t):
            return False
        stripped = self.in_area.sub(' ', t)
        # generic geo qualifiers (universal directions/stopwords) OR this client's OWN city/province
        # (self.weak_in) — so e.g. 'toronto ontario' works for an Ontario client, not just Alberta.
        return all(w in GEO_QUALIFIERS or w in self.weak_in
                   for w in re.split(r"[^a-z0-9]+", stripped.lower()) if w)

    def _niche_key(self, word):
        w = word.lower()
        if w.startswith('biolog'): return 'biological'
        if w.startswith('naturopath'): return 'naturopathic'
        if w.startswith('homeopath'): return 'homeopathic'
        if w.startswith('ayurved'): return 'ayurvedic'
        if 'mercury' in w: return 'mercury_free'
        if 'amalgam' in w: return 'amalgam_free'
        return re.sub(r'[^a-z]', '', w)  # holistic, ozone, myofunctional

    def hours_unmet(self, t):
        """Return a label if the term demands an availability the practice lacks, else None."""
        h = self.hours
        if not h: return None
        # 2026-08-14: an after-hours line (on-call dentist) satisfies '24 hour' demand — the
        # searcher can reach a real dentist outside regular hours. Not the same as being open
        # 24/7, but for the purpose of the emergency-24h buyer it's the same job-to-be-done.
        if HOURS_24.search(t) and not self.has_after_hours:
            return '24-hour'
        if re.search(r"\bsunday\b", t) and h.get('open_sunday') is False: return 'closed Sunday'
        if re.search(r"\bsaturday\b", t) and h.get('open_saturday') is False: return 'closed Saturday'
        if re.search(r"\bweekend\b", t) and not (h.get('open_saturday') or h.get('open_sunday')): return 'closed weekends'
        return None

    def weekend_open_match(self, t):
        """Positive mirror of hours_unmet: the term references a weekend day the practice IS open
        (saturday/sunday/weekend) -> that availability is exactly the buyer's demand, so RELEVANT.
        Returns a label, else None. 24/7 demand is killed earlier by G0-247, so it never lands here."""
        h = self.hours
        if not h: return None
        tl = t.lower()
        if re.search(r"\bsaturday\b", tl) and h.get('open_saturday'): return 'open Saturday'
        if re.search(r"\bsunday\b", tl) and h.get('open_sunday'): return 'open Sunday'
        if re.search(r"\bweekend\b", tl) and (h.get('open_saturday') or h.get('open_sunday')): return 'open weekend'
        return None

    def _brand_candidate(self, t):
        """A clinic-suffix (smiles/dental/clinic/...) preceded by a community/proper word is most
        likely a BUSINESS NAME ('martindale smiles', 'temple square dental') — the geo word is part
        of the brand, not a location filter. Returns the brand phrase, else None. Excludes service
        modifiers ('cosmetic dentistry') and leading-suffix service terms ('dental implants')."""
        m = re.search(r"\b(smiles?|dental|dentistry|clinic|orthodontics?|denturist|care|centre|center)\b", t)
        if not m:
            return None
        pre = [w for w in re.split(r"[^a-z0-9]+", t[:m.start()]) if w][-3:]
        if not pre:
            return None
        def brandish(w):
            if w.isdigit() or SERVICE_WORD.match(w) or w in GENERIC_TOKENS or w in self.weak_in:
                return False
            if self.out_area.search(w) or self.in_area.search(w):
                return True                      # a specific community (weak city already excluded)
            # owner rule A (2026-06-20): otherwise it must be a proper-noun-ish word (NOT a common English
            # word) — 'service'/'canada'/'full'/'one' are common words, NOT a brand ('martindale' is).
            return _is_namelike(w)
        if any(brandish(w) for w in pre):
            return ' '.join(pre + [m.group(1)])
        return None

    def _is_bare_service_query(self, term):
        """True if the term is a bare service+geo query with NO distinctive brand tokens AND at
        least one DISTINCTIVE service word (not just generic 'dental'/'dentist'/'dentistry'/
        'smile'). Guards against Places API spuriously matching a bare service query to some
        random specific business ('oral surgery calgary' -> South Calgary Oral Surgery), which
        mis-triggers G4-COMP-LEAK.

        Two conditions must BOTH hold:
          (a) NO word in the term survives every whitelist (service/geo/stopword/modifier)
              as distinctive -> nothing looks brand-token-like
          (b) The term contains a distinctive service word: an explicit `services_offered` entry
              or a specific procedure/product noun (invisalign, braces, extraction, sedation,
              surgery, whitening, veneer, ...). Bare 'dental'/'dentist'/'smile' does NOT count —
              those are the SAME generic words that appear in most competitor names ('east
              village dental', 'welcome smile'), so they can't disambiguate a service query from
              a specific business."""
        distinctive_service_hit = False
        for w in re.split(r"[^a-z0-9]+", term.lower()):
            if len(w) < 3 or w.isdigit():
                continue
            in_vocab = w in self.vocab
            # Track: did the term include a NON-GENERIC service word from services_offered?
            if in_vocab and w not in {'dental', 'dentist', 'dentists', 'dentistry',
                                       'smile', 'smiles', 'clinic', 'clinics', 'centre',
                                       'center', 'care', 'wellness', 'family', 'general'}:
                distinctive_service_hit = True
            if in_vocab or w in SERVICE_CAT or w in GENERIC_TOKENS \
                    or w in RESONANCE_STOP or w in GEO_QUALIFIERS or w in BRAND_COMMON \
                    or w in self.weak_in:
                continue
            if self.in_area.search(w) or self.out_area.search(w):
                continue
            if self.city and w == self.city.lower():
                continue
            if self.is_dental and DENTAL.match(w):
                # Same generic-vs-distinctive split applied to the built-in DENTAL vocab.
                if w not in {'dental', 'dentist', 'dentists', 'dentistry', 'smile', 'smiles', 'oral'}:
                    distinctive_service_hit = True
                continue
            return False   # a word survived every whitelist = a distinctive/brand token
        return distinctive_service_hit

    def _enrich_location(self, res, raw, places_lookup):
        """OWNER RULE v4.0 (2026-06-14), AMENDED 2026-06-28: location resolves the term via Places for
        RELEVANT + NEEDS REVIEW terms (never IRRELEVANT) and attaches the distance + explanation to the
        result's own Location field. It is verdict-deciding ONLY in one direction: a term the text gates
        called RELEVANT that Places confidently resolves to a real clinic BEYOND the radius is an
        out-of-area entity/competitor (e.g. 'river dental' -> Bow River Dental Centre 23km), NOT a local
        prospect -> downgrade RELEVANT to NEEDS REVIEW (G4-COMP-LEAK). Own-brand/staff (G3-*) and 'near
        me' (G0) are exempt; within-radius resolutions stay RELEVANT. It never flips anything UP, and the
        distance is attached either way for the human reviewer."""
        if res['verdict'] not in ('RELEVANT', 'NEEDS REVIEW') or not places_lookup:
            return res
        if res['gate'] in ('G0-NEARME', 'G0-EMERGENCY', 'G0-WEEKEND'):   # master-override relevants: not a business entity, never downgraded
            return res
        hit = places_lookup(raw)
        if hit:
            d = hit['distance']
            # multi-circle targeting (owner rule 2026-08-15, client C): classify.places_lookup
            # attaches 'within' (inside ANY targeting circle) + 'near' (nearest circle label) when the
            # manifest carries geo_targeting.circles; single-radius manifests keep the legacy band.
            within = hit['within'] if 'within' in hit else d <= self.radius
            if 'near' in hit:
                band = f"within targeting ({hit['near']})" if within else f"beyond targeting (nearest: {hit['near']})"
            else:
                band = f"within {self.radius}km" if within else f"beyond {self.radius}km"
            res['distance'] = f"{d:.2f}"
            res['location'] = f"{hit['name']} — {d:.2f}km from target ({band})"
            if hit.get('src') == 'osm':   # 2026-11-23: resolved by the OpenStreetMap fallback, not Google Places
                res['location'] += ' [OpenStreetMap]'
            elif hit.get('src') == 'google-cache':   # name-matched to a business Google returned for another term
                res['location'] += ' [saved Google result]'
            # off-vertical entity downgrade (owner rule 2026-08-11, client A): a confident hit
            # on a business that is explicitly NOT the vertical (medical clinic, school, physio...)
            # means the searcher wants THAT business — distance is irrelevant, demote to review.
            # G3-STAFF is exempt (people, not businesses); G3-BRAND keeps its verdict only when the
            # TERM carries vertical context ('kestrel dental' yes, bare 'kestrel clinic' no).
            if (res['verdict'] == 'RELEVANT' and self._entity_off_vertical(hit['name'])
                    and res['gate'] != 'G3-STAFF'
                    and not (res['gate'].startswith('G3-') and self._has_vertical_context(raw.lower()))):
                res['verdict'] = 'NEEDS REVIEW'
                res['gate'] = 'G4-OFFVERT'
                res['confidence'] = 80
                res['reasoning'] = (f"G4-OFFVERT — term resolves to '{hit['name']}' ({d:.2f}km), an "
                                    f"off-vertical business; their traffic, not a prospect -> review")
                return res
            # out-of-area entity downgrade: a RELEVANT generic-local term that resolves to a real clinic
            # beyond the radius is an out-of-area competitor, not a local prospect. Own brand/staff (G3-*)
            # are the client's own business -> never downgraded.
            # 2026-08-14 BARE-SERVICE GUARD: skip the downgrade when the term has NO distinctive brand
            # token — it's a bare service query with local geo ("oral surgery calgary", "braces near me"),
            # and Places arbitrarily picking one out-of-radius clinic as its "match" is spurious. Real
            # branded competitor searches ("east village dental", "keystone endodontics calgary")
            # contain distinctive words and still downgrade.
            if res['verdict'] == 'RELEVANT' and not within and not res['gate'].startswith('G3-') \
                    and not self._is_bare_service_query(raw):
                res['verdict'] = 'NEEDS REVIEW'
                res['gate'] = 'G4-COMP-LEAK'
                res['confidence'] = 80
                res['reasoning'] = (f"G4-COMP-LEAK — term resolves to '{hit['name']}' {d:.2f}km away "
                                    f"({band}); out-of-area entity/competitor -> review")
        elif hit is False:  # sentinel from cache-only runs: the term was never sent to Places at all
            res['location'] = 'not looked up (cache-only run)'
        else:
            res['location'] = 'no confident business match'
            # SMILE-VAGUE kill (owner rule 2026-08-11, client A): the smile-name gate parks a
            # bare-'smile' phrase in review on the HYPOTHESIS that it's a clinic brand of common
            # words. A real Places miss disproves that hypothesis — no business, no other dental
            # word, no intent -> IRRELEVANT ('smile now', 'your smile', 'the best smile'). Resolved
            # names keep the name-never-irrelevant rule; not-looked-up terms stay in review.
            if res['gate'] == 'G3-NAME' and res['qualifier'] == 'smile-name':
                res['verdict'] = 'IRRELEVANT'
                res['gate'] = 'G1-SMILE-VAGUE'
                res['confidence'] = 88
                res['reasoning'] = ("G1-SMILE-VAGUE — bare 'smile' phrase, Places finds no such business; "
                                    "not a name, not a service, no intent -> irrelevant")
        return res

    def classify(self, term, places_lookup=None):
        """Text verdict first (no location), then attach location for RELEVANT/NEEDS REVIEW."""
        res = self._classify_text(term)
        res = self._enrich_location(res, term.strip(), places_lookup)
        # Targeted-keyword floor (owner rule 2026-07-07): never auto-kill a term the
        # business bids on — surface the disagreement instead so a human decides.
        if res['verdict'] == 'IRRELEVANT':
            key = re.sub(r'\s+', ' ', str(term).strip().lower())
            if key in self.protected:
                return R('NEEDS REVIEW', 'G5-TARGET-CONFLICT', res['gate'], 70,
                         f"G5-TARGET-CONFLICT — business TARGETS this exact keyword, but the engine would kill it: {res['reasoning']}",
                         res.get('distance', ''), res.get('location', ''))
        return res

    def _staff_match(self, t):
        """Roster hit that really is OUR person. A lone Service-JSON team token (e.g. the first
        name 'kevin') adjacent to an unrecognized name-like word means a DIFFERENT person
        ('dr kevin marchetti') -> None; the term falls through to the name guard (G3-NAME review).
        Manifest roster_regex hits (owner-authored surnames/full names) are always trusted."""
        mr = self.roster.search(t)
        if not mr:
            return None
        tok = mr.group(0).lower()
        if tok not in self.team_toks:
            return mr
        words = re.findall(r"[a-z]+", t)
        if tok not in words:
            return mr
        i = words.index(tok)
        for j in (i - 1, i + 1):
            if 0 <= j < len(words):
                w = words[j]
                known = (len(w) < 3 or w in self.team_toks or w in _TITLE_STOP or w in GENERIC_TOKENS
                         or w in SERVICE_CAT or w in RESONANCE_STOP or w in self.vocab
                         or DENTAL.search(w) or self.in_area.search(w) or self.out_area.search(w))
                if not known:
                    return None  # '<team first name> <unknown surname>' = someone else
        return mr

    @property
    def g2_kills(self):
        """G2 kill patterns. NON-dental: a kill word that is the client's own product/service vocabulary is not a kill
        ('filter' for a vacuum store, 2026-09-30 vacuumdepot: 'filter queen', 'dyson v11 filter' were G2-MEDIA).
        Dental keeps the raw list ('invisalign filter' stays an AR-filter kill)."""
        if self.is_dental:
            return G2_KILLS
        if getattr(self, '_g2_vs', None) is None:
            voc = self.vocab
            eng = self
            class _VocabSafe:
                def __init__(self, rx, code=None): self.rx = rx; self.code = code
                def search(self, t):
                    # 2026-12-04 JSON-aware kills: a self-pay practice WANTS 'therapy no insurance'; a practice whose JSON
                    # lists a sliding scale offers it. The kill word alone is not evidence against the client's own offer.
                    if self.code == 'G2-INSURANCE' and eng.self_pay and NO_INSURANCE.search(t):
                        return None
                    return next((m for m in self.rx.finditer(t) if m.group(0).lower().strip() not in voc
                                 and not (self.code == 'G2-FREE' and eng.sliding_scale and m.group(0).lower().strip() == 'sliding scale')), None)
            self._g2_vs = [(c, _VocabSafe(rx, c)) for c, rx in G2_KILLS]
        return self._g2_vs

    def _is_vertical_compound(self, w):
        if not self.glued_roots or len(w) < 7 or w in self.vocab or w in ENGLISH_WORDS:
            return False
        return any(r in w and len(w) - len(r) >= 2 for r in self.glued_roots)

    def _name_suspect(self, t):
        """Owner rule: a PERSON/PRACTICE name is never IRRELEVANT -> route to G3-NAME (review).
        Returns the suspect string if 't' looks like a name, else None. Signals:
          (a) 'dr/doctor <name>' honorific (the name word must not be a junk/service word), or
          (b) odd proper-noun token(s) alongside a dental-context word (the existing G3-NAME heuristic).
        Junk-category words (religion/jobs/free/question/media/...) are NOT name tokens, so
        'christian dentist' and 'dental assistant jobs' stay killable."""
        def _killword(w):
            if re.search(r"\bfree\b", w) or WH_ANY.search(w) or QUESTION.search(w):
                return True
            if SILENT.search(w) or ANIMAL.search(w):
                return True
            return any(rx.search(w) for _, rx in G2_KILLS) or any(rx.search(w) for _, rx in G2_REVIEW)
        words = [w for w in re.split(r"[^a-z0-9']+", t) if w]
        fz = self._fuzzy_vocab_tokens(t) if not self.is_dental else set()
        geo_words = set()
        for rx in (self.in_area, self.out_area):
            for mm in rx.finditer(t):
                geo_words.update(re.split(r"[^a-z0-9]+", mm.group(0)))
        odd = [w for w in words if not w.isdigit() and not SERVICE_WORD.match(w) and not SILENT.search(w)
               and w not in geo_words and not self.in_area.search(w) and not self.out_area.search(w)
               and w not in GENERIC_TOKENS and w not in BRAND_WEAK_GEO and not _killword(w)
               and not (not self.is_dental and w in getattr(self, 'name_stop', ()))   # 2026-12-04 pack modifiers ('olds', 'child', 'affordable') are never name evidence
               and not (not self.is_dental and (w in self.vocab or w in fz or any(rx.fullmatch(w) for rx in self.topics_listed)))
               and not (self.is_dental and w in self.svc_words)]   # 2026-10-03: a word from the client's own services JSON is never name evidence ('blanchiment', 'appareil' for bilingual NB)   # 2026-08-27: config vocab = service words, never name evidence (non-dental); 2026-09-28: + fuzzy core nouns
        # Honorific signal: dr/doctor AND the social titles (mr/mrs/ms/miss/mx/prof). The token
        # after the title must not be a junk/service word ("ms venhorst" = name, "dr free" = junk).
        m = re.search(r"\b(?:dr|doctor|mr|mrs|ms|miss|mx|prof|professor)\.? ([a-z]+)\b", t)
        has_hon = bool(m) and not _killword(m.group(1)) and not SERVICE_WORD.match(m.group(1))
        has_ctx = bool(re.search(r"\b(dental|dentist\w*|dentistry|clinic|orthodontics?|smiles?)\b", t))
        if not self.is_dental:   # 2026-08-27: for config-driven verticals the vocab head noun IS the context ('meadowlark counselling')
            has_ctx = has_ctx or bool(self.vocab & set(words)) or bool(fz)
        # OPTION A (owner rule 2026-06-20): a NAME needs REAL evidence, not just a word the dental vocab
        # doesn't know. 'namelike' = an odd token that is a proper-noun-ish word (NOT in the English
        # dictionary). Everyday words (service, canada, full, one, express, love, royal) are NOT name
        # evidence, so a dental phrase built only from them is a generic service query, not a clinic name.
        # KNOWN competitors/brand/staff are matched UPSTREAM, so this only un-flags UNKNOWN common-word names.
        namelike = [w for w in odd if _is_namelike(w)]
        # 2026-12-04 PACK NAME RULES (non-dental verticals with a pack): dictionary-word names carry no 'namelike' token
        # ('alison smith psychologist', 'southern oak wellness', 'amy flowers lpc') and were killed as off-vertical.
        if not self.is_dental and (self.person_titles or self.name_context):
            wset = set(words)
            free = [w for w in odd if w not in self.person_titles and w not in self.name_context
                    and w not in self.name_stop and w not in self.credential_tokens and w not in self.practice_nouns and w not in self.pay_words and len(w) > 1
                    and not any(rx.fullmatch(w) for rx in self.topics_unlisted.values())]
            unl = any(rx.search(t) for rx in self.topics_unlisted.values())
            svc_free = [w for w in free if SERVICE_WORD.match(w)]
            # single out-of-area 'place' words that are really a surname ('crystal JOHNSON therapist')
            geo_out1 = {w for w in words if w in geo_words and self.out_area.fullmatch(w) and not self.in_area.search(w)}
            # (N1) '<first> <last> <title>': 1-3 name words then a person title as the LAST word
            pre = words[:-1]
            if words and words[-1] in self.person_titles and 2 <= len(pre) <= 3 and free and not svc_free \
                    and all(w in free or w in geo_out1 for w in pre):
                return ' '.join(pre[:3])
            # (N3) a licence suffix (lpc, lcsw, psyd ...) with two or more free words
            if (wset & self.credential_tokens) and len(free) >= 2 and not svc_free:
                return ' '.join(free[:3])
            # (N2) practice word (psychiatry, wellness, llc, center ...) + a free word; with a not-in-JSON topic word in the
            # term it needs a real proper-noun word ('lanier family psychiatry'), so 'care psychiatry' stays killable
            if (wset & self.name_context) and free and not svc_free and (not unl or any(_is_namelike(w) for w in free)):
                return ' '.join(free[:3])
            # (N4) '<two or more free words> <practice noun>' as the last word ('mountain air psychology', 'still waters counseling')
            if words and words[-1] in self.practice_nouns and len(pre) >= 2 and len(free) == len(pre) and not svc_free:
                return ' '.join(free[:3])
            # (N5) 1-3 free words + an in-area place and nothing else ('high focus johns creek', 'lifestance lawrenceville'):
            # a named business in the targeting area, never an off-vertical kill
            if self.in_area.search(t) and 1 <= len(free) <= 3 and not svc_free and len(free) == len(odd) \
                    and not any(w in self.vocab for w in words) and not unl and any(_is_namelike(w) or w in FIRST_NAMES for w in free):
                return ' '.join(free[:3])
            # (N6) bare '<first name> <surname>' built from dictionary words ('tiffany derrick', 'kathy malcolm hall')
            if 2 <= len(words) <= 3 and len(odd) == len(words) and all(w.isalpha() for w in words) and words[0] in FIRST_NAMES \
                    and not any(SERVICE_WORD.match(w) for w in words) and not unl:
                return ' '.join(words[:3])
        # (a) honorific 'dr/mr <name>' -> person name (even when the surname is a dictionary word: 'dr patel')
        if has_hon:
            return ' '.join((odd or [m.group(1)])[:3])
        # (b) a proper-noun-ish token alongside dental context -> clinic/practice name ('meadowlark dental')
        if namelike and has_ctx:
            return ' '.join(namelike[:3])
        # compound BRAND token ("dentalife", "smilesdental") -> business name, not generic service
        compound = next((w for w in words if is_dental_compound(w) or self._is_vertical_compound(w)), None)
        if compound:
            return compound
        # (c) BARE name: >=2 odd tokens with >=1 proper-noun-ish, and NO service/intent word anywhere
        # ("dirk halloway", "alina petrosk") -> review. A common-word-only pair ("mental health", "tax
        # filing") is NOT name evidence -> falls through to the off-vertical kill (owner rule A 2026-06-20).
        if len(odd) >= 2 and namelike and not any(SERVICE_WORD.match(w) for w in words):
            return ' '.join(odd[:3])
        return None

    def _classify_text(self, term):
        """TEXT-ONLY verdict (no location). OWNER RULE v4.0 three-bucket model:
          • IRRELEVANT  = off-vertical (animal/wrong-industry) OR non-buyer junk (kill words,
                          questions, 'free') OR a GENERIC out-of-area location (no entity).
          • RELEVANT    = own brand / own staff, an OFFERED service, or keyword RESONANCE.
          • NEEDS REVIEW = every other in-vertical entity — names, brand names, competitors,
                          known/national brands, not-offered specialties/niches, unmet hours,
                          insurance/compare. (Location is attached afterwards for distance.)
        Location NEVER decides the bucket here; it is annotation added by _enrich_location."""
        raw = term.strip()
        # ── TOP MASTER RULE (owner): the around-the-clock family (24/7, 24*7, 24 hour(s), 24 hrs, round the
        #    clock, all night, overnight) anywhere -> IRRELEVANT, overrides EVERY gate incl. emergency/near-me.
        #    2026-08-14 EXCEPTION: skip when the practice explicitly advertises after-hours coverage
        #    (hours.after_hours_line=true OR hours.is_24_hour=true) — those clients DO want the traffic.
        #    Brightwater Smiles has an on-call dentist for after-hours emergencies; killing "24 hour emergency
        #    dentist calgary" here throws away $92+ of legitimate emergency demand. Falls through to
        #    hours_unmet / emergency gates which return the correct verdict for this client. ──
        if (TWENTYFOUR_SEVEN.search(raw) or HOURS_24.search(raw)) and not self.has_after_hours:
            return R('IRRELEVANT', 'G0-247', 'around-the-clock', 98,
                     "G0-247 — around-the-clock demand (24/7 / 24-hour / overnight); practice is not 24/7; hard kill (owner master rule, overrides all)")
        # ── MASTER RULE (owner 2026-12-04, ALL verticals): a BUSINESS term + 'near me' -> RELEVANT, overriding every
        #    gate below. A business term = a word the vertical knows (dental vocabulary / services JSON / pack core
        #    terms), INCLUDING its misspellings (same fuzzy rescue the gates use). 'near me' on its own no longer
        #    rescues anything: a topic the services JSON does not mention + 'near me' is IRRELEVANT, and a term with
        #    no business term falls through to the normal gates ('sushi near me' -> off-vertical / name check). ──
        if NEAR_ME.search(raw):
            _nt = raw.lower()
            _nm_unl = next((k for k, rx in getattr(self, 'topics_unlisted', {}).items() if rx.search(_nt)), None)
            if _nm_unl and self.vcfg.get('unlisted_mixed_action') == 'irrelevant':
                return R('IRRELEVANT', 'G1-NOT-IN-JSON', _nm_unl, 94,
                         f"G1-NOT-IN-JSON — '{_nm_unl}' is not mentioned in the services JSON; not offered -> irrelevant; 'near me' does not rescue it (owner rule 2026-12-04)")
            if not _nm_unl and (self._has_vertical_context(_nt) or (self.is_dental and has_fuzzy_dental(_nt))):
                return R('RELEVANT', 'G0-NEARME', 'near me', 99,
                         "G0-NEARME — business term + 'near me'; local-intent buyer (owner master rule)")
        # ── MASTER RULE (owner): 'emergency' anywhere -> RELEVANT, overriding every kill/entity gate below. ──
        if EMERGENCY.search(raw):
            return R('RELEVANT', 'G0-EMERGENCY', 'emergency', 99,
                     "G0-EMERGENCY — 'emergency' anywhere; high-intent emergency demand (owner master rule, always relevant)")
        # ── MASTER RULE (owner): a weekend-day demand the practice IS open for (saturday/sunday/weekend
        #    when open that day) anywhere -> RELEVANT, overriding the kill/entity gates below. Positive
        #    mirror of G1-HOURS; 24/7 is killed earlier by G0-247 so this never resurrects a 24/7 term. ──
        wm = self.weekend_open_match(raw)
        if wm:
            return R('RELEVANT', 'G0-WEEKEND', wm, 99,
                     f"G0-WEEKEND — '{wm}' demand and practice is open then; availability match (owner master rule, always relevant)")
        if not raw:
            return R('IRRELEVANT', 'PARSE', 'empty', 50, 'PARSE — empty term')
        # ── LANGUAGE RULE: non-Latin script (a language other than English/French) -> IRRELEVANT. ──
        if _foreign_script(raw):
            _lang = offered_script(raw, getattr(self, 'languages_offered', None))
            if _lang:   # 2026-12-04: the services JSON lists this language -> never an off-language kill; a person reads it
                return R('NEEDS REVIEW', 'G0-LANG-OFFERED', _lang, 70,
                         f"G0-LANG-OFFERED — written in the script of {_lang}, a language the services JSON lists as offered; not killed, needs a reader")
            return R('IRRELEVANT', 'G0-LANG', 'non-latin script', 96,
                     'G0-LANG — non-English/French (non-Latin script); off-language -> irrelevant')
        t = raw.lower()
        t = re.sub(r"\b([a-z]+)'s\b", r"\1", t)  # normalize possessives: dentist's -> dentist
        t = re.sub(r"\bcheck[\s-]?ups?\b", "checkup", t)  # 'check up'/'check-up' -> checkup (one service token, not a name)

        # ── MANDATORY TEAM CHECK (owner rule): a team-member name is OWN STAFF -> RELEVANT,
        #    with or without 'dr' and with or without a service word. Checked before EVERY gate.
        mr0 = self._staff_match(t)
        if mr0:
            return R('RELEVANT', 'G3-STAFF', mr0.group(0), 96, f"G3-STAFF — '{mr0.group(0)}' on team roster; branded staff search")
        # ── OWN BRAND (owner rule 2026-07-18): the practice's own name anywhere -> RELEVANT, ahead of
        #    every kill gate ('sana reviews' is a warm prospect vetting US, not junk — name is never
        #    irrelevant). Exception: hiring intent stays an applicant, not a patient -> review.
        if self.brand.search(t) and not self._brand_hijack(t):
            if JOBS_RX.search(t):
                return R('NEEDS REVIEW', 'G3-BRAND', 'own brand + hiring', 90,
                         'G3-BRAND — own practice name with hiring/career intent -> review (applicant, not patient)')
            return R('RELEVANT', 'G3-BRAND', 'own brand', 99, 'G3-BRAND — own practice name; branded search')
        # ── AUTO-BODY 'dent' guard (owner 2026-08-11): DENTAL's bare 'dent' form makes car-dent
        #    repair read as dentistry ('dent repair calgary' -> Dent Clinic Plus, an auto shop).
        #    Only fires when 'dent'/'dents' is the SOLE dental evidence in the term.
        if self.is_dental and re.search(r"\bdents?\b", t) and AUTO_BODY.search(t) \
                and not DENTAL.search(re.sub(r"\bdents?\b", ' ', t)):
            return R('IRRELEVANT', 'G1-AUTOBODY', 'car dent repair', 92,
                     "G1-AUTOBODY — 'dent' + auto-body context (repair/car); paintless dent repair, not dentistry")
        # NAME GUARD (owner rule): a person/practice NAME is never IRRELEVANT. Detected once here so the
        #    off-vertical (G1-SERVICE) auto-kill skips it -> it reaches G3-NAME (review). The STRONG signal
        #    ('dr/doctor <name>') additionally lets it skip the GATE-2 junk kills (name wins over junk).
        is_name = bool(self._name_suspect(t))
        is_name_strong = bool(re.search(r"\b(?:dr|doctor|mr|mrs|ms|miss|mx|prof|professor)\.? [a-z]", t)) and is_name

        # ── GATE 1: vertical fit (the ONLY off-vertical auto-kill) ──
        if ANIMAL.search(t):
            return R('IRRELEVANT', 'G1-AUDIENCE', 'animal', 99, 'G1-AUDIENCE — veterinary/animal; wrong recipient (off-vertical)')
        comp_early = self.match_competitor(t)  # entity match counts as in-vertical signal
        brand_early = any(b['re'].search(t) for b in self.known_brands)
        bank_early = self.match_bank(t)

        # ── CDCP / government dental-plan gate (owner rule 2026-06-16, "split by intent") ──
        # Someone searching for a CDCP-accepting dentist is a real patient -> RELEVANT when this
        # client accepts CDCP (manifest services.accepts); geo still decides in/out of area.
        # Pure program research / eligibility / admin ("cdcp apply online", "cdcp login",
        # "does cdcp cover X", the bare plan name) -> IRRELEVANT ("no CDCP eligibility intent").
        # This gate ALSO stops 'cdcp' being misread as an unknown business NAME (the G3-NAME bug).
        # Own-brand / roster / competitor entities (handled elsewhere) keep their normal path.
        if CDCP.search(t) and not comp_early and not self.brand.search(t) and not self.roster.search(t):
            stripped = CDCP.sub(' ', t)   # remove the plan phrase; what's LEFT signals the intent
            stripped_dental = bool(self.is_dental and (DENTAL.search(stripped) or has_fuzzy_dental(stripped)))
            admin = CDCP_ADMIN.search(t)
            if admin and not stripped_dental:
                # Pure government-plan account admin ("apply", "login", "register"...) with no dental service
                # word -> account management, not a patient booking -> irrelevant.
                return R('IRRELEVANT', 'G2-CDCP', admin.group(0), 90,
                         f"G2-CDCP — '{admin.group(0)}' government-plan account admin, not a booking -> irrelevant")
            cov = CDCP_COVERAGE.search(t)
            if cov or admin:
                # Coverage/eligibility question (or admin alongside a real dental word) -> a service term is
                # NEVER irrelevant (owner rule 2026-06-18), so this is a client-decision review, not a kill.
                return R('NEEDS REVIEW', 'G3-CDCP', (cov or admin).group(0), 78,
                         "G3-CDCP — CDCP coverage/eligibility question; has a dental word -> review (never irrelevant)")
            # Provider / bare plan name -> a dental service; geo decides (out-of-area -> review, owner rule).
            citym = re.search(r'\b' + re.escape(self.city) + r'\b', t, re.I) if self.city else None
            outm = self.out_area.search(stripped) or (self.far_prov.search(stripped) if self.far_prov else None)
            if outm and not citym and not self.in_area.search(stripped):
                return R('NEEDS REVIEW', 'G4-OUT', outm.group(0), 80,
                         f"G4-OUT — CDCP service, out-of-area '{outm.group(0)}' -> review (location-negative candidate)")
            ina = self.in_area.search(stripped)
            loc = ina.group(0) if ina else 'no geo (local default)'
            return R('RELEVANT', 'G4-IN', f"cdcp|{loc}", 91,
                     "G4-IN — CDCP is a dental service in coverage -> relevant")

        if not (self.is_dental and (DENTAL.search(t) or has_fuzzy_dental(t))) and not self._in_vocab(t) and not comp_early and not brand_early and not bank_early and not self.brand.search(t) and not self.roster.search(t) and not is_name:
            # CITY FLOOR (owner rule 2026-06-18): a pure local-location term within the client's OWN city/
            # in-area is a local prospect -> RELEVANT (config-driven off in_area/city). Option A: a foreign
            # service token leaves a leftover so _local_only is False -> off-vertical kill still wins, and
            # kill-words (insurance/review/free/jobs) on in-vertical terms still die earlier in GATE 2.
            if not self.is_dental and self.vcfg.get('address_in_area') == 'relevant' and STREET_ADDR.search(t) and self.in_area.search(t) and not self.out_area.search(self.in_area.sub(' ', t)):
                loc = self.in_area.search(t).group(0).strip()   # 2026-12-04: a street address inside the targeting (owner: within targeting = relevant)
                return R('RELEVANT', 'G4-ADDRESS', loc, 85, f"G4-ADDRESS — street address in '{loc}', inside the targeting area -> relevant")
            if self._local_only(t):
                loc = self.in_area.search(t).group(0).strip()
                return R('RELEVANT', 'G4-CITY', loc, 90,
                         f"G4-CITY — '{loc}' within {self.city or 'coverage area'}; local-location search -> relevant")
            if re.fullmatch(r"(near me|nearby|appointments?|book now|book appointment|open now|near me now)[\s]*", t):
                return R('NEEDS REVIEW', 'G1-SERVICE', 'no service token', 55, 'G1-SERVICE — no vertical token; ambiguous intent -> review')
            _tk = next((k for k, rx in getattr(self, 'topics_unlisted', {}).items() if rx.search(t)), None)
            if _tk:
                return R('IRRELEVANT', 'G1-NOT-IN-JSON', _tk, 94, f"G1-NOT-IN-JSON — '{_tk}' is not mentioned in the services JSON; not offered -> irrelevant (owner rule 2026-12-04)")
            return R('IRRELEVANT', 'G1-SERVICE', 'non-vertical', 96, 'G1-SERVICE — no service token for this vertical; off-vertical -> irrelevant')
        mt = TITLE.search(t)
        # A specific NAMED-provider search ("dr <name> orthodontist"), or an own-brand / staff
        # search, is NOT a generic specialty cluster — defer it to Gate 3 as a named entity.
        if mt and not (re.search(r"\bdr\.? [a-z]", t) or self.brand.search(t) or self.roster.search(t) or is_name):
            for code, rx in self.g2_kills:
                if code == 'G2-FREE' and FREE_CONSULT.search(t): continue
                if rx.search(t):
                    return R('IRRELEVANT', code, rx.search(t).group(0), 95, f"{code} — kill overrides title cluster")
            if self.has_svc:
                # SERVICE-FIRST: specialty offered? offered (or resonates) -> fall through to RELEVANT.
                # Not offered + no resonance -> NEEDS REVIEW (still in-vertical; owner rule v4.0).
                spec = TITLE_SPECIALTY.get(mt.group(0).lower())
                if not self.specialties_offered.get(spec, False) and not self.resonates(t):
                    return R('NEEDS REVIEW', 'G1-SPECIALTY', mt.group(0), 80,
                             f"G1-SPECIALTY — '{mt.group(0)}' specialty not offered by this practice -> review (in-vertical)")
                # offered (or resonates) -> fall through; treated as offered service -> RELEVANT
            else:
                return R('NEEDS REVIEW', 'G1-TITLE', mt.group(0), 92,
                         f"G1-TITLE — '{mt.group(0)}' specialist title; client decision -> review")
        # PROCEDURE-PHRASE specialty (e.g. "oral surgery") — same service-first logic as the title
        # cluster above, but for the procedure form that the TITLE noun regex can't catch.
        mp = next(((m0.group(0), spec) for rx, spec in PROCEDURE_SPECIALTY for m0 in [rx.search(t)] if m0), None)
        if mp and not (re.search(r"\bdr\.? [a-z]", t) or self.brand.search(t) or self.roster.search(t) or is_name):
            for code, rx in self.g2_kills:
                if code == 'G2-FREE' and FREE_CONSULT.search(t): continue
                if rx.search(t):
                    return R('IRRELEVANT', code, rx.search(t).group(0), 95, f"{code} — kill overrides procedure cluster")
            if self.has_svc:
                # SERVICE-FIRST: specialty offered (or resonates) -> fall through to RELEVANT.
                # Not offered + no resonance -> NEEDS REVIEW (still in-vertical; owner rule v4.0).
                if not self.specialties_offered.get(mp[1], False) and not self.resonates(t):
                    return R('NEEDS REVIEW', 'G1-SPECIALTY', mp[0], 80,
                             f"G1-SPECIALTY — '{mp[0]}' specialty procedure not offered by this practice -> review (in-vertical)")
                # offered (or resonates) -> fall through; treated as offered service -> RELEVANT
            else:
                return R('NEEDS REVIEW', 'G1-TITLE', mp[0], 92,
                         f"G1-TITLE — '{mp[0]}' specialty procedure; client decision -> review")
        ms = SILENT.search(t)
        if ms and DENTAL.search(t):
            # "holistic dental / smiles / dentist / dentistry" = a BUSINESS NAME, not a niche.
            if HOLISTIC_BRAND.search(t) and not self.brand.search(t) and not self.roster.search(t):
                bp = HOLISTIC_BRAND.search(t).group(0)
                return R('NEEDS REVIEW', 'G3-NAME', f"brand|{bp}", 72,
                         f"G3-NAME — '{bp}' business name (holistic brand) -> review (distance attached)")
            if self.has_svc:
                # niche/philosophy offered? offered (or resonates) -> fall through to RELEVANT.
                # Not offered + no resonance -> NEEDS REVIEW (still in-vertical; owner rule v4.0).
                if not self.niches_offered.get(self._niche_key(ms.group(0)), False) and not self.resonates(t):
                    return R('NEEDS REVIEW', 'G1-NICHE', ms.group(0), 80,
                             f"G1-NICHE — '{ms.group(0)}' niche not offered by this practice -> review (in-vertical)")
                # offered (or resonates) -> fall through
            else:
                return R('NEEDS REVIEW', 'G1-SILENT', ms.group(0), 82,
                         f"G1-SILENT — '{ms.group(0)}' qualifier not on site; menu silent -> review")

        # 2026-08-27 — not-offered specialty/niche from the services config (non-dental verticals; see __init__).
        # NEEDS REVIEW / G1-SPECIALTY (in-vertical, client decision; owner rule v4.0 never-irrelevant). Kill words
        # still win; resonance with a targeted keyword ('psychologist near me') falls through as offered.
        if self.not_offered_rx and not (self.brand.search(t) or self.roster.search(t) or comp_early or brand_early or bank_early or is_name):
            mo = next((mm for mm in (rx.search(t) for rx in self.not_offered_rx) if mm), None)
            if mo and not self.resonates(t):
                for code, rx in self.g2_kills:
                    if code == 'G2-FREE' and FREE_CONSULT.search(t): continue
                    if rx.search(t):
                        return R('IRRELEVANT', code, rx.search(t).group(0), 95, f"{code} — kill overrides not-offered specialty")
                return R('NEEDS REVIEW', 'G1-SPECIALTY', mo.group(0), 80,
                         f"G1-SPECIALTY — '{mo.group(0)}' not offered by this practice (services config) -> review (in-vertical)")
        # GATE 1b — HOURS / availability fit. Wants an availability the practice lacks (e.g. "24 hour"
        # when not 24h) -> NEEDS REVIEW (in-vertical; owner rule v4.0). Resonance -> fall through.
        hu = self.hours_unmet(t)
        if hu and not self.resonates(t):
            return R('NEEDS REVIEW', 'G1-HOURS', hu, 80,
                     f"G1-HOURS — wants '{hu}' availability the practice lacks -> review (in-vertical)")

        # ── GATE 2: non-buyer junk intent (auto-kill) ──
        # A STRONG name ('dr <name>') is never junk -> skip GATE 2 entirely so it reaches G3-NAME (review).
        if not CDCP.search(t) and not is_name_strong:
            if re.search(r"\bfree\b", t) and not FREE_CONSULT.search(t) and not FREE_COMPOUND.search(t):
                return R('IRRELEVANT', 'G2-FREE', 'free', 95, "G2-FREE — 'free' (non-consult); freebie seeker, not a buyer")
            for code, rx in self.g2_kills:
                mm = rx.search(t)
                if mm:
                    return R('IRRELEVANT', code, mm.group(0), 95, f"{code} — kill word '{mm.group(0)}'; not a paying patient")
            # G2-QUESTION KILL (owner rule): any question-form term -> IRRELEVANT (research, not a booking).
            qm = WH_ANY.search(t) or QUESTION.search(t)
            if qm:
                return R('IRRELEVANT', 'G2-QUESTION', qm.group(0), 93,
                         f"G2-QUESTION — question word '{qm.group(0)}'; research query, not a booking search -> irrelevant")
            # KNOWN-BRAND: national/online/chain brand names. Owner rule v4.0: brands -> NEEDS REVIEW
            # (no auto-kill, even online-only chains). Local competitor / own-brand / roster win below.
            if not (comp_early or self.brand.search(t) or self.roster.search(t)):
                for b in self.known_brands:
                    if b['re'].search(t):
                        return R('NEEDS REVIEW', 'G3-KNOWN-BRAND', f"conquest-candidate|{b['name']}", 84,
                                 f"G3-KNOWN-BRAND — '{b['name']}' brand search; client decision (bid vs negative) -> review")
                if bank_early:
                    src = ', '.join(bank_early['sources'][:3]) or 'prior sheet'
                    return R('NEEDS REVIEW', 'G3-NAME', f"brand|{bank_early['name']}", 80,
                             f"G3-NAME — '{bank_early['name']}' recognised brand from {self.vertical} bank (via: {src}) -> review")
            for code, rx in G2_REVIEW:
                mm = rx.search(t)
                if mm:
                    return R('NEEDS REVIEW', code, mm.group(0), 82, f"{code} — '{mm.group(0)}'; engaged but needs client decision -> review")

        # ── GATE 3: entities ──
        # G6-DENTURIST (2026-08-14): denturist / denture clinic searchers want the specialty, not
        # a GP dental practice — fire BEFORE competitor/name gates so "denture clinic calgary"
        # doesn't wrongly rescue as "direct service + local geo". Skipped when the term already
        # matches own-brand or roster (a client that IS a denture clinic keeps its own brand).
        if DENTURIST_ONLY.search(t) and not self.brand.search(t) and not self.roster.search(t):
            return R('NEEDS REVIEW', 'G6-DENTURIST', DENTURIST_ONLY.search(t).group(0), 82,
                     f"G6-DENTURIST — '{DENTURIST_ONLY.search(t).group(0)}' denturist / denture clinic (separate specialty from GP dental) -> review")
        if self.brand.search(t) and not self._brand_hijack(t):
            return R('RELEVANT', 'G3-BRAND', 'own brand', 99, 'G3-BRAND — own practice name; branded search')
        mr = self._staff_match(t)
        if mr:
            return R('RELEVANT', 'G3-STAFF', mr.group(0), 96, f"G3-STAFF — '{mr.group(0)}' on team roster; branded staff search")
        comp = comp_early or self.match_competitor(t)
        if comp:
            # Owner rule v4.0: a local competitor is an ENTITY -> NEEDS REVIEW. Its real distance is
            # attached afterwards by _enrich_location (resolved on the actual term, so a wildcard
            # token match can't corrupt the distance, and a far branch resolves to its own location).
            return R('NEEDS REVIEW', 'G3-COMP', comp['name'], 85,
                     f"G3-COMP — matches local competitor '{comp['name']}'; conquest-candidate -> review (distance attached)")

        # G3-NAME suspect test (shared _name_suspect -> the early NAME GUARD and this can never disagree).
        suspect = self._name_suspect(t)
        if suspect:
            has_spec = bool(DENTAL.search(t)); ina = bool(self.in_area.search(t)); outa = bool(self.out_area.search(t))
            tier = ('T1' if (ina or not outa) else 'T2') if has_spec else 'T3'
            geo = 'in-area' if ina else ('out-of-area' if outa else 'no geo token')
            return R('NEEDS REVIEW', 'G3-NAME', f"{tier}|{suspect}", 68,
                     f"G3-NAME — '{suspect}' unresolved entity; geo={geo}; {tier} -> review (distance attached)")

        # BRAND-CANDIDATE: a clinic-suffix after a community/proper word is most likely a BUSINESS
        # NAME ("martindale smiles", "temple square dental") -> NEEDS REVIEW (distance attached).
        bc = self._brand_candidate(t)
        if bc:
            return R('NEEDS REVIEW', 'G3-NAME', f"brand|{bc}", 70,
                     f"G3-NAME — '{bc}' business name -> review (distance attached)")

        # SMILE-NAME suspect (owner rule 2026-08-11, client A): when the ONLY dental evidence
        # is a bare 'smile(s)', the term is almost always a clinic brand built from common words
        # ('welcome smile', 'cu smile', 'smile now', 'red stone smiles') that owner-rule-A correctly
        # refuses to call name-like — route to review, not auto-relevant. Real service phrases keep
        # a second dental/vocab word ('smile makeover', 'smile whitening') and are untouched.
        if self.is_dental and re.search(r"\bsmiles?\b", t):
            _rest = re.sub(r"\bsmiles?\b", " ", t)
            if not DENTAL.search(_rest) and not self._in_vocab(_rest):
                return R('NEEDS REVIEW', 'G3-NAME', 'smile-name', 72,
                         "G3-NAME — bare 'smile' with no other dental word; usually a clinic brand of common words -> review (distance attached)")

        # ── GATE 4: bare geography (no entity) ──
        ina = self.in_area.search(t); outa = self.out_area.search(t)
        if not outa and self.far_prov:
            outa = self.far_prov.search(t)   # another province named -> out-of-area (2026-08-12)
        # CLIENT-CITY PRECEDENCE (owner rule 2026-06-18): the client's OWN city name anywhere -> in-area,
        # period. A direction ("south calgary") or stray district is NOT another city, so it cannot flip
        # a term that names the client's city out of area.
        citym = re.search(r'\b' + re.escape(self.city) + r'\b', t, re.I) if self.city else None
        if citym:
            ina = citym; outa = None
        elif ina and outa and ina.group(0).strip() in self.weak_in:
            # weak bare city/province token overridden by a specific out-area district
            ina = None
        if outa and not ina:
            o = outa.group(0)
            # owner rule 2026-06-18: by GATE 4 the term is an in-vertical SERVICE term (off-vertical died at
            # G1-SERVICE), so out-of-area -> NEEDS REVIEW (location-negative candidate), never IRRELEVANT.
            return R('NEEDS REVIEW', 'G4-OUT', o, 80,
                     f"G4-OUT — service term, out-of-area '{o}' -> review (location-negative candidate)")
        if ina:
            return R('RELEVANT', 'G4-IN', ina.group(0), 91, f"G4-IN — '{ina.group(0)}' within coverage; offered service in-area")
        return R('RELEVANT', 'G4-IN', 'no geo (local default)', 88, 'G4-IN — offered service; no out-of-area token; local-intent default')


def run_selftests(eng):
    """Canonical traps (Section 6, adapted to dental) + v3.2 distance rules. Abort if any fail."""
    # 2026-10-08 invariant: a dental client's vocab must never contain an OFF_VERTICAL_HEAD noun (a targeted
    # keyword like 'dental medical clinic' once leaked 'medical' in and silenced the brand-hijack guard).
    if eng.is_dental:
        _leak = sorted(w for w in eng.vocab if OFF_VERTICAL_HEAD.fullmatch(w))
        if _leak:
            print(f"SELFTEST FAIL: off-vertical head nouns in dental vocab: {_leak}"); raise SystemExit("Engine self-tests failed — refusing to run.")
    cases = [
        # ── MASTER RULE (owner 2026-06-20): 'near me' ANYWHERE -> RELEVANT (G0-NEARME), overrides EVERY gate ──
        ("dentist near me", 'RELEVANT', 'G0-NEARME'),                    # plain local-intent buyer
        ("sushi near me", 'IRRELEVANT', 'G1-SERVICE'),                   # owner 2026-12-04: no business term -> near me does NOT rescue
        ("desntist near me", 'RELEVANT', 'G0-NEARME'),                   # misspelt business term + near me still relevant
        ("denral near me", 'RELEVANT', 'G0-NEARME'),
        ("dental insurance near me", 'RELEVANT', 'G0-NEARME'),           # insurance kill OVERRIDDEN
        ("free consultation dentist near me", 'RELEVANT', 'G0-NEARME'),  # free OVERRIDDEN
        ("dentist reviews near me", 'RELEVANT', 'G0-NEARME'),            # reviews kill OVERRIDDEN
        ("christian dentist near me", 'RELEVANT', 'G0-NEARME'),          # religion kill OVERRIDDEN
        ("how much does a dentist near me cost", 'RELEVANT', 'G0-NEARME'),  # question kill OVERRIDDEN
        # ── LANGUAGE RULE (owner 2026-06-20): non-Latin script (non-English/French) -> IRRELEVANT (G0-LANG) ──
        ("歯医者", 'IRRELEVANT', 'G0-LANG'),                              # Japanese
        ("стоматолог калгари", 'IRRELEVANT', 'G0-LANG'),                 # Russian (Cyrillic)
        ("दंत चिकित्सक", 'IRRELEVANT', 'G0-LANG'),                        # Hindi (Devanagari)
        ("ਡੈਂਟਿਸਟ ਕੈਲਗਰੀ", 'IRRELEVANT', 'G0-LANG'),                     # Punjabi (Gurmukhi)
        ("طبيب اسنان كالغاري", 'IRRELEVANT', 'G0-LANG'),                 # Arabic
        ("dentiste calgary", 'RELEVANT', 'G4-IN'),                       # French (Latin) PASSES language gate, recognized as dental
        ("dentiste à calgary", 'RELEVANT', 'G4-IN'),                     # French w/ accent (à) passes the language gate (à <= U+024F)
        # ── IRRELEVANT bucket: off-vertical + non-buyer junk + generic out-of-area ──
        ("christian dental clinic", 'IRRELEVANT', 'G2-RELIGION'),
        ("free teeth whitening calgary", 'IRRELEVANT', 'G2-FREE'),
        ("free consultation invisalign", None, None),  # must NOT be G2-FREE
        ("mercury free dentist calgary", None, None),   # 2026-10-08: "<material>-free" is a service attribute, must NOT be G2-FREE
        ("pain free dentistry", None, None),            # feeling-free compound, must NOT be G2-FREE
        ("dental assistant jobs calgary", 'IRRELEVANT', 'G2-JOBS'),
        ("dental assisting calgary", 'IRRELEVANT', 'G2-JOBS'),       # career/training intent (-ing form), not a patient
        ("dental assisting", 'IRRELEVANT', 'G2-JOBS'),
        ("dental assistant calgary", 'RELEVANT', 'G4-IN'),           # guard: bare 'assistant' must NOT be over-killed
        ("how much does invisalign cost", 'IRRELEVANT', 'G2-QUESTION'),   # questions die, no price rescue
        ("does invisalign actually work", 'IRRELEVANT', 'G2-QUESTION'),
        # ── question-form leaks closed 2026-08-11 (client A): glued 'whats' + 'if ...' openers ──
        ("whats better invisalign or braces", 'IRRELEVANT', 'G2-QUESTION'),
        ("if you have an overbite do you need braces", 'IRRELEVANT', 'G2-QUESTION'),
        # ── insurance-carrier leaks closed 2026-08-11: canada life + 'health and dental' product phrase ──
        ("public service dental plan canada life", 'NEEDS REVIEW', 'G2-INSURE'),
        ("ama health and dental", 'NEEDS REVIEW', 'G2-INSURE'),
        # ── auto-body 'dent' guard 2026-08-11: bare 'dent' + car context is a car, not a molar ──
        ("dent repair calgary", 'IRRELEVANT', 'G1-AUTOBODY'),
        ("denture repair calgary", 'RELEVANT', 'G4-IN'),                  # guard: 'denture' must NOT trip the dent guard
        # ── brand-context guard 2026-08-11 (client A): brand + off-vertical head noun -> not own-brand ──
        ("selftestbrand medical clinic", 'NEEDS REVIEW', 'G3-NAME'),      # the walk-in sharing the geo name -> review
        ("selftestbrand physiotherapy", 'NEEDS REVIEW', 'G3-NAME'),
        ("selftestbrand dental clinic", 'RELEVANT', 'G3-BRAND'),          # vertical context -> still own brand (dup of case above, kept adjacent for the rule)
        # ── smile-name rule 2026-08-11 (client A): bare 'smile' + common words = clinic brand -> review ──
        ("smile now", 'NEEDS REVIEW', 'G3-NAME'),
        ("welcome smile", 'NEEDS REVIEW', 'G3-NAME'),
        ("smile whitening", 'RELEVANT', 'G4-IN'),                         # guard: a second dental word keeps it a service term
        ("fix my smile near me", 'RELEVANT', 'G0-NEARME'),                # guard: near-me master rule still beats the smile rule
        # ── CDCP regex broadened + admin phrases 2026-08-11: portal/login/support seekers are not patients ──
        ("canada dental plan login", 'IRRELEVANT', 'G2-CDCP'),
        ("canadian dental plan login", 'IRRELEVANT', 'G2-CDCP'),
        ("sunlife cdcp customer service number", 'IRRELEVANT', 'G2-CDCP'),
        ("invisalign filter", 'IRRELEVANT', 'G2-MEDIA'),                  # AR/social filter, not a patient
        ("types of braces", 'IRRELEVANT', 'G2-INFOHARD'),
        ("dog teeth cleaning", 'IRRELEVANT', 'G1-AUDIENCE'),     # animal -> off-vertical
        # ── fuzzy-rescue NEGATIVE guards: common words must NOT be spell-corrected into dental ──
        ("car rental cost", 'IRRELEVANT', 'G1-SERVICE'),         # rental !-> dental (prefix anchor); service word ('cost') keeps it off-vertical, not a bare name
        ("mental health", 'IRRELEVANT', 'G1-SERVICE'),          # mental !-> dental; common-word pair, no name-evidence -> off-vertical (owner rule A 2026-06-20, was review)
        ("tax filing", 'IRRELEVANT', 'G1-SERVICE'),             # filing !-> filling; common-word pair -> off-vertical (owner rule A, was review)
        ("dancer cost", 'IRRELEVANT', 'G1-SERVICE'),             # dancer !-> dentist (prefix mismatch); service word keeps it off-vertical
        ("accidental damage", 'IRRELEVANT', 'G1-SERVICE'),      # 'accidental' common word, no name-evidence -> off-vertical (owner rule A, was review)
        ("incidental", 'IRRELEVANT', 'G1-SERVICE'),              # same -dental blocklist trap guard -> off-vertical
        # ── 'insurance' anywhere -> hard kill (owner rule 2026-06-18) ──
        ("does insurance cover braces", 'IRRELEVANT', 'G2-INSURANCE'),    # insurance kill fires before the question gate
        ("dental insurance", 'IRRELEVANT', 'G2-INSURANCE'),              # bare insurance phrase -> kill (even with a service word)
        ("dental insurance calgary", 'IRRELEVANT', 'G2-INSURANCE'),      # insurance + in-area location -> still kill
        ("dentist that accepts insurance", 'IRRELEVANT', 'G2-INSURANCE'),# 'insurance' mid/end of phrase -> kill regardless of position
        ("affordable dental insurance", 'IRRELEVANT', 'G2-INSURANCE'),  # insurance anywhere -> kill
        ("how much is a reline at affordable dentures", 'IRRELEVANT', 'G2-QUESTION'),  # question kill beats brand
        ("dentist edmonton", 'NEEDS REVIEW', 'G4-OUT'),          # out-of-area SERVICE term -> review, not auto-kill (owner rule 2026-06-18)
        ("dentist british columbia", 'NEEDS REVIEW', 'G4-OUT'),  # out-of-province service -> review
        ("dental clinic cochrane", 'NEEDS REVIEW', 'G4-OUT'),    # out-of-area town + service -> review
        ("dentists south calgary", 'RELEVANT', 'G4-IN'),         # client city present -> in-area (direction doesn't flip it out)
        ("sushi calgary", 'IRRELEVANT', 'G1-SERVICE'),           # option A: foreign service token beats the city floor -> off-vertical
        # ── CITY FLOOR: pure local-location within the client's own city -> RELEVANT (owner rule 2026-06-18, config-driven) ──
        ("calgary", 'RELEVANT', 'G4-CITY'),                      # bare city name (was wrongly off-vertical irrelevant)
        ("ne calgary", 'RELEVANT', 'G4-CITY'),                   # direction + city -> within coverage
        ("calgary alberta", 'RELEVANT', 'G4-CITY'),              # city + province -> within coverage
        # NB: 'dentist in chinatown' -> RELEVANT is verified live for client A (chinatown in its
        # in-area), but is NOT a suite case — the suite runs on mfs[0] and must stay manifest-independent.
        # ── RELEVANT bucket: own brand/staff, OFFERED service, keyword resonance ──
        ("periodontist calgary", 'RELEVANT', 'G4-IN'),           # specialty OFFERED -> service -> relevant
        ("orthodontist calgary", 'RELEVANT', 'G4-IN'),           # specialty OFFERED -> relevant
        ("biological dentist calgary", 'RELEVANT', 'G4-IN'),     # niche not offered BUT resonates w/ targeted kw -> relevant
        ("dentist open sunday", 'RELEVANT', 'G0-WEEKEND'),       # open Sunday -> availability match -> relevant
        ("open saturday", 'RELEVANT', 'G0-WEEKEND'),             # open-day demand, NO service token -> override the G1-SERVICE kill
        ("are dentists open on sunday", 'RELEVANT', 'G0-WEEKEND'), # open-day demand phrased as a question -> override the G2-QUESTION kill
        ("cosmetic dentistry calgary", 'RELEVANT', 'G4-IN'),
        ("dentists calgary", 'RELEVANT', 'G4-IN'),               # plural must match DENTAL
        ("root canals", 'RELEVANT', 'G4-IN'),                    # plural service term
        ("book a dentist", 'RELEVANT', 'G4-IN'),                 # booking verb is not a name suspect
        ("dentist accepting new patients", 'RELEVANT', 'G4-IN'), # buyer phrase, not a name suspect
        ("dentist's office calgary", 'RELEVANT', 'G4-IN'),       # possessive normalized
        ("selftestbrand dental clinic", 'RELEVANT', 'G3-BRAND'),  # manifest-agnostic own-brand (eng.brand injected below)
        ("selftestbrand reviews", 'RELEVANT', 'G3-BRAND'),        # own brand beats the reviews kill (warm searcher vetting US)
        ("selftestbrand dental jobs", 'NEEDS REVIEW', 'G3-BRAND'),# own brand + hiring intent -> applicant, review not relevant
        ("emergencia dental cerca de mí", 'RELEVANT', 'G0-NEARME'),  # Spanish near-me master override
        ("dentista de emergencia", 'RELEVANT', 'G0-EMERGENCY'),      # Spanish emergency master override
        ("trồng răng implant giá bao nhiêu", 'IRRELEVANT', 'G0-LANG'),  # Vietnamese (Latin Ext Additional) -> off-language
        ("teststaff dental clinic", 'RELEVANT', 'G3-STAFF'),      # team member (eng.roster injected below) -> own staff
        ("dr teststaff", 'RELEVANT', 'G3-STAFF'),                 # team member with 'dr', NO service word -> still caught (team check first)
        ("dr tkevin tkalin", 'RELEVANT', 'G3-STAFF'),             # full team name (first+last, both injected team tokens)
        ("dr tkalin", 'RELEVANT', 'G3-STAFF'),                    # surname alone -> staff
        ("tkevin dental", 'RELEVANT', 'G3-STAFF'),                # first name + service word -> still ours
        ("dr tkevin vantrolli", 'NEEDS REVIEW', 'G3-NAME'),       # team FIRST name + unknown surname = DIFFERENT person -> review, not staff
        ("affordable teeth whitening", 'RELEVANT', 'G4-IN'),
        # ── fuzzy-rescue POSITIVES: misspellings / language variants -> in-vertical -> relevant ──
        ("denist calgary", 'RELEVANT', 'G4-IN'),                 # typo of 'dentist'
        ("invisilign calgary", 'RELEVANT', 'G4-IN'),             # typo of 'invisalign'
        ("dentsit calgary", 'RELEVANT', 'G4-IN'),                # transposition of 'dentist'
        ("orthodontis calgary", 'RELEVANT', 'G4-IN'),            # typo of 'orthodontist'
        # ── NEEDS REVIEW bucket: in-vertical entities + not-offered + insure/compare ──
        ("dr wexford orthodontist calgary", 'NEEDS REVIEW', 'G3-NAME'),    # NAMED provider -> entity
        ("dr ben harlow", 'NEEDS REVIEW', 'G3-NAME'),                     # honorific name, NO service word, not on team -> review (was wrongly G1-SERVICE)
        ("dr ben harlow complaints", 'NEEDS REVIEW', 'G3-NAME'),         # strong name beats the G2-REP junk kill (owner rule: names never IRRELEVANT)
        # ── REGRESSION LOCK (owner rule, 2026-06-16): a PERSON NAME is NEVER IRRELEVANT. ──
        ("dirk halloway", 'NEEDS REVIEW', 'G3-NAME'),                    # bare first+last, no honorific, no dental word -> review (was wrongly IRRELEVANT)
        ("alina petrosk", 'NEEDS REVIEW', 'G3-NAME'),                      # bare first+last -> review
        ("ms venhorst", 'NEEDS REVIEW', 'G3-NAME'),                        # non-'dr' honorific (ms) + name -> review (was wrongly IRRELEVANT)
        ("dentist dr chen", 'NEEDS REVIEW', 'G3-NAME'),                  # honorific name with a service word present -> review
        ("dr morley quan", 'NEEDS REVIEW', 'G3-NAME'),                    # honorific 3-token name -> review
        # ── OPTION A name-EVIDENCE rule (owner 2026-06-20): a NAME needs an honorific, a non-dictionary
        #    proper-noun token, or a known competitor/brand — common-word 'names' classify by content.
        #    Closes BOTH heuristic paths (_name_suspect AND _brand_candidate). ──
        ("dr patel dentist", 'NEEDS REVIEW', 'G3-NAME'),                 # honorific wins (surname 'patel' is a dict word)
        ("meadowlark dental", 'NEEDS REVIEW', 'G3-NAME'),                # 'meadowlark' not in dictionary -> proper-noun name token
        ("service canada dental", 'RELEVANT', 'G4-IN'),                  # 'service'/'canada' common words -> NOT a name -> dental service (was G3-NAME brand-candidate)
        ("full dental implants in one day", 'RELEVANT', 'G4-IN'),        # 'full'/'one' common words -> NOT a name (was G3-NAME)
        ("dental express", 'RELEVANT', 'G4-IN'),                         # 'express' common word -> NOT a name -> service term (was G3-NAME)
        ("calgary dental centers", 'RELEVANT', 'G4-IN'),                 # 'centers' now generic -> NOT a name (was G3-NAME)
        # ── glued [prefix]+dental clinic names, no space (owner rule 2026-06-18: a dental business is never off-vertical) ──
        ("sundental", 'NEEDS REVIEW', 'G3-NAME'),                        # sun+dental glued (suffix) -> name
        ("citydental", 'NEEDS REVIEW', 'G3-NAME'),                       # city+dental glued -> name
        ("mydentalclinic", 'NEEDS REVIEW', 'G3-NAME'),                   # dental in the MIDDLE of a glued name -> name (was wrongly G1-SERVICE)
        ("accidental", 'IRRELEVANT', 'G1-SERVICE'),                      # ordinary -dental English word -> stays off-vertical (blocklist)
        ("transcendental", 'IRRELEVANT', 'G1-SERVICE'),                  # blocklist guard for -dental words
        ("indenture", 'IRRELEVANT', 'G1-SERVICE'),                       # contains 'denture' but blocklisted -> off-vertical
        # ── CDCP / government dental-plan split (owner rule 2026-06-17: CDCP is a SERVICE, never irrelevant) ──
        ("cdcp", 'RELEVANT', 'G4-IN'),                                  # bare service term -> relevant like any dental service
        ("cdcp dentist", 'RELEVANT', 'G4-IN'),                          # provider-seeking -> relevant
        ("cdcp dentist calgary", 'RELEVANT', 'G4-IN'),                  # provider-seeking in-area -> relevant
        ("dentist that accept cdcp", 'RELEVANT', 'G4-IN'),             # provider-seeking -> relevant
        ("canadian dental care plan", 'RELEVANT', 'G4-IN'),            # bare plan name = a dental service -> relevant (was wrongly killed)
        ("cdcp apply online", 'IRRELEVANT', 'G2-CDCP'),                # pure account admin, no dental word -> kill
        ("canadian dental care plan login", 'IRRELEVANT', 'G2-CDCP'),  # account login, no dental word -> kill
        # ── 2026-08-12 (client A conversions review): program-administration leaks ──
        ("cdcp call", 'IRRELEVANT', 'G2-CDCP'),                        # wants to CALL the program
        ("cdcp helpline number", 'IRRELEVANT', 'G2-CDCP'),
        ("canadian dental care plan phone", 'IRRELEVANT', 'G2-CDCP'),  # bare 'phone' (no 'number')
        ("canada dental plan number", 'IRRELEVANT', 'G2-CDCP'),        # bare 'number'
        ("dental plan canada phone number", 'IRRELEVANT', 'G2-CDCP'),  # plan-before-country word order
        ("canadian dental program phone number", 'IRRELEVANT', 'G2-CDCP'),  # 'program' form
        ("canada my dental application", 'IRRELEVANT', 'G2-CDCP'),     # 'canada MY dental' (no 'ca')
        ("sunlife cdcp", 'IRRELEVANT', 'G2-CDCP'),                     # program ADMINISTRATOR, not a dentist
        ("canada dental care plan", 'RELEVANT', 'G4-IN'),              # regression: bare plan seeker stays relevant
        ("cdcp dentist calgary", 'RELEVANT', 'G4-IN'),                 # regression: CDCP provider search stays relevant
        # ── 2026-08-12: far-province geo (own province from manifest; sentinel = alberta) ──
        ("bc dental plan", 'NEEDS REVIEW', 'G4-OUT'),                  # other province -> review
        ("government dental plan bc", 'NEEDS REVIEW', 'G4-OUT'),       # CDCP form + other province -> review
        ("alberta dental plan", 'RELEVANT', 'G4-IN'),                  # own province stays in-area
        # ── 2026-08-12: brand token as a STREET NAME is not own-brand ──
        ("selftestbrand dental clinic", 'RELEVANT', 'G3-BRAND'),       # regression: real brand still fires
        ("selftestbrand avenue dental clinic calgary", 'NEEDS REVIEW', 'G3-NAME'),  # brand followed by street word = ADDRESS -> no G3-BRAND; falls to the name gates
        ("does cdcp cover emergency dental", 'RELEVANT', 'G0-EMERGENCY'),# 'emergency' master override beats CDCP-question (owner rule 2026-06-28)
        ("federal dental coverage", 'NEEDS REVIEW', 'G3-CDCP'),        # government coverage + dental -> review
        ("cdcp dental plan coverage", 'NEEDS REVIEW', 'G3-CDCP'),      # coverage + dental -> review
        # ── SERVICE-VOCAB gap (owner rule 2026-06-16): service words must NOT read as practice NAMES ──
        ("dental surgery calgary", 'RELEVANT', 'G4-IN'),               # 'surgery' is a service, not a name (was wrongly G3-NAME)
        ("child dentist calgary", 'RELEVANT', 'G4-IN'),                # 'child' = pediatric service, not a name
        ("dentist check up cost", 'RELEVANT', 'G4-IN'),                # 'check up' normalized to checkup -> service
        ("dentist for dental anxiety calgary", 'RELEVANT', 'G4-IN'),   # 'anxiety' = sedation/service angle, not a name
        ("grants for dental implants", 'IRRELEVANT', 'G2-FREE'),       # grant funding = free-money seeker -> kill
        ("grant smith dentist", 'RELEVANT', 'G4-IN'),                  # owner rule A: 'grant'/'smith' are dictionary words (no Dr.) -> not name evidence -> service term (was review)
        ("prosthodontist calgary", 'NEEDS REVIEW', 'G1-SPECIALTY'),       # specialty NOT offered -> review (in-vertical)
        ("holistic dentist", 'NEEDS REVIEW', 'G3-NAME'),                  # holistic+dental = brand name, not niche (owner Jun 14)
        ("holistic dental", 'NEEDS REVIEW', 'G3-NAME'),                    # holistic brand
        ("holistic smiles", 'NEEDS REVIEW', 'G3-NAME'),                    # holistic brand
        ("holistic dentistry calgary", 'NEEDS REVIEW', 'G3-NAME'),        # holistic brand
        ("24 hour dentist", 'IRRELEVANT', 'G0-247'),                      # around-the-clock family -> top hard kill (owner 2026-06-28)
        ("24 h dentist near me", 'IRRELEVANT', 'G0-247'),                 # spaced '24 h' variant beats near-me (gap found live 2026-07-22)
        ("dentiste ouverte 24h", 'IRRELEVANT', 'G0-247'),                 # attached '24h' French variant (gap found live 2026-07-22)
        ("24 hour dentist saturday", 'IRRELEVANT', 'G0-247'),             # 24/7 beats the open-Saturday override (G0-247 runs first)
        # ── 24/7 TOP KILL (owner 2026-06-28): '24/7' family anywhere -> IRRELEVANT, beats emergency + near me ──
        ("24 7 dental emergency", 'IRRELEVANT', 'G0-247'),                # 24/7 hard kill beats the emergency override
        ("24/7 dentist", 'IRRELEVANT', 'G0-247'),
        ("24/7 emergency dentist", 'IRRELEVANT', 'G0-247'),              # beats emergency
        ("24/7 dentist near me", 'IRRELEVANT', 'G0-247'),               # beats near me
        ("24*7 dental clinic", 'IRRELEVANT', 'G0-247'),
        ("24 hour emergency dentist", 'IRRELEVANT', 'G0-247'),           # 24-hour now beats emergency too
        ("overnight emergency dental", 'IRRELEVANT', 'G0-247'),          # 'overnight' around-the-clock; beats emergency
        ("round the clock dental clinic", 'IRRELEVANT', 'G0-247'),
        # ── EMERGENCY MASTER RULE (owner 2026-06-28): 'emergency' ANYWHERE -> RELEVANT/G0-EMERGENCY, beats every kill ──
        ("emergency dentist", 'RELEVANT', 'G0-EMERGENCY'),
        ("free emergency dental", 'RELEVANT', 'G0-EMERGENCY'),                  # beats G2-FREE
        ("how much will an emergency dentist cost", 'RELEVANT', 'G0-EMERGENCY'),# beats G2-QUESTION
        ("emergency dental no insurance", 'RELEVANT', 'G0-EMERGENCY'),          # beats G2-INSURANCE
        ("emergency dentist reviews", 'RELEVANT', 'G0-EMERGENCY'),              # beats G2-REVIEWS
        ("marlborough mall dental", 'NEEDS REVIEW', 'G3-NAME'),           # geo-masked brand -> review (full name)
        ("temple quarry dental ne calgary", 'NEEDS REVIEW', 'G3-NAME'),   # brand -> review (not killed on stray 'temple')
        ("dentalife calgary", 'NEEDS REVIEW', 'G3-NAME'),                # compound brand (dental+suffix) -> review, not generic relevant
        ("smilesdental", 'NEEDS REVIEW', 'G3-NAME'),                     # compound brand -> review
        ("dentist that accepts blue cross", 'NEEDS REVIEW', 'G2-INSURE'), # non-question insure -> review
        ("affordable dentures calgary", 'NEEDS REVIEW', 'G3-KNOWN-BRAND'),# national brand -> review
        # ── 'review'/'reviews' anywhere -> hard kill (owner rule 2026-06-18; beats known-brand/compare/service) ──
        ("smiledirect reviews", 'IRRELEVANT', 'G2-REVIEWS'),             # was G3-KNOWN-BRAND review; 'reviews' now kills
        ("dentist reviews", 'IRRELEVANT', 'G2-REVIEWS'),                 # review research, not a booking
        ("invisalign reviews calgary", 'IRRELEVANT', 'G2-REVIEWS'),      # service word + 'reviews' -> still kill
        ("best dentist reviews", 'IRRELEVANT', 'G2-REVIEWS'),           # 'reviews' hard-kills even superlatives
        ("best dentist in calgary", 'RELEVANT', 'G4-IN'),               # compare gate removed -> superlative buyer is relevant
        ("top dentist calgary", 'RELEVANT', 'G4-IN'),
        ("dental clinic review", 'IRRELEVANT', 'G2-REVIEWS'),            # singular 'review' -> kill
        ("TESTCOMP near dental", 'NEEDS REVIEW', 'G3-COMP'),     # local competitor entity -> review (distance attached)
        ("TESTCOMP far dental", 'NEEDS REVIEW', 'G3-COMP'),      # competitor -> review regardless of distance
        ("testbrand dental edmonton", 'NEEDS REVIEW', 'G3-COMP'),# named competitor wins over geo -> review (real distance attached)
    ]
    _r = eng.radius  # radius-relative so the distance-band tests pass for ANY manifest
    # Run the case loop against ONLY the sentinel competitors so the suite is manifest-independent.
    # A client whose REAL competitor list happens to contain a clinic named like a generic G3-NAME
    # fixture (e.g. client A has 'Temple Square Dental NE Calgary' and 'Marlborough Dental
    # Centre') must NOT flip that fixture to G3-COMP — that's correct live behaviour but a false
    # self-test failure. The real list is restored before the post-loop competitor tests below.
    _comps_saved = eng.competitors
    eng.competitors = [
        {'name': 'TESTCOMP near', 'distance': _r * 0.5, 'tokens': ['testcomp', 'near']},
        {'name': 'TESTCOMP far', 'distance': _r * 3 + 1, 'tokens': ['testcomp', 'far']},
        {'name': 'TESTBRAND SE Calgary', 'distance': _r * 0.5, 'tokens': ['testbrand']},
    ]
    # Sentinel GEO: the canonical fixtures are written against a fixed Calgary-client geography.
    # Run the ENTIRE suite against that sentinel — never the live manifest's city — so a
    # non-Calgary client (edmonton, toronto, UK) can't fail city-identity cases ('calgary' ->
    # G4-CITY, 'dentist edmonton' -> G4-OUT) when the engine is behaving correctly for its
    # actual city. The engine stays fully manifest-driven at classify time; only the self-test
    # runs on this fixture. Restored just before the pass/fail verdict at the end of the suite.
    _geo_saved = (eng.city, eng.in_area, eng.out_area, eng.weak_in, getattr(eng, 'far_prov', None))
    eng.city = 'calgary'
    eng.in_area = re.compile(r'\bcalgary\b', re.I)
    eng.out_area = re.compile(r'\b(edmonton|british\s+columbia|cochrane|airdrie|red\s+deer|okotoks)\b', re.I)
    eng.weak_in = {'calgary', 'alberta'}
    # sentinel far-province: fixtures assume an Alberta client, whatever the live manifest says
    eng.far_prov = re.compile(r"\b(" + "|".join(rx for name, rx in PROVINCE_FORMS.items() if name != 'alberta') + r")\b", re.I)
    # Inject a deterministic service config so the niche/specialty/hours/resonance gates are
    # exercised regardless of which manifest is loaded; restore the real config afterwards.
    _svc_saved = (eng.has_svc, eng.specialties_offered, eng.niches_offered, eng.hours, eng.kw_tokens)
    _brand_saved = eng.brand
    _roster_saved = eng.roster
    _cdcp_saved = eng.accepts_cdcp
    eng.accepts_cdcp = True   # exercise the CDCP provider->RELEVANT branch for ANY manifest
    eng.brand = re.compile(r'selftestbrand', re.I)   # deterministic own-brand so G3-BRAND is exercised for ANY manifest
    _team_toks_saved = eng.team_toks
    eng.roster = re.compile(r'\b(teststaff|tkevin|tkalin)\b', re.I)  # deterministic team so the mandatory team-check (G3-STAFF) is exercised
    eng.team_toks = {'tkevin', 'tkalin'}  # Service-JSON-derived tokens (weak alone; teststaff = manifest-style, always trusted)
    eng.has_svc = True
    eng.specialties_offered = {'orthodontics': True, 'periodontics': True, 'endodontics': True,
                               'oral_surgery': True, 'pediatric': True, 'prosthodontics': False}
    eng.niches_offered = {'holistic': False, 'biological': False, 'ozone': False, 'naturopathic': False}
    eng.hours = {'open_saturday': True, 'open_sunday': True, 'is_24_hour': False}
    eng.kw_tokens = [{'biological'}]   # they target "biological dentist"
    # Canonical cases test ORGANIC gate behaviour — isolate the client's real
    # protected set so a client that genuinely targets a kill-gate keyword
    # (one client targets 'dental insurance calgary') doesn't flip expectations.
    _prot_saved0 = set(getattr(eng, 'protected', set()))
    eng.protected = set()
    # 2026-08-14: selftests assume a generic dental client with NO after-hours coverage — the G0-247
    # hard-kill tests expect '24 hour dentist' to die. A client whose manifest has hours.after_hours_line
    # or emergency_policy.after_hours_line legitimately breaks those tests. Save/restore around the
    # canonical run so the invariants stay testable regardless of the live manifest.
    _has_ah_saved = getattr(eng, 'has_after_hours', False)
    eng.has_after_hours = False
    fails = []
    for term, ev, eg in cases:
        r = eng.classify(term)
        if ev is None:
            if r['gate'] == 'G2-FREE': fails.append((term, r['gate'], 'must not be G2-FREE'))
        elif r['verdict'] != ev or r['gate'] != eg:
            fails.append((term, f"{r['verdict']}/{r['gate']}", f"expected {ev}/{eg}"))
    # G0-WEEKEND guard: the open-day override must NOT fire for a day the practice is CLOSED.
    eng.hours = {'open_saturday': True, 'open_sunday': False, 'is_24_hour': False}
    _wkguard = eng.classify('sunday dentist appointment')
    if _wkguard['gate'] == 'G0-WEEKEND':
        fails.append(('weekend guard closed-sunday', _wkguard['gate'], 'expected NOT G0-WEEKEND when open_sunday is False'))
    eng.has_svc, eng.specialties_offered, eng.niches_offered, eng.hours, eng.kw_tokens = _svc_saved
    # ── RESONANCE_STOP guard (owner rule 2026-08-11, client A): generic keyword-ride-in tokens
    #    must never enter the service vocab ('plan' from 'canadian dental plan' made bare 'plan' RELEVANT).
    for _w in ('plan', 'care', 'check', 'seniors', 'government'):
        if _w in eng.vocab:
            fails.append(('vocab-stopword', _w, 'generic token must not enter service vocab (RESONANCE_STOP)'))
    # ── Off-vertical entity downgrade (owner rule 2026-08-11): a confident Places hit on a business
    #    that is explicitly NOT the vertical demotes RELEVANT to review, at ANY distance. Own-brand
    #    survives only when the TERM carries vertical context.
    _vocab_saved = eng.vocab
    eng.vocab = set()   # deterministic: no client vocab word may change these
    _e1 = eng.classify('selftestbrand clinic', places_lookup=lambda t: {'name': 'Selftest Medical Clinic', 'distance': 0.1})
    if not (_e1['verdict'] == 'NEEDS REVIEW' and _e1['gate'] == 'G4-OFFVERT'):
        fails.append(('offvert: selftestbrand clinic', f"{_e1['verdict']}/{_e1['gate']}", 'expected NEEDS REVIEW/G4-OFFVERT'))
    _e2 = eng.classify('selftestbrand dental clinic', places_lookup=lambda t: {'name': 'Selftest Medical Clinic', 'distance': 0.1})
    if not (_e2['verdict'] == 'RELEVANT' and _e2['gate'] == 'G3-BRAND'):
        fails.append(('offvert: own-brand w/ vertical context exempt', f"{_e2['verdict']}/{_e2['gate']}", 'expected RELEVANT/G3-BRAND'))
    _e3 = eng.classify('dentist calgary', places_lookup=lambda t: {'name': 'Selftest Dental Centre', 'distance': 1.0})
    if _e3['verdict'] != 'RELEVANT':
        fails.append(('offvert: dental entity untouched', f"{_e3['verdict']}/{_e3['gate']}", 'expected RELEVANT'))
    _e4 = eng.classify('dentist calgary', places_lookup=lambda t: {'name': 'Selftest College', 'distance': 1.0})
    if not (_e4['verdict'] == 'NEEDS REVIEW' and _e4['gate'] == 'G4-OFFVERT'):
        fails.append(('offvert: college entity', f"{_e4['verdict']}/{_e4['gate']}", 'expected NEEDS REVIEW/G4-OFFVERT'))
    # ── SMILE-VAGUE kill (owner rule 2026-08-11): Places evidence settles the smile-name hypothesis ──
    for _term, _lk, _ev, _eg, _why in [
        ('smile now', lambda t: None, 'IRRELEVANT', 'G1-SMILE-VAGUE', 'real Places miss -> not a name -> kill'),
        ('smile now', lambda t: False, 'NEEDS REVIEW', 'G3-NAME', 'not looked up -> hypothesis untested -> review'),
        ('smile now', lambda t: {'name': 'Smile Now Dental', 'distance': 2.0}, 'NEEDS REVIEW', 'G3-NAME', 'resolves to a real business -> name-never-irrelevant holds'),
    ]:
        _rs = eng.classify(_term, places_lookup=_lk)
        if not (_rs['verdict'] == _ev and _rs['gate'] == _eg):
            fails.append((f'smile-vague: {_why}', f"{_rs['verdict']}/{_rs['gate']}", f'expected {_ev}/{_eg}'))
    eng.vocab = _vocab_saved
    eng.brand = _brand_saved

    # ── G5 TARGET-CONFLICT (owner rule 2026-07-07): targeted keywords are never auto-killed ──
    eng.protected = {"how much does invisalign cost", "dentist near me"}
    for term, ev, eg in [
        ("how much does invisalign cost", 'NEEDS REVIEW', 'G5-TARGET-CONFLICT'),  # targeted question -> conflict, not kill
        ("does invisalign actually work", 'IRRELEVANT', 'G2-QUESTION'),           # untargeted question still dies
        ("dentist near me", 'RELEVANT', 'G0-NEARME'),                             # targeted + organically relevant -> unchanged
    ]:
        r = eng.classify(term)
        if r['verdict'] != ev or r['gate'] != eg:
            fails.append((f"target-conflict: {term}", f"{r['verdict']}/{r['gate']}", f"expected {ev}/{eg}"))
    eng.protected = _prot_saved0
    eng.roster = _roster_saved
    eng.team_toks = _team_toks_saved
    eng.accepts_cdcp = _cdcp_saved
    eng.competitors = _comps_saved   # restore the client's real competitor list for the tests below
    # An all-generic/all-service competitor name must NOT reduce to a wildcard token
    # (the 'Central Calgary Dental & Orthodontics' -> {orthodontics} false-match bug).
    for nm in ("Central Calgary Dental & Orthodontics", "South Calgary Endodontics", "Dental Wellness Group",
               "Double Care Dental", "West Dental Care", "New Family Dental"):  # last 3: common-word-only -> []
        if make_competitor_tokens(nm):
            fails.append((nm, str(make_competitor_tokens(nm)), "expected [] — all-generic/service/common-word name"))
    # Owner rule v4.0: a competitor entity -> NEEDS REVIEW, and the DISTANCE attached is the
    # Places-resolved distance of the actual term (50.00), NOT the stored wildcard row (0.3).
    eng.competitors.append({'name': 'WILDCO Dental', 'distance': 0.3, 'tokens': ['wildco']})
    _rc = eng.classify('wildco dental', places_lookup=lambda term: {'name': 'Faraway Clinic', 'distance': 50.0})
    if not (_rc['verdict'] == 'NEEDS REVIEW' and _rc.get('distance') == '50.00' and 'Faraway Clinic' in _rc.get('location', '')):
        fails.append(('wildco dental attach', f"{_rc['verdict']}/{_rc.get('distance')}/{_rc.get('location')}", 'expected NEEDS REVIEW + Places-resolved 50.00km in Location, not stored 0.3km'))
    eng.competitors.pop()
    # Brand-candidate: a community+clinic-suffix name ("martindale smiles") -> NEEDS REVIEW, with the
    # FULL-phrase Places distance attached in its own Location field (never verdict-deciding).
    _rb = eng.classify('martindale smiles calgary', places_lookup=lambda term: {'name': 'Martindale Smiles', 'distance': 22.0})
    if not (_rb['verdict'] == 'NEEDS REVIEW' and _rb.get('distance') == '22.00' and 'Martindale Smiles' in _rb.get('location', '')):
        fails.append(('martindale smiles brand-candidate', f"{_rb['verdict']}/{_rb.get('distance')}/{_rb.get('location')}", 'expected NEEDS REVIEW + 22.00km in Location'))
    # ── OUT-OF-AREA ENTITY DOWNGRADE (owner rule 2026-06-28): a generic-local term the text gates called
    #    RELEVANT that Places resolves to a real clinic BEYOND the radius is an out-of-area competitor
    #    ('river dental' -> Bow River Dental Centre 23km) -> NEEDS REVIEW / G4-COMP-LEAK. Within radius
    #    stays RELEVANT. The distance is verdict-deciding ONLY downward, and only off the Places hit. ──
    # Distances are RADIUS-RELATIVE (like the sentinel competitors): a hardcoded 40km fixture is
    # "beyond radius" for a 6km urban client but WITHIN coverage for a 50km rural one (client F,
    # a rural town) — the engine was correct and the fixture wrong. _r*3+1 is beyond ANY radius.
    _farkm = round(_r * 3 + 1, 2)
    # 2026-08-14 BARE-SERVICE GUARD: the downgrade only fires when the term contains a
    # DISTINCTIVE brand token (like "river" in "river dental"), never for bare service+geo
    # queries ("dentists calgary" - Places arbitrarily picking a random clinic is spurious).
    # The rule's own docstring example is "river dental" -> Bow River Dental Centre, so use
    # that shape here. The guard's negative case is covered by the new selftest below.
    _leak = eng.classify('river dental', places_lookup=lambda term: {'name': 'Bow River Dental Centre', 'distance': _farkm})
    if not (_leak['verdict'] == 'NEEDS REVIEW' and _leak['gate'] == 'G4-COMP-LEAK' and _leak.get('distance') == f"{_farkm:.2f}"):
        fails.append(('beyond-radius entity downgrade', f"{_leak['verdict']}/{_leak['gate']}/{_leak.get('distance')}", f'expected NEEDS REVIEW/G4-COMP-LEAK/{_farkm:.2f}'))
    _keep = eng.classify('river dental', places_lookup=lambda term: {'name': 'Local Dental', 'distance': round(_r * 0.5, 2)})
    if _keep['verdict'] != 'RELEVANT':
        fails.append(('within-radius stays relevant', f"{_keep['verdict']}/{_keep['gate']}", 'expected RELEVANT (within radius, not downgraded)'))
    # Bare-service guard: a bare service+geo term WITH a distinctive service word (cleaning,
    # invisalign, braces, whitening...) must NOT downgrade even when Places arbitrarily returns
    # some out-of-radius clinic. Client-driven finding 2026-08-14. Uses 'dental cleaning'
    # (not 'oral surgery') so this test doesn't depend on services_offered state which may have
    # been restored (fixtures loaded without services JSON have has_svc=False, which routes
    # procedure-specialty terms to G1-TITLE regardless).
    _bare = eng.classify('dental cleaning calgary', places_lookup=lambda term: {'name': 'Faraway Cleaning Clinic', 'distance': _farkm})
    if _bare['verdict'] != 'RELEVANT':
        fails.append(('bare-service guard vs spurious Places match', f"{_bare['verdict']}/{_bare['gate']}", 'expected RELEVANT (bare service query, Places match spurious)'))
    _bsave = eng.brand
    eng.brand = re.compile(r'selftestbrand', re.I)   # re-inject own-brand (restored above) for this exemption check
    _own = eng.classify('selftestbrand dental clinic', places_lookup=lambda term: {'name': 'Selftestbrand Far Branch', 'distance': _farkm})
    eng.brand = _bsave
    if _own['verdict'] != 'RELEVANT':
        fails.append(('own-brand exempt from leak downgrade', f"{_own['verdict']}/{_own['gate']}", 'expected RELEVANT (G3-BRAND own-business exempt)'))
    # ── BRAND-BANK COMMON-WORD GUARD (owner rule 2026-06-20): a bank brand whose tokens are all common
    #    words ("One Dental" -> ['one']) must NOT subset-match every term containing that word
    #    ("one teeth filling cost"); a legit multi-distinctive-token brand still matches.
    if make_brand_tokens('One Dental') or make_brand_tokens('Family Dental') or make_brand_tokens('Smile Dental'):
        fails.append(('make_brand_tokens common-word', 'non-empty', 'expected [] for One/Family/Smile Dental'))
    if not make_brand_tokens('Quillfeather Family'):
        fails.append(('make_brand_tokens Quillfeather Family', '[]', 'expected distinctive tokens'))
    _bank_saved = eng.bank_brands
    eng.bank_brands = [{'name': 'One Dental', 'tokens': ['one']},          # stale common-word entry (stored tokens)
                       {'name': 'Quillfeather Family', 'tokens': ['quillfeather', 'family']}]
    # 2026-09-28: single everyday-word brand ('Dental Service Group' -> ['service']) must never bank-match
    eng.bank_brands.append({'name': 'Dental Service Group', 'tokens': ['service']})
    if eng.match_bank('service canada dental') is not None:
        fails.append(('match_bank service canada dental', 'matched', "expected NO match ('service' is an everyday word)"))
    if eng.match_bank('one teeth filling cost') is not None:
        fails.append(('match_bank one teeth filling cost', 'matched', 'expected NO match (common-word brand token)'))
    if eng.match_bank('quillfeather family dental') is None:
        fails.append(('match_bank quillfeather family dental', 'no match', 'expected Quillfeather Family bank match'))
    eng.bank_brands = _bank_saved
    # ── PROCEDURE-PHRASE SPECIALTY GATE (owner rule 2026-06-25): a procedure phrase ("oral surgery")
    #    must hit the SAME service-first gate as the practitioner title ("oral surgeon"). A practice
    #    that does NOT offer the specialty must not auto-RELEVANT it (the client A leak). ──
    _ps = (eng.has_svc, eng.specialties_offered, eng.kw_tokens)
    eng.has_svc, eng.specialties_offered, eng.kw_tokens = True, {'oral_surgery': False}, []
    for term, ev, eg in [
        ("oral surgery calgary", 'NEEDS REVIEW', 'G1-SPECIALTY'),            # procedure, specialty NOT offered -> review
        ("south calgary oral surgery", 'NEEDS REVIEW', 'G1-SPECIALTY'),     # geo-prefixed procedure -> review
        ("oral and maxillofacial surgery", 'NEEDS REVIEW', 'G1-SPECIALTY'),
        ("maxillofacial surgery calgary", 'NEEDS REVIEW', 'G1-SPECIALTY'),  # in-vertical via DENTAL 'maxillofacial'
        ("maxillofacial calgary", 'NEEDS REVIEW', 'G1-SPECIALTY'),          # bare specialty marker (no 'surgery' word) -> review
        ("south calgary maxillofacial", 'NEEDS REVIEW', 'G1-SPECIALTY'),    # bare marker + geo -> review, not auto-relevant
        ("oral surgery reviews", 'IRRELEVANT', 'G2-REVIEWS'),               # kill word still beats the procedure cluster
        ("dental surgery calgary", 'RELEVANT', 'G4-IN'),                    # generic 'surgery' must NOT be gated as oral specialty
        ("wisdom teeth extraction calgary", 'RELEVANT', 'G4-IN'),           # general-dentistry procedure stays relevant
    ]:
        r = eng.classify(term)
        if r['verdict'] != ev or r['gate'] != eg:
            fails.append((term, f"{r['verdict']}/{r['gate']}", f"expected {ev}/{eg}"))
    eng.specialties_offered = {'oral_surgery': True}   # specialty OFFERED -> procedure falls through to RELEVANT
    r = eng.classify('oral surgery calgary')
    if r['verdict'] != 'RELEVANT':
        fails.append(('oral surgery calgary (offered)', f"{r['verdict']}/{r['gate']}", 'expected RELEVANT (specialty offered)'))
    eng.has_svc = False   # no service config -> procedure -> G1-TITLE review (client decision), like a title
    r = eng.classify('oral surgery calgary')
    if not (r['verdict'] == 'NEEDS REVIEW' and r['gate'] == 'G1-TITLE'):
        fails.append(('oral surgery calgary (no svc-config)', f"{r['verdict']}/{r['gate']}", 'expected NEEDS REVIEW/G1-TITLE'))
    eng.has_svc, eng.specialties_offered, eng.kw_tokens = _ps
    # ── places_name_matches: glued-token recovery + its guards (owner 2026-06-29) ──
    for term, name, want in [
        ("highstreet dental calgary", "High Street Dental", True),   # glued term -> split name
        ("high street dental", "Highstreet Dental", True),           # split term -> glued name
        ("northgate dental", "North Gate Dental", True),
        ("rosanah dental", "Rosanna Dental", False),                 # typo (changed letter) must NOT match
        ("scoped dental", "Marda Loop Dental (SCOPed Dentistry)", False),  # collision inside parens still rejected
        ("onedental", "A B Dental", False),                          # pieces <3 chars can't glue
    ]:
        if places_name_matches(term, name) is not want:
            fails.append((f"places_name_matches('{term}','{name}')", str(not want), f"expected {want}"))
    eng.city, eng.in_area, eng.out_area, eng.weak_in, eng.far_prov = _geo_saved   # restore live-manifest geography
    eng.has_after_hours = _has_ah_saved                                              # restore live-manifest after-hours flag
    if fails:
        for f in fails: print('SELFTEST FAIL:', f)
        raise SystemExit('Engine self-tests failed — refusing to run.')
    print(f"Self-tests passed ({len(cases)} cases).")
