"""classifier/matcher.py — SEMANTIC SAFETY NET (2026-10-02, owner: "map it first and rerun the bot").

Local embedding model (BAAI/bge-small-en-v1.5 via fastembed, ~130 MB in ~/.cache/fastembed, offline, no per-term
cost) compares every search term with the client's services JSON:
  offered     = services_offered + TRUE specialty keys + the vertical's offered_phrases
  not offered = the services-JSON keys the review pass treats as not offered (+ the vertical's niche_synonyms)
Two moves, both INTO NEEDS REVIEW (the model never makes a final RELEVANT/IRRELEVANT call):
  1. RELEVANT -> NEEDS REVIEW when the term means a not-offered service the word lists missed ('tattoo laser
     removal'): best not-offered similarity >= MIN_SIM and >= MARGIN above the best offered one. Never touches own
     brand / staff / names (G3-*), emergency, the client's own keyword (R0) or a title the account bids on.
  2. IRRELEVANT -> NEEDS REVIEW (owner 2026-10-02: "it should check irrelevant as well") when the ENGINE killed it
     for having no service word (G1-SERVICE — a vocabulary gap: 'central vacumn', 'medispa') but it means an OFFERED
     service: best offered >= MIN_SIM and >= MARGIN above the best not-offered. Owner hard-rule kills (24/7, G2 kill
     words, non-Latin, geo) and the review pass's JSON / list kills are never rescued.
Manifest `semantic_net: false` turns it off.
"""
import io, os, re, contextlib

MODEL_ID = 'BAAI/bge-small-en-v1.5'
MODEL_DIR = os.path.expanduser('~/.cache/fastembed')
MIN_SIM = 0.80     # best not-offered similarity must be at least this
MARGIN = 0.05      # ...and beat the best offered similarity by at least this
_model = None


def _embed(texts):
    global _model
    import numpy as np
    if _model is None:
        from fastembed import TextEmbedding
        _model = TextEmbedding(MODEL_ID, cache_dir=MODEL_DIR)
    v = np.array(list(_model.embed(list(texts))), dtype='float32')
    return v / np.linalg.norm(v, axis=1, keepdims=True)


def _human(key):
    return re.sub(r'_+', ' ', str(key)).strip()


def build_entries(rp, services, cfg):
    """(offered_texts, notoffered_entries[(key, kind, texts)]) from a constructed ReviewPass + services JSON + vertical cfg."""
    offered = [str(s) for s in (services.get('services_offered') or [])]
    offered += [_human(k) for k, v in (services.get('specialties_offered') or {}).items() if v is True and not str(k).startswith('_')]
    offered += [str(p) for p in (cfg.get('offered_phrases') or [])]
    syn = cfg.get('niche_synonyms') or {}
    notoff = []
    for k, rx, act in rp.niches:
        if act == 'review':          # vertical config keeps these in review already
            continue
        notoff.append((k, rp.niche_kind.get(k, 'service'), [_human(k)] + [str(s) for s in (syn.get(k) or [])]))
    return offered, notoff


SKIP_GATES = ('G0-EMERGENCY',)


def apply_semantic_net(records, terms, mf, services=None, cfg=None):
    """Mutates records in place. Returns {key -> [rows, examples]} of terms moved to NEEDS REVIEW."""
    if (mf or {}).get('semantic_net') is False:
        return {}
    try:
        import numpy  # noqa: F401
        import fastembed  # noqa: F401
    except ImportError:
        print('  semantic net: fastembed not installed — skipped')
        return {}
    from .review_pass import ReviewPass, norm
    from .engine import load_vertical_config
    services = services if services is not None else (mf.get('services') or {})
    cfg = cfg if cfg is not None else (load_vertical_config(mf.get('vertical')) or {})
    with contextlib.redirect_stdout(io.StringIO()):
        rp = ReviewPass(mf, services, cfg)
    offered, notoff = build_entries(rp, services, cfg)
    if not offered:
        return {}
    from .engine import QUESTION, WH_ANY
    # 2026-10-02 (eval harness): the model cannot tell a qualifier niche from the core service ('rooms for rent' vs
    # apartments, 'occupational therapy' vs physical therapy, 'massage' vs a facial spa) — 513 Harbourview rows like
    # 'apartment for rent near me' were wrongly parked. So a term the WORD LISTS already recognise as an offered service
    # (offered_phrases / TRUE specialty) or as a generic phrase (every token vertical vocabulary) is never flagged.
    cand = [i for i, r in enumerate(records)
            if r and r.get('verdict') == 'RELEVANT' and not str(r.get('gate') or '').startswith('G3-')
            and r.get('gate') not in SKIP_GATES
            and not str((r.get('audit') or {}).get('result') or '').startswith('R0-OWN-KEYWORD')
            and not rp.has_offered(norm(terms[i])) and not rp.is_generic(norm(terms[i]))]
    # rescue candidates: killed by the engine's vocabulary-gap gate only, not re-decided by the review pass, and not a
    # question form (owner hard rule: questions stay IRRELEVANT)
    resc = [i for i, r in enumerate(records)
            if r and r.get('verdict') == 'IRRELEVANT' and r.get('gate') == 'G1-SERVICE' and not (r.get('audit') or {}).get('result')
            and not (QUESTION.search(norm(terms[i])) or WH_ANY.search(norm(terms[i])))]
    if not cand and not resc:
        return {}
    if not notoff:
        cand = []            # nothing marked not offered: only the rescue direction applies
    cand_set = set(cand)
    cand = cand + resc
    if not cand:
        return {}
    uniq = sorted({norm(terms[i]) for i in cand})
    T = _embed(uniq)
    O = _embed(offered)
    flat = [(k, kind, t) for k, kind, texts in notoff for t in texts]
    SO = T @ O.T
    SN = T @ _embed([t for _, _, t in flat]).T if flat else None
    best = {}
    for j, u in enumerate(uniq):
        jo = int(SO[j].argmax())
        if SN is not None:
            b = int(SN[j].argmax())
            best[u] = (flat[b][0], flat[b][1], float(SN[j][b]), float(SO[j][jo]), offered[jo])
        else:
            best[u] = ('none', 'service', 0.0, float(SO[j][jo]), offered[jo])
    stats = {}
    for i in cand:
        k, kind, s_no, s_off, off_name = best[norm(terms[i])]
        if i not in cand_set:   # IRRELEVANT rescue
            if s_off >= MIN_SIM and s_off - s_no >= MARGIN:
                r = records[i]
                ev = (f"semantic net (local model): the engine found no service word, but the meaning is the OFFERED service "
                      f"'{off_name[:45]}' {s_off:.2f} (best not-offered '{k.replace('_', ' ')}' {s_no:.2f}) — vocabulary gap; review, never relevant by the model alone")
                r['audit'] = {'result': 'R9-SEMANTIC-RESCUE -> NEEDS REVIEW', 'from': 'IRRELEVANT', 'to': 'NEEDS REVIEW', 'reason': ev}
                r['verdict'] = 'NEEDS REVIEW'
                st = stats.setdefault('rescued (offered meaning)', [0, []]); st[0] += 1
                if len(st[1]) < 4:
                    st[1].append(terms[i])
            continue
        if s_no >= MIN_SIM and s_no - s_off >= MARGIN:
            r = records[i]
            ev = (f"semantic net (local model): closest meaning is '{k.replace('_', ' ')}' ({kind}, not offered) {s_no:.2f} "
                  f"vs best offered '{off_name[:40]}' {s_off:.2f} — the word lists missed it; review, never killed by the model")
            r['audit'] = {'result': 'R9-SEMANTIC -> NEEDS REVIEW', 'from': r['verdict'], 'to': 'NEEDS REVIEW', 'reason': ev}
            r['verdict'] = 'NEEDS REVIEW'
            st = stats.setdefault(k, [0, []]); st[0] += 1
            if len(st[1]) < 4:
                st[1].append(terms[i])
    if stats:
        print(f"Semantic net: {sum(n for n, _ in stats.values())} rows -> NEEDS REVIEW (RELEVANT meaning a not-offered service, or G1-SERVICE kills meaning an offered one)")
        for k, (n, ex) in sorted(stats.items(), key=lambda x: -x[1][0]):
            print(f"    {k}: {n} rows e.g. {'; '.join(ex)}")
    else:
        print("Semantic net: no RELEVANT row means a not-offered service")
    return stats
