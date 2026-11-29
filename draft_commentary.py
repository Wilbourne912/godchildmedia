#!/usr/bin/env python3
"""God Child Media commentary drafter.

Finds listings that have human-verified facts but no commentary yet, asks an AI
model for a short factual draft, checks the draft against the facts, and saves it
to listing_posts as a DRAFT marked ai_assisted. A person reviews and publishes it
in the Business Index Editor. Standard library only.

Environment:
  SUPABASE_SERVICE_KEY   required (repo secret)
  GROQ_API_KEY           optional, tried first
  GEMINI_API_KEY         optional, tried second
  MAX_DRAFTS             drafts per run (default 3)
  DRY_RUN=1              print drafts without saving
  LISTING_SLUG           only draft this listing slug
  PROVIDER_ORDER         default "groq,gemini"
  GROQ_MODEL, GEMINI_MODEL   optional model overrides
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter

SUPABASE_URL = "https://oobwtogzkvjgaghwpzxs.supabase.co"
UA = "gcm-commentary-drafter/1.0"
PAGE_SIZE = 1000
MIN_RECORDS = 1
MIN_POINTS = 3
MIN_HUMAN_CHECKS = 1
MIN_WORDS = 110
MAX_WORDS = 420
PAUSE_SECONDS = 13
LOAD_NOTE = "Load date shown; original portal check date not recorded."
WHEELCHAIR = [("wheelchair_entrance", "Entrance"), ("wheelchair_parking", "Parking"),
              ("wheelchair_restroom", "Restroom"), ("wheelchair_seating", "Seating")]
WHEEL_KEYS = {key for key, _ in WHEELCHAIR}
RECORD_LABELS = {
    "health_inspection": "Health inspection",
    "sos_corp_search": "Georgia Secretary of State business search",
    "tradename_registry": "Local trade-name registry",
    "city_business_account": "City business account",
    "alcohol_license": "Alcohol license",
    "building_permit": "Building permit",
}
MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]
GEMINI_MODELS = ["gemini-3.5-flash", "gemini-3.1-flash-lite", "gemini-2.5-flash", "gemini-2.5-flash-lite"]
GROQ_PREFERRED = ["llama-3.3-70b-versatile", "openai/gpt-oss-120b", "openai/gpt-oss-20b", "llama-3.1-8b-instant"]
GROQ_SKIP = ["whisper", "guard", "tts", "orpheus", "playai", "compound", "embed", "vision", "safeguard"]
HYPE = ["delicious", "amazing", "mouthwatering", "must-try", "must try", "hidden gem",
        "legendary", "unforgettable", "best in", "to die for", "foodie", "cozy", "vibrant",
        "mouth-watering", "world-class"]
NOT_ACCESSIBLE = ["not wheelchair accessible", "not accessible", "inaccessible",
                  "no wheelchair", "no accessible", "lacks wheelchair", "lacks accessible",
                  "isn't accessible", "is not accessible"]
RISKY = ["good standing", "does not hold", "doesn't hold", "holds no", "in compliance",
         "fully compliant", "licensed and insured", "callers are advised",
         "operates without", "lacks a recorded", "not permitted",
         "is prohibited"]
COUNT_QUALIFIERS = ["about ", "around ", "roughly ", "more than ", "over ", "at least "]
CHAR_MAP = {
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": " - ",
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2026": "...",
    "\u00a0": " ", "\u202f": " ", "\u2009": " ",
}
ALLOWED_SMALL_NUMBERS = {"1", "2", "3", "4", "100"}
STATE = {"groq_model": "", "last_model": ""}
PROPERTY_TYPES = {"strip_center": "strip center", "standalone": "standalone building",
                  "food_court": "food court"}

SYSTEM_PROMPT = (
    "You write short, factual commentary for a business directory page. "
    "Use ONLY the facts in the JSON the user provides. Never invent or infer anything "
    "that is not in the facts: no menu items, flavors, atmosphere, hours, prices, history, "
    "owner names, or review quotes. A value of \"not recorded\" or a missing fact means "
    "unknown, never \"no\". Never say a business is not wheelchair accessible. Do not give "
    "health, legal, or safety advice. Write in a plain, neutral tone with no hype words. "
    "Do not include URLs, web addresses, state control numbers, account numbers, or parcel "
    "numbers. Mention the business name and its neighborhood or city. "
    "Output plain text only, with no markdown symbols, between 170 and 280 words, in short "
    "paragraphs. Begin with one intro paragraph. Then use these section titles, each on its "
    "own line followed by a blank line: \"What the records show\"; \"Access and ordering\" "
    "(only if the facts include access or ordering information); \"Worth knowing before you go\". "
    "In the last section, mention any caveats found in the facts, such as a note on a record, "
    "a missing record, or a food truck listed at a fixed address, and tell the reader to call "
    "ahead to confirm. Describe review counts as approximate, for example \"about 138 reviews\". "
    "When a record says no match was found, write \"no match was found\" or \"we found no "
    "record\"; never state the opposite as fact, for example never write that a business "
    "\"does not hold\" a license. If a record gives a status, quote it exactly as recorded, for example \"status listed as Active/Compliance\". "
    "Never say a business is active, open, or operating unless the facts say so. "
    "If the facts include a not_on_file list, say plainly that we have no such record on file. "
    "Do not comment on the data itself, such as what is or is not provided, and do not use "
    "the word \"callers\". Write numbers and dates with plain hyphens. "
    "The site details describe the property or shopping plaza, not the business itself or a truck. "
    "Describe missing information as something we have not recorded, never as something the "
    "business lacks. Do not explain or link gaps with words like because or therefore, and do not "
    "mention internal labels or codes.")


def key_env(name):
    return os.environ.get(name, "").strip()


def http_json(url, method="GET", headers=None, body=None, timeout=60):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    merged = {"Content-Type": "application/json", "User-Agent": UA}
    merged.update(headers or {})
    request = urllib.request.Request(url, data=data, headers=merged, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8", "replace")[:300]
    except (urllib.error.URLError, TimeoutError) as err:
        return 0, str(err)[:200]


def sb_headers():
    key = key_env("SUPABASE_SERVICE_KEY")
    if not key:
        sys.exit("SUPABASE_SERVICE_KEY is not set")
    headers = {"apikey": key}
    if not key.startswith("sb_"):
        headers["Authorization"] = "Bearer " + key
    return headers


def fetch_all(table, order, select="*", extra=""):
    rows = []
    offset = 0
    while True:
        url = (f"{SUPABASE_URL}/rest/v1/{table}?select={select}&order={order}"
               f"&limit={PAGE_SIZE}&offset={offset}")
        if extra:
            url += "&" + extra
        status, batch = http_json(url, headers=sb_headers())
        if status != 200 or not isinstance(batch, list):
            sys.exit(f"Supabase read failed on {table}: HTTP {status} {str(batch)[:160]}")
        rows.extend(batch)
        if len(batch) < PAGE_SIZE:
            return rows
        offset += PAGE_SIZE


def month_year(value):
    match = re.match(r"^(\d{4})-(\d{2})", value or "")
    if match and 1 <= int(match.group(2)) <= 12:
        return MONTHS[int(match.group(2)) - 1] + " " + match.group(1)
    return ""


def clean_note(note):
    return (note or "").replace(LOAD_NOTE, "").strip()


def dp_value(point):
    for field in ("value_text", "value_num", "value_bool", "value_json"):
        if point.get(field) is not None:
            return point[field]
    return None


def build_facts(listing, county, pts, recs, props, parent_name, child_names, human_checks):
    access = {}
    for key, label in WHEELCHAIR:
        reported = any(p.get("field_key") == key and p.get("value_bool") is True for p in pts)
        access[label] = "reported accessible" if reported else "not recorded"
    other = [{"field": p["field_key"].replace("_", " "), "value": dp_value(p)}
             for p in pts if p.get("field_key") not in WHEEL_KEYS and dp_value(p) is not None]
    records = []
    for rec in recs:
        item = {"record": RECORD_LABELS.get(rec.get("record_type"), rec.get("record_type")),
                "result": rec.get("result")}
        for field in ("score", "grade", "violation_count", "record_date"):
            if rec.get(field) is not None:
                item[field] = rec[field]
        if isinstance(rec.get("details"), dict) and rec["details"]:
            item["details"] = rec["details"]
        note = clean_note(rec.get("notes"))
        if note:
            item["note"] = note
        records.append(item)
    site = []
    for prop in props:
        entry = {}
        for field, label in (("zoning_code", "site_zoning_code"), ("year_built", "site_year_built"),
                             ("lot_acres", "site_lot_acres"), ("relationship", "business_is_a")):
            if prop.get(field) not in (None, "", "unknown"):
                entry[label] = prop[field]
        kind = PROPERTY_TYPES.get(prop.get("property_type"))
        if kind:
            entry["site_type"] = kind
        if entry:
            site.append(entry)
    suite = (listing.get("suite_or_unit") or "").strip()
    if suite and not re.match(r"(?i)^(suite|ste|unit|apt|bldg|building|#)", suite):
        suite = "Suite " + suite
    address = ", ".join(p for p in (listing.get("address"), suite) if p)
    have = {r.get("record_type") for r in recs if r.get("result") == "found"}
    not_on_file = [label for key, label in (("health_inspection", "health inspection record"),)
                   if key not in have]
    facts = {
        "name": listing.get("name"),
        "category": listing.get("primary_category"),
        "business_type": listing.get("business_type"),
        "neighborhood": listing.get("neighborhood"),
        "city": listing.get("city"),
        "county": county.get("name"),
        "address": address,
        "phone": [p for p in (listing.get("phone_primary"), listing.get("phone_secondary")) if p],
        "website": listing.get("website_url"),
        "public_review_rating": listing.get("rating"),
        "review_count": listing.get("review_count"),
        "rating_as_of": month_year(listing.get("rating_as_of")),
        "wheelchair_access": access,
        "other_details": other,
        "public_records": records,
        "site": site,
        "part_of": parent_name,
        "also_at_this_location": child_names,
        "not_on_file": not_on_file,
        "human_checks_logged": human_checks,
    }
    return {k: v for k, v in facts.items() if v not in (None, "", [], {})}


def clean_draft(text):
    text = (text or "").strip()
    text = re.sub(r"^```[a-z]*\n?|```$", "", text, flags=re.M).strip()
    for bad, good in CHAR_MAP.items():
        text = text.replace(bad, good)
    text = text.replace("**", "")
    text = re.sub(r"^#+\s*", "", text, flags=re.M)
    return text.strip()


def normalize_number(token):
    return token.replace(",", "").rstrip(".")


def validate(draft, facts, facts_text):
    words = len(draft.split())
    if words < MIN_WORDS or words > MAX_WORDS:
        return False, f"word count {words}"
    low = draft.lower()
    core = (facts.get("name") or "").split(" - ")[0].lower()
    if core and core not in low:
        return False, "business name missing"
    for phrase in HYPE:
        if phrase in low:
            return False, "hype word: " + phrase
    for phrase in RISKY:
        if phrase in low:
            return False, "risky phrase: " + phrase
    if re.search(r"\bactive\b", low) and "active" not in facts_text.lower():
        return False, "says active but the facts do not"
    count = facts.get("review_count")
    if count:
        for form in {f"{int(count):,}", str(int(count))}:
            for match in re.finditer(re.escape(form), low):
                before = low[max(0, match.start() - 20):match.start()]
                if not any(q in before for q in COUNT_QUALIFIERS):
                    return False, "review count without about/more than"
    for phrase in NOT_ACCESSIBLE:
        if phrase in low:
            return False, "treats unknown as not accessible"
    if re.search(r"https?://|www\.", low):
        return False, "contains a URL"
    facts_low = facts_text.lower()
    for domain in re.findall(r"\b[a-z0-9-]+\.(?:com|net|org|co|io|shop|biz|us)\b", low):
        if domain not in facts_low:
            return False, "domain not in facts: " + domain
    facts_numbers = facts_low.replace(",", "")
    for token in re.findall(r"\d[\d,]*\.?\d*", draft):
        norm = normalize_number(token)
        if norm and norm not in ALLOWED_SMALL_NUMBERS and norm not in facts_numbers:
            return False, "number not in facts: " + norm
    return True, "ok"


def groq_chat(key, model, user):
    return http_json(
        "https://api.groq.com/openai/v1/chat/completions", "POST",
        {"Authorization": "Bearer " + key},
        {"model": model, "temperature": 0.3, "max_tokens": 1200,
         "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                      {"role": "user", "content": user}]})


def groq_text(data):
    try:
        return data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        return ""


def call_groq(user):
    key = key_env("GROQ_API_KEY")
    if not key:
        return None, "groq: no key"
    models = [key_env("GROQ_MODEL")] if key_env("GROQ_MODEL") else list(GROQ_PREFERRED)
    if STATE["groq_model"] and STATE["groq_model"] in models:
        models.remove(STATE["groq_model"])
        models.insert(0, STATE["groq_model"])
    last = "groq: no model worked"
    tried = set()
    for model in models:
        tried.add(model)
        status, data = groq_chat(key, model, user)
        if status == 200 and groq_text(data).strip():
            STATE["groq_model"] = STATE["last_model"] = model
            return groq_text(data), None
        last = f"groq {model}: HTTP {status} {str(data)[:140] if status != 200 else 'empty response'}"
        print("  " + last)
        if status not in (200, 400, 404):
            return None, last
    status, data = http_json("https://api.groq.com/openai/v1/models",
                             headers={"Authorization": "Bearer " + key})
    if status == 200 and isinstance(data, dict):
        ids = [m.get("id", "") for m in data.get("data", [])]
        print("  groq models available: " + ", ".join(ids))
        usable = [m for m in ids if m and m not in tried
                  and not any(bad in m.lower() for bad in GROQ_SKIP)]
        for model in usable[:3]:
            status, data = groq_chat(key, model, user)
            if status == 200 and groq_text(data).strip():
                STATE["groq_model"] = STATE["last_model"] = model
                return groq_text(data), None
            last = f"groq {model}: HTTP {status} {str(data)[:140] if status != 200 else 'empty response'}"
            print("  " + last)
    return None, last


def call_gemini(user):
    key = key_env("GEMINI_API_KEY")
    if not key:
        return None, "gemini: no key"
    models = [key_env("GEMINI_MODEL")] if key_env("GEMINI_MODEL") else GEMINI_MODELS
    last = "gemini: no model worked"
    for model in models:
        for attempt in (1, 2):
            status, data = http_json(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                "POST", {"x-goog-api-key": key},
                {"systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                 "contents": [{"role": "user", "parts": [{"text": user}]}],
                 "generationConfig": {"temperature": 0.3, "maxOutputTokens": 4096}})
            if status == 200 and isinstance(data, dict):
                candidates = data.get("candidates") or [{}]
                parts = ((candidates[0].get("content") or {}).get("parts")) or []
                text = "".join(p.get("text", "") for p in parts)
                if len(text.split()) < MIN_WORDS:
                    usage = data.get("usageMetadata") or {}
                    print(f"  gemini {model}: short reply ({len(text.split())} words), finishReason="
                          f"{candidates[0].get('finishReason')}, thinkingTokens={usage.get('thoughtsTokenCount')}, "
                          f"outputTokens={usage.get('candidatesTokenCount')}")
                if text.strip():
                    STATE["last_model"] = model
                    return text, None
                last = f"gemini {model}: empty response"
                break
            last = f"gemini {model}: HTTP {status} {str(data)[:140]}"
            if status == 503 and attempt == 1:
                time.sleep(6)
                continue
            break
        print("  " + last)
        if status == 429:
            return None, last
    return None, last


PROVIDERS = {"groq": call_groq, "gemini": call_gemini}


def call_with_wait(caller, prompt, name):
    for attempt in (1, 2):
        text, err = caller(prompt)
        if err and "429" in err and attempt == 1:
            print(f"  {name} rate limited; waiting 25s")
            time.sleep(25)
            continue
        return text, err
    return None, f"{name}: rate limited"


def feedback_for(reason):
    if reason.startswith("word count"):
        return "it was the wrong length; write between 170 and 280 words in full"
    return reason


def generate(user, facts, facts_text):
    order = [p.strip() for p in (key_env("PROVIDER_ORDER") or "groq,gemini").split(",") if p.strip()]
    for name in order:
        caller = PROVIDERS.get(name)
        if not caller:
            continue
        prompt = user
        for round_no in (1, 2):
            text, err = call_with_wait(caller, prompt, name)
            if err:
                break
            draft = clean_draft(text)
            ok, reason = validate(draft, facts, facts_text)
            if ok:
                return draft, name
            print(f"  {name} draft rejected: {reason}")
            prompt = (user + "\n\nYour previous draft was rejected because " + feedback_for(reason)
                      + ". Write the full commentary again, fix that problem, and follow every rule.")
            time.sleep(3)
    return None, None


def pick_candidates(listings, commented, only):
    points = Counter(r["listing_id"] for r in fetch_all(
        "listing_data_points", "listing_id.asc,field_key.asc,source.asc",
        select="listing_id", extra="is_public=eq.true"))
    found = Counter(r["listing_id"] for r in fetch_all(
        "public_records", "listing_id.asc,record_type.asc,retrieved_at.asc",
        select="listing_id", extra="is_public=eq.true&result=eq.found"))
    humans = Counter(r["listing_id"] for r in fetch_all(
        "listing_verifications", "listing_id.asc,checked_at.desc,id.asc",
        select="listing_id",
        extra="checked_by_kind=eq.human&result=in.(confirmed,corrected)"))
    eligible = []
    for row in listings:
        lid = row["id"]
        if lid in commented or (only and row.get("slug") != only):
            continue
        if (humans[lid] >= MIN_HUMAN_CHECKS and found[lid] >= MIN_RECORDS
                and points[lid] >= MIN_POINTS):
            eligible.append((found[lid] + points[lid], row))
    eligible.sort(key=lambda pair: (-pair[0], (pair[1].get("name") or "").lower()))
    return [row for _, row in eligible], humans


def load_listing_facts(listing, county, human_checks):
    lid = listing["id"]
    pts = fetch_all("listing_data_points", "field_key.asc,source.asc",
                    extra=f"listing_id=eq.{lid}&is_public=eq.true")
    recs = fetch_all("public_records", "record_type.asc,retrieved_at.asc",
                     extra=f"listing_id=eq.{lid}&is_public=eq.true")
    links = fetch_all("listing_properties", "property_id.asc",
                      select="property_id,relationship", extra=f"listing_id=eq.{lid}")
    props = []
    for link in links:
        found = fetch_all(
            "properties", "id.asc",
            select="id,zoning_code,year_built,lot_acres,property_type",
            extra=f"id=eq.{link['property_id']}")
        for prop in found:
            prop["relationship"] = link.get("relationship")
            props.append(prop)
    parent_name = None
    if listing.get("parent_listing_id"):
        parents = fetch_all("listings", "id.asc", select="id,name",
                            extra=f"id=eq.{listing['parent_listing_id']}")
        parent_name = parents[0]["name"] if parents else None
    children = fetch_all("listings", "name.asc", select="name",
                         extra=f"parent_listing_id=eq.{lid}")
    return build_facts(listing, county, pts, recs, props, parent_name,
                       [c["name"] for c in children], human_checks)


def save_draft(listing, county, draft):
    name = listing.get("name") or "this business"
    payload = {
        "slug": f"{county['slug']}-{listing['slug']}-notes",
        "title": ("Our notes on " + name)[:120],
        "body_md": draft,
        "listing_id": listing["id"],
        "county_id": listing.get("county_id"),
        "category_id": listing.get("category_id"),
        "author_type": "ai_assisted",
        "status": "draft",
    }
    headers = sb_headers()
    headers["Prefer"] = "return=minimal"
    status, data = http_json(f"{SUPABASE_URL}/rest/v1/listing_posts", "POST", headers, payload)
    if status in (200, 201, 204):
        return True, "saved as draft"
    if status == 409:
        return False, "a post with that slug already exists"
    return False, f"save failed: HTTP {status} {str(data)[:120]}"


def main():
    dry = key_env("DRY_RUN") == "1"
    only = key_env("LISTING_SLUG")
    try:
        limit = int(key_env("MAX_DRAFTS") or "3")
    except ValueError:
        limit = 3
    if not (key_env("GROQ_API_KEY") or key_env("GEMINI_API_KEY")):
        sys.exit("No model key set: add GROQ_API_KEY or GEMINI_API_KEY")
    listings = fetch_all("listings", "slug.asc")
    counties = {c["id"]: c for c in fetch_all("counties", "slug.asc")}
    commented = {p["listing_id"] for p in fetch_all(
        "listing_posts", "slug.asc", select="listing_id") if p.get("listing_id")}
    candidates, humans = pick_candidates(listings, commented, only)
    print(f"{len(listings)} listings, {len(commented)} with commentary, "
          f"{len(candidates)} eligible for a draft, drafting up to {limit}"
          f"{' (dry run)' if dry else ''}")
    saved = skipped = 0
    for listing in candidates[:limit]:
        county = counties.get(listing.get("county_id"))
        label = listing.get("name")
        if not county:
            print(f"- {label}: skipped, county not found")
            skipped += 1
            continue
        facts = load_listing_facts(listing, county, humans[listing["id"]])
        facts_text = json.dumps(facts, ensure_ascii=False, indent=2)
        user = ("Write the commentary for this listing using only these facts.\n\n" + facts_text)
        print(f"- {label}")
        draft, provider = generate(user, facts, facts_text)
        if not draft:
            print("  skipped: no draft passed the checks")
            skipped += 1
            continue
        print(f"  draft by {provider} ({STATE['last_model']}), {len(draft.split())} words")
        if dry:
            print("  ---")
            print(draft)
            print("  ---")
            saved += 1
        else:
            ok, message = save_draft(listing, county, draft)
            print(f"  {message}")
            saved += 1 if ok else 0
            skipped += 0 if ok else 1
        time.sleep(PAUSE_SECONDS)
    print(f"done: {saved} {'previewed' if dry else 'saved'}, {skipped} skipped")


if __name__ == "__main__":
    main()
