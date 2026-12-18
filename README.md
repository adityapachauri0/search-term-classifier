# search-term-classifier

Sorts the search terms from a Google Ads (or Microsoft Ads) search-terms report into **RELEVANT**, **IRRELEVANT** and **NEEDS REVIEW** for a *local* business: a dental clinic, a therapy practice, a physio, an apartment building or a repair shop.

Every verdict comes with the **gate** that decided it and a plain-English **reason**, so you can trust it, argue with it, or turn it into a negative-keyword list without reading 20,000 rows by hand.

```
dentist near me                    RELEVANT      G0-NEARME
emergency dentist calgary          RELEVANT      G0-EMERGENCY
larkspur dental                    RELEVANT      G3-BRAND      (your own brand)
dr okafor                          RELEVANT      G3-STAFF      (your own dentist)
how much does invisalign cost      IRRELEVANT    G2-QUESTION   (researcher, not a patient)
dental assistant jobs calgary      IRRELEVANT    G2-JOBS       (job seeker)
dentist airdrie                    NEEDS REVIEW  G4-OUT        (outside your targeting)
quartzfield dental                 NEEDS REVIEW  G3-COMP       (a competitor: conquest or negative?)
oral surgery calgary               NEEDS REVIEW  G1-SPECIALTY  (you don't offer it)
24 hour emergency dentist          IRRELEVANT    G0-247        (you aren't open 24/7)
```

## Why

Small local advertisers lose a big share of their budget to irrelevant clicks: job seekers, students, people searching for a clinic three towns away, a competitor's brand, or a service the business doesn't offer. The usual fixes are to review the terms by hand every week or pay for a closed SaaS tool. Generic "negative keyword" lists don't help much, because relevance is **local and business-specific**. "Oral surgery" is a lead for one clinic and wasted money for the clinic next door.

This classifier is deterministic and rule-based. It knows about:

- **Location**: your targeting radius (or several circles), excluded areas, in-area neighbourhoods and out-of-area towns. With `--osm` it can resolve business names to real places via OpenStreetMap and measure the distance.
- **Your business**: brand, staff names, services offered and not offered, hours (24/7 and after-hours searches) and emergency policy.
- **Intent**: questions, jobs, "free", reviews, insurance, DIY and non-buyer language, in English and French, plus off-language scripts.
- **Names**: competitor and person-name detection with name-evidence rules, so a common word isn't treated as a brand.
- **Spelling**: typos and glued words ("denist", "invisilign", "smilesdental").
- **Safety**: a *conversion guard* (a term that converted is never silently killed) and a *targeting audit* (it warns when your own keywords would be killed).
- **Verticals**: dental, orthodontics, counselling and therapy, physiotherapy, medical aesthetics, apartment rental, and vacuum retail and repair, each as a JSON pack in `stc/verticals/`.

It ships with **245+ regression cases** that run before every classification. If a rule change breaks one, it refuses to run.

## Quick start

```bash
pip install -e .            # Python 3.10+
stc selftest                # 184 engine + 61 review-pass cases
stc classify \
  --manifest examples/demo_dental/manifest.json \
  --services examples/demo_dental/services.json \
  --input    examples/demo_dental/search_terms.csv \
  --output   classified.csv
```

The input is a plain CSV export of your search-terms report. A `Search term` column is required. `Cost`, `Clicks` and `Conversions` are used when present. The output keeps your columns and adds `Verdict, Gate, Qualifier, Confidence, Reasoning, Distance (km), Location, Review rule`.

## Set up your own business

Copy `examples/demo_dental/` and edit it.

**`manifest.json`**: where you are and who you are.

| key | meaning |
|---|---|
| `vertical` | `dental`, `orthodontics`, `counselling` (alias `therapy`), `physiotherapy`, `medical_aesthetics`, `apartment_rental`, `vacuum_retail_service` |
| `city`, `province` | your market |
| `clinic_lat`, `clinic_lng` | your location |
| `geo_targeting` | **your campaign's real location targeting**: `{"radius_km": 8, "confirmed": true}` or `{"circles": [{label, lat, lng, radius_km}], "exclusions": [...], "confirmed": true}` |
| `brand_regex` | your own brand |
| `roster_regex` | your staff's names |
| `in_area_regex` / `out_area_regex` | neighbourhoods you serve / nearby towns you don't |
| `competitors` | `[{name, distance_km}]` |
| `review_pass.enabled` | apply the vertical's review rules to NEEDS REVIEW rows |
| `conversion_guard` | `false` to switch the guard off (not recommended) |

**`services.json`**: what you offer (`services_offered`), specialties you do and don't offer (`specialties_offered`), `team`, `hours` and `emergency_policy`. The more accurate this file is, the fewer rows end up in NEEDS REVIEW.

**`--keywords keywords.json`** (optional): a JSON list of the keywords you bid on. They're protected, and the run reports any keyword the rules would kill.

**Brand bank** (optional): `brand_bank/<vertical>.json` lists competitor brands in your market. Set `STC_BRAND_BANK_DIR` to keep it somewhere else.

## Options

| flag | what it does |
|---|---|
| `--review-pass` | second pass that resolves NEEDS REVIEW rows with the vertical's rules (geo leaks, niches you don't offer, local entities) |
| `--osm` | look up business names in OpenStreetMap. Downloads one regional extract the first time (`pip install -e '.[osm]'`) and caches it in `~/.cache/search-term-classifier` (override with `STC_DATA_DIR`) |
| `--semantic` | local embedding safety net (`pip install -e '.[semantic]'`). It can only move terms *into* NEEDS REVIEW, never kill one |
| `--skip-selftest` | skip the regression suites (faster, for repeat runs) |

## How it decides

The checks run in order, and the first gate that fires wins:

- **G0, master rules.** These apply first and override everything below: language, 24/7, emergency, "near me" + a business word.
- **G1, vertical and service.** Off-vertical terms die. Specialties you don't offer go to review.
- **G2, intent kills.** Questions, jobs, free, reviews, insurance, religion, DIY.
- **G3, entities.** Your brand and staff are RELEVANT. Competitors, other brands and person names go to review.
- **G4, location.** In-area terms are RELEVANT. Out-of-area terms die or go to review, depending on how sure the check is.

Then comes the **review pass**, followed by **pack blocks** and the **conversion guard**.

## Status

v0.1 has been extracted from a tool used in production on agency accounts, with every piece of client data and history removed. Planned next: a Google Ads Scripts/API connector, an optional LLM second opinion on NEEDS REVIEW rows, more vertical packs, and a contributor guide for writing them.

## Maintainer

Built and maintained by [Click2Leads](https://click2leads.co.uk), a UK lead generation and performance marketing company.

## License

MIT
