#!/usr/bin/env bash
set -euo pipefail

mkdir -p sql scripts .github/workflows

cat << 'EOF_SQL' > sql/001_sagis_pipeline.sql
-- ============================================================================
-- 912 FRICTION PIPELINE: SAGIS STAGING & RESOLUTION HELPERS
-- Compatible with existing Supabase schema (properties, listing_properties,
-- public_records, listings)
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.raw_sagis (
    pin                 text PRIMARY KEY,
    object_id           integer,
    prop_address_full   text,
    prop_address_num    text,
    prop_street_name    text,
    prop_street_type    text,
    prop_city           text,
    prop_zip            text,
    owner               text,
    owner2              text,
    mailing_address     text,
    mailing_city        text,
    mailing_state       text,
    mailing_zip         text,
    property_use        text,
    commercial_cat      text,
    land_use_1          text,
    acres               numeric,
    year_built          integer,
    effective_yb        integer,
    fair_market_value   bigint,
    fmv_land            bigint,
    fmv_building        bigint,
    total_assessment    bigint,
    sale_price          bigint,
    sale_date           date,
    sale_quality        text,
    sale_book           text,
    sale_page           text,
    legal_description   text,
    nbhd_code_boa       text,
    municipality        text,
    district_tad        text,
    district_ez         text,
    sagis_updated_at    timestamptz,
    payload_sha256      text NOT NULL,
    raw_attributes      jsonb NOT NULL,
    geometry_json       jsonb,
    first_seen_at       timestamptz NOT NULL DEFAULT now(),
    last_seen_at        timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS raw_sagis_addr_num_street_idx
    ON public.raw_sagis (prop_address_num, prop_street_name);

-- Ensure properties.parcel_id has a unique index for deterministic upserts
CREATE UNIQUE INDEX IF NOT EXISTS properties_parcel_id_unique_idx
    ON public.properties (parcel_id)
    WHERE parcel_id IS NOT NULL;

-- Ensure listing_properties supports idempotent linking
CREATE UNIQUE INDEX IF NOT EXISTS listing_properties_listing_property_uidx
    ON public.listing_properties (listing_id, property_id);

-- Friction view across linked Chatham listings, properties, and SAGIS records
CREATE OR REPLACE VIEW public.v_chatham_property_friction AS
SELECT
    l.id AS listing_id,
    l.slug,
    l.name AS business_name,
    l.status AS listing_status,
    l.publish_status,
    l.address AS listing_address,
    l.suite_or_unit,
    p.parcel_id AS pin,
    p.zoning_code,
    p.year_built,
    p.lot_acres,
    lp.relationship AS occupancy_relationship,
    rs.owner AS parcel_owner,
    rs.owner2 AS parcel_owner2,
    rs.mailing_address,
    rs.mailing_city,
    rs.mailing_state,
    rs.mailing_zip,
    rs.fair_market_value,
    rs.total_assessment,
    rs.sale_price AS last_sale_price,
    rs.sale_date AS last_sale_date,
    -- Deterministic friction flags
    (UPPER(COALESCE(rs.mailing_state, '')) <> '' AND UPPER(rs.mailing_state) <> 'GA') AS is_out_of_state_owner,
    (LEFT(COALESCE(rs.property_use, ''), 1) = 'R') AS is_residential_parcel,
    (rs.sale_date IS NOT NULL AND rs.sale_date >= (CURRENT_DATE - INTERVAL '24 months')) AS is_recent_deed_transfer,
    (
        COALESCE(l.status, '') IN ('closed', 'permanently_closed', 'temporarily_closed')
        AND LEFT(COALESCE(rs.property_use, ''), 1) = 'C'
    ) AS is_vacant_or_closed_commercial
FROM public.listings l
JOIN public.counties c ON c.id = l.county_id AND c.slug = 'chatham'
LEFT JOIN public.listing_properties lp ON lp.listing_id = l.id
LEFT JOIN public.properties p ON p.id = lp.property_id
LEFT JOIN public.raw_sagis rs ON rs.pin = p.parcel_id;
EOF_SQL

cat << 'EOF_PY' > scripts/sync_sagis_40.py
#!/usr/bin/env python3
"""Deterministic SAGIS Layer 27 (Parcel Digest 2025) sync for Chatham County listings."""
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any

import httpx
import usaddress

SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://oobwtogzkvjgaghwpzxs.supabase.co").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
SAGIS_QUERY_URL = "https://pub.sagis.org/arcgis/rest/services/OpenData/Parcels/MapServer/27/query"
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() in ("1", "true", "yes")

STREET_TYPE_MAP = {
    "AVENUE": "AVE", "AVE": "AVE",
    "BOULEVARD": "BLVD", "BLVD": "BLVD",
    "CIRCLE": "CIR", "CIR": "CIR",
    "COURT": "CT", "CT": "CT",
    "DRIVE": "DR", "DR": "DR",
    "EXPRESSWAY": "EXPY", "EXPY": "EXPY",
    "HIGHWAY": "HWY", "HWY": "HWY",
    "LANE": "LN", "LN": "LN",
    "PARKWAY": "PKWY", "PKWY": "PKWY",
    "PLACE": "PL", "PL": "PL",
    "ROAD": "RD", "RD": "RD",
    "SQUARE": "SQ", "SQ": "SQ",
    "STREET": "ST", "ST": "ST",
    "TERRACE": "TER", "TER": "TER",
    "TRAIL": "TRL", "TRL": "TRL",
    "WAY": "WAY",
}

DIR_MAP = {
    "NORTH": "N", "N": "N",
    "SOUTH": "S", "S": "S",
    "EAST": "E", "E": "E",
    "WEST": "W", "W": "W",
    "NORTHEAST": "NE", "NE": "NE",
    "NORTHWEST": "NW", "NW": "NW",
    "SOUTHEAST": "SE", "SE": "SE",
    "SOUTHWEST": "SW", "SW": "SW",
}


def sha256_canonical(obj: Any) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def clean_str(val: Any) -> str:
    if val is None:
        return ""
    return re.sub(r"\s+", " ", str(val)).strip()


def parse_address_parts(raw_address: str) -> dict[str, str]:
    addr = clean_str(raw_address).upper()
    addr = re.split(r"(?:,STSUITUNIAP|#)", addr, maxsplit=1)[0].strip()

    num = ""
    street_tokens: list[str] = []
    street_type = ""
    pre_dir = ""

    try:
        tagged, _ = usaddress.tag(addr)
        num = clean_str(tagged.get("AddressNumber", ""))
        pre_dir = DIR_MAP.get(clean_str(tagged.get("StreetNamePreDirectional", "")), "")
        raw_name = clean_str(tagged.get("StreetName", ""))
        raw_post_type = clean_str(tagged.get("StreetNamePostType", ""))

        tokens = raw_name.split()
        if tokens and tokens[-1] in STREET_TYPE_MAP and raw_post_type in STREET_TYPE_MAP:
            street_type = STREET_TYPE_MAP[raw_post_type]
            street_tokens = tokens
        else:
            street_tokens = tokens
            street_type = STREET_TYPE_MAP.get(raw_post_type, raw_post_type)
    except usaddress.RepeatedLabelError:
        parts = addr.split()
        if parts and re.match(r"^\d+[A-Z0-9-]*$", parts[0]):
            num = parts[0]
            rest = parts[1:]
            if rest and rest[0] in DIR_MAP:
                pre_dir = DIR_MAP[rest[0]]
                rest = rest[1:]
            if len(rest) >= 2 and rest[-1] in STREET_TYPE_MAP:
                street_type = STREET_TYPE_MAP[rest[-1]]
                street_tokens = rest[:-1]
            else:
                street_tokens = rest

    street_name = " ".join(street_tokens).strip()
    return {
        "num": num,
        "pre_dir": pre_dir,
        "street_name": street_name,
        "street_type": street_type,
    }


def http_json_retry(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    headers: dict[str, str] | None = None,
    max_retries: int = 4,
) -> Any:
    for attempt in range(max_retries):
        try:
            resp = client.request(method, url, params=params, json=json_body, headers=headers)
            if resp.status_code in (429, 500, 502, 503, 504):
                raise httpx.HTTPStatusError(
                    f"Transient HTTP {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            resp.raise_for_status()
            if not resp.content:
                return None
            return resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            if attempt == max_retries - 1:
                raise
            delay = (2 ** attempt) + 0.25
            print(f"[retry {attempt + 1}/{max_retries}] {exc} -> sleeping {delay:.2f}s", file=sys.stderr)
            time.sleep(delay)
    raise RuntimeError("Unreachable retry exit")


def sql_escape(val: str) -> str:
    return val.replace("'", "''")


def query_sagis_for_address(client: httpx.Client, parsed: dict[str, str]) -> list[dict[str, Any]]:
    num = parsed["num"]
    street = parsed["street_name"]
    if not num or not street:
        return []

    safe_num = sql_escape(num)
    first_word = sql_escape(street.split()[0])
    where = f"PropAddress_Num = '{safe_num}' AND UPPER(PropAddress_StreetName) LIKE '{first_word}%'"

    params = {
        "where": where,
        "outFields": "*",
        "returnGeometry": "true",
        "outSR": "4326",
        "resultRecordCount": "25",
        "f": "json",
    }
    data = http_json_retry(client, "GET", SAGIS_QUERY_URL, params=params)
    if "error" in data:
        print(f"SAGIS query error for {where}: {data['error']}", file=sys.stderr)
        return []
    return data.get("features", [])


def choose_best_feature(features: list[dict[str, Any]], parsed: dict[str, str], zip_code: str) -> dict[str, Any] | None:
    if not features:
        return None
    target_street = parsed["street_name"]
    target_type = parsed["street_type"]
    target_zip = clean_str(zip_code)[:5]

    scored: list[tuple[int, dict[str, Any]]] = []
    for feat in features:
        attrs = feat.get("attributes") or {}
        score = 0
        s_name = clean_str(attrs.get("PropAddress_StreetName")).upper()
        s_type = STREET_TYPE_MAP.get(clean_str(attrs.get("PropAddress_StreetType")).upper(), clean_str(attrs.get("PropAddress_StreetType")).upper())
        s_zip = clean_str(attrs.get("PropAddress_Zip"))[:5]

        if s_name == target_street:
            score += 50
        elif target_street and (target_street in s_name or s_name in target_street):
            score += 25
        if target_type and s_type == target_type:
            score += 20
        if target_zip and s_zip == target_zip:
            score += 15
        if clean_str(attrs.get("PIN")):
            score += 5
        scored.append((score, feat))

    scored.sort(key=lambda item: item[0], reverse=True)
    best_score, best_feat = scored[0]
    return best_feat if best_score >= 25 else None


def build_sale_date(attrs: dict[str, Any]) -> str | None:
    yy = attrs.get("Sale_YY")
    mm = attrs.get("Sale_MM")
    dd = attrs.get("Sale_DD")
    if isinstance(yy, int) and isinstance(mm, int) and isinstance(dd, int):
        if 1900 <= yy <= 2100 and 1 <= mm <= 12 and 1 <= dd <= 31:
            return f"{yy:04d}-{mm:02d}-{dd:02d}"
    return None


def epoch_ms_to_iso(val: Any) -> str | None:
    if isinstance(val, (int, float)) and val > 0:
        return datetime.fromtimestamp(val / 1000.0, tz=timezone.utc).isoformat()
    return None


def sb_headers(prefer: str = "return=representation") -> dict[str, str]:
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": prefer,
    }


def main() -> None:
    if not SUPABASE_KEY and not DRY_RUN:
        sys.exit("SUPABASE_SERVICE_ROLE_KEY is required unless DRY_RUN=true")

    anon_or_service = SUPABASE_KEY or os.environ.get("SUPABASE_ANON_KEY", "").strip()
    if not anon_or_service:
        sys.exit("Provide SUPABASE_SERVICE_ROLE_KEY (or SUPABASE_ANON_KEY for DRY_RUN=true)")

    read_headers = {
        "apikey": anon_or_service,
        "Authorization": f"Bearer {anon_or_service}",
    }

    with httpx.Client(timeout=30.0, headers={"User-Agent": "GCM-912-SAGIS-Sync/1.0"}) as client:
        counties = http_json_retry(
            client,
            "GET",
            f"{SUPABASE_URL}/rest/v1/counties",
            params={"select": "id,slug,name", "slug": "eq.chatham"},
            headers=read_headers,
        )
        if not counties:
            sys.exit("Could not find county with slug='chatham' in Supabase")
        chatham_id = counties[0]["id"]

        listings = http_json_retry(
            client,
            "GET",
            f"{SUPABASE_URL}/rest/v1/listings",
            params={
                "select": "id,slug,name,address,suite_or_unit,city,zip,status,publish_status",
                "county_id": f"eq.{chatham_id}",
                "order": "slug.asc",
            },
            headers=read_headers,
        )
        print(f"Loaded {len(listings)} Chatham County listings from Supabase")

        existing_hashes: dict[str, str] = {}
        if not DRY_RUN:
            try:
                existing_rows = http_json_retry(
                    client,
                    "GET",
                    f"{SUPABASE_URL}/rest/v1/raw_sagis",
                    params={"select": "pin,payload_sha256"},
                    headers=read_headers,
                )
                existing_hashes = {r["pin"]: r["payload_sha256"] for r in (existing_rows or [])}
            except httpx.HTTPStatusError as exc:
                print(f"Note: raw_sagis read skipped ({exc.response.status_code}); run sql/001_sagis_pipeline.sql first.", file=sys.stderr)

        matched = 0
        unmatched: list[str] = []
        updated_raw = 0
        linked_props = 0

        for idx, item in enumerate(listings, start=1):
            slug = item.get("slug") or item.get("id")
            raw_addr = clean_str(item.get("address"))
            if not raw_addr:
                unmatched.append(f"{slug} (empty address)")
                continue

            parsed = parse_address_parts(raw_addr)
            features = query_sagis_for_address(client, parsed)
            best = choose_best_feature(features, parsed, item.get("zip") or "")
            time.sleep(0.25)

            if not best:
                unmatched.append(f"{slug} -> {raw_addr} (parsed={parsed})")
                print(f"[{idx}/{len(listings)}] MISS  {slug}: {raw_addr}")
                continue

            matched += 1
            attrs = best.get("attributes") or {}
            geom = best.get("geometry")
            pin = clean_str(attrs.get("PIN"))
            payload_hash = sha256_canonical(attrs)
            now_iso = datetime.now(timezone.utc).isoformat()

            print(
                f"[{idx}/{len(listings)}] MATCH {slug} -> PIN={pin} | "
                f"Addr={attrs.get('PropAddress_Full')} | Use={attrs.get('Property_Use')} | "
                f"Owner={attrs.get('Owner')}"
            )

            if DRY_RUN:
                continue

            if existing_hashes.get(pin) != payload_hash:
                raw_row = {
                    "pin": pin,
                    "object_id": attrs.get("OBJECTID"),
                    "prop_address_full": clean_str(attrs.get("PropAddress_Full")) or None,
                    "prop_address_num": clean_str(attrs.get("PropAddress_Num")) or None,
                    "prop_street_name": clean_str(attrs.get("PropAddress_StreetName")) or None,
                    "prop_street_type": clean_str(attrs.get("PropAddress_StreetType")) or None,
                    "prop_city": clean_str(attrs.get("PropAddress_City")) or None,
                    "prop_zip": clean_str(attrs.get("PropAddress_Zip")) or None,
                    "owner": clean_str(attrs.get("Owner")) or None,
                    "owner2": clean_str(attrs.get("Owner2")) or None,
                    "mailing_address": clean_str(attrs.get("Mailing_Address")) or None,
                    "mailing_city": clean_str(attrs.get("Mailing_City")) or None,
                    "mailing_state": clean_str(attrs.get("Mailing_State")) or None,
                    "mailing_zip": clean_str(attrs.get("Mailing_Zip")) or None,
                    "property_use": clean_str(attrs.get("Property_Use")) or None,
                    "commercial_cat": clean_str(attrs.get("Commercial_Cat")) or None,
                    "land_use_1": clean_str(attrs.get("Land_Use_1")) or None,
                    "acres": attrs.get("Acres"),
                    "year_built": attrs.get("YearBuilt") or attrs.get("Effective_YB"),
                    "effective_yb": attrs.get("Effective_YB"),
                    "fair_market_value": attrs.get("FairMarketValue"),
                    "fmv_land": attrs.get("FMV_Land"),
                    "fmv_building": attrs.get("FMV_Building"),
                    "total_assessment": attrs.get("Total_Assessment"),
                    "sale_price": attrs.get("Sale_Price"),
                    "sale_date": build_sale_date(attrs),
                    "sale_quality": clean_str(attrs.get("Sale_Quality")) or None,
                    "sale_book": clean_str(attrs.get("Sale_Book")) or None,
                    "sale_page": clean_str(attrs.get("Sale_Page")) or None,
                    "legal_description": clean_str(attrs.get("Legal_Description")) or None,
                    "nbhd_code_boa": clean_str(attrs.get("Nbhd_Code_BOA")) or None,
                    "municipality": clean_str(attrs.get("Municipality")) or None,
                    "district_tad": clean_str(attrs.get("District_TAD")) or None,
                    "district_ez": clean_str(attrs.get("District_EnterpriseZone")) or None,
                    "sagis_updated_at": epoch_ms_to_iso(attrs.get("Date_Updated")),
                    "payload_sha256": payload_hash,
                    "raw_attributes": attrs,
                    "geometry_json": geom,
                    "last_seen_at": now_iso,
                }
                http_json_retry(
                    client,
                    "POST",
                    f"{SUPABASE_URL}/rest/v1/raw_sagis",
                    params={"on_conflict": "pin"},
                    json_body=raw_row,
                    headers=sb_headers("resolution=merge-duplicates,return=minimal"),
                )
                existing_hashes[pin] = payload_hash
                updated_raw += 1

            year_built = attrs.get("YearBuilt") or attrs.get("Effective_YB")
            prop_payload = {
                "parcel_id": pin,
                "address": clean_str(attrs.get("PropAddress_Full")) or raw_addr,
                "zoning_code": clean_str(attrs.get("Property_Use")) or None,
                "year_built": year_built if isinstance(year_built, int) and year_built > 0 else None,
                "lot_acres": attrs.get("Acres"),
                "property_type": clean_str(attrs.get("Commercial_Cat") or attrs.get("Land_Use_1")) or None,
            }
            prop_rows = http_json_retry(
                client,
                "POST",
                f"{SUPABASE_URL}/rest/v1/properties",
                params={"on_conflict": "parcel_id"},
                json_body=prop_payload,
                headers=sb_headers("resolution=merge-duplicates,return=representation"),
            )
            if prop_rows:
                prop_id = prop_rows[0]["id"]
                biz_tokens = set(re.findall(r"[A-Z0-9]{3,}", clean_str(item.get("name")).upper())) - {"THE", "AND", "LLC", "INC", "RESTAURANT", "FOOD", "TRUCK"}
                owner_text = f"{clean_str(attrs.get('Owner'))} {clean_str(attrs.get('Owner2'))}".upper()
                relationship = "owner" if any(tok in owner_text for tok in biz_tokens) else "tenant"

                link_payload = {
                    "listing_id": item["id"],
                    "property_id": prop_id,
                    "relationship": relationship,
                }
                http_json_retry(
                    client,
                    "POST",
                    f"{SUPABASE_URL}/rest/v1/listing_properties",
                    params={"on_conflict": "listing_id,property_id"},

