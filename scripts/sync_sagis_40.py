import os
import re
import sys
import time
from datetime import datetime, timezone
import requests
from dotenv import load_dotenv
from supabase import create_client, Client

load_dotenv()

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ["SUPABASE_KEY"]
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

SAGIS_QUERY_URL = (
    "https://pub.sagis.org/arcgis/rest/services/"
    "OpenData/Parcels/MapServer/27/query"
)

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; GCM-Sync/1.0)"}

DIRECTIONS = {"N", "S", "E", "W", "NE", "NW", "SE", "SW"}
STREET_TYPES = {
    "ST", "STREET", "AVE", "AV", "AVENUE", "DR", "DRIVE", "RD", "ROAD",
    "BLVD", "BOULEVARD", "LN", "LANE", "CIR", "CIRCLE", "CT", "COURT",
    "PL", "PLACE", "PKWY", "PARKWAY", "HWY", "HIGHWAY", "WAY", "TER",
    "TERRACE", "TRL", "TRAIL", "SQ", "SQUARE",
}


def clean_str(val) -> str:
    return str(val).strip() if val is not None else ""


def normalize_street(addr: str) -> str:
    street = addr.split(",")[0].strip().upper()
    street = re.sub(r"\s+(UNIT|STE|SUITE|APT|BLDG|#).*$", "", street)
    return re.sub(r"\s+", " ", street)


def split_street(street: str) -> tuple[str | None, str | None]:
    tokens = street.split()
    if len(tokens) < 2 or not tokens[0].isdigit():
        return None, None
    number = tokens[0]
    rest = [t for t in tokens[1:] if t not in DIRECTIONS]
    if rest and rest[-1] in STREET_TYPES:
        rest = rest[:-1]
    core = " ".join(rest)
    return number, (core or None)


def parse_positive_int(val) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = int(round(float(str(val).strip())))
        return num if num > 0 else None
    except (ValueError, TypeError):
        return None


def parse_positive_float(val) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(str(val).strip())
        return num if num > 0 else None
    except (ValueError, TypeError):
        return None


def sagis_where(where: str) -> list[dict]:
    params = {
        "where": where,
        "outFields": "*",
        "returnGeometry": "false",
        "f": "json",
    }
    resp = requests.get(SAGIS_QUERY_URL, params=params, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if "error" in data:
        raise RuntimeError(f"SAGIS API error: {data['error']}")
    return [f.get("attributes", {}) for f in data.get("features", [])]


def query_sagis_by_address(street: str) -> list[dict]:
    safe_street = street.replace("'", "''")
    return sagis_where(f"UPPER(PropAddress_Full) LIKE '{safe_street}%'")


def query_sagis_by_number_and_name(number: str, core: str) -> list[dict]:
    safe_core = core.replace("'", "''")
    return sagis_where(
        f"UPPER(PropAddress_Full) LIKE '{number} %' "
        f"AND UPPER(PropAddress_Full) LIKE '%{safe_core}%'"
    )


def pick_best_candidate(candidates: list[dict], normalized_street: str) -> dict | None:
    for attrs in candidates:
        prop_addr = re.sub(r"\s+", " ", clean_str(attrs.get("PropAddress_Full")).upper())
        if prop_addr == normalized_street:
            return attrs
    return candidates[0] if len(candidates) == 1 else None


def pick_single_parcel(candidates: list[dict]) -> dict | None:
    by_pin = {}
    for attrs in candidates:
        pin = clean_str(attrs.get("PIN"))
        if pin:
            by_pin.setdefault(pin, attrs)
    return next(iter(by_pin.values())) if len(by_pin) == 1 else None


def query_sagis_by_pin(pin: str) -> dict | None:
    safe_pin = pin.strip().replace("'", "''")
    features = sagis_where(f"PIN = '{safe_pin}'")
    return features[0] if features else None


def extract_building_sqft(attrs: dict) -> int | None:
    keys = (
        "Heated_SqFt",
        "HeatedSqFt",
        "Bldg_SqFt",
        "Building_SqFt",
        "Total_SqFt",
        "SqFt",
        "SQFT",
        "Area_SqFt",
    )
    for key in keys:
        parsed = parse_positive_int(attrs.get(key))
        if parsed is not None:
            return parsed
    return None


def lookup_existing_pin(listing_id) -> str:
    res = (
        supabase.table("listing_properties")
        .select("property_id, properties(parcel_id)")
        .eq("listing_id", listing_id)
        .execute()
    )
    for link in res.data or []:
        prop = link.get("properties")
        if isinstance(prop, list):
            prop = prop[0] if prop else None
        pin = clean_str(prop.get("parcel_id")) if isinstance(prop, dict) else ""
        if pin:
            return pin
    return ""


def main():
    county_res = (
        supabase.table("counties")
        .select("id")
        .eq("slug", "chatham")
        .single()
        .execute()
    )
    chatham_id = county_res.data["id"]

    listings_res = (
        supabase.table("listings")
        .select("id, address")
        .eq("county_id", chatham_id)
        .execute()
    )
    listings = listings_res.data or []
    print(f"Found {len(listings)} Chatham County listings to process.")

    matched = 0
    fallback_matched = 0
    unmatched = 0
    errors = 0
    retrieved_date = datetime.now(timezone.utc).date().isoformat()

    for idx, row in enumerate(listings, 1):
        listing_id = row["id"]
        raw_addr = clean_str(row.get("address"))

        attrs = None
        used_fallback = False
        try:
            existing_pin = lookup_existing_pin(listing_id)
            if existing_pin:
                attrs = query_sagis_by_pin(existing_pin)
            if not attrs and raw_addr:
                street = normalize_street(raw_addr)
                if street:
                    candidates = query_sagis_by_address(street)
                    attrs = pick_best_candidate(candidates, street)
                    if not attrs:
                        number, core = split_street(street)
                        if number and core:
                            fallback = query_sagis_by_number_and_name(number, core)
                            attrs = pick_single_parcel(fallback)
                            used_fallback = attrs is not None
        except Exception as exc:
            errors += 1
            print(f"[{idx}/{len(listings)}] Error querying '{raw_addr}': {exc}")
            time.sleep(0.5)
            continue

        pin = clean_str(attrs.get("PIN")) if attrs else ""
        if not attrs or not pin:
            unmatched += 1
            print(f"[{idx}/{len(listings)}] UNMATCHED: {raw_addr}")
            time.sleep(0.25)
            continue

        year_built = parse_positive_int(attrs.get("YearBuilt")) or parse_positive_int(
            attrs.get("Effective_YB")
        )
        owner_1 = clean_str(attrs.get("Owner"))
        owner_2 = clean_str(attrs.get("Owner2"))
        owner_of_record = " / ".join(p for p in (owner_1, owner_2) if p) or None

        prop_payload = {
            "county_id": chatham_id,
            "parcel_id": pin,
            "address": clean_str(attrs.get("PropAddress_Full")) or raw_addr,
            "zoning_code": None,
            "year_built": year_built,
            "building_sqft": extract_building_sqft(attrs),
            "lot_acres": parse_positive_float(attrs.get("Acres")),
            "property_type": None,
            "owner_of_record": owner_of_record,
            "source_url": f"{SAGIS_QUERY_URL}?where=PIN%3D%27{pin}%27&outFields=*&f=json",
            "retrieved_at": retrieved_date,
        }

        try:
            upsert_res = (
                supabase.table("properties")
                .upsert(prop_payload, on_conflict="county_id,parcel_id")
                .execute()
            )
            if not upsert_res.data:
                raise RuntimeError("Upsert returned no rows")
            prop_id = upsert_res.data[0]["id"]

            supabase.table("listing_properties").upsert(
                {"listing_id": listing_id, "property_id": prop_id},
                on_conflict="listing_id,property_id",
                ignore_duplicates=True,
            ).execute()
        except Exception as exc:
            errors += 1
            print(f"[{idx}/{len(listings)}] DB error for PIN {pin} ('{raw_addr}'): {exc}")
            time.sleep(0.5)
            continue

        matched += 1
        if used_fallback:
            fallback_matched += 1
            print(
                f"[{idx}/{len(listings)}] MATCHED (fallback) PIN {pin} "
                f"<- {raw_addr} => SAGIS: {prop_payload['address']}"
            )
        else:
            print(f"[{idx}/{len(listings)}] MATCHED PIN {pin} <- {raw_addr}")
        time.sleep(0.25)

    print(
        f"\nDone. Matched: {matched} (fallback: {fallback_matched}) | "
        f"Unmatched: {unmatched} | Errors: {errors}"
    )

    if errors > 0 and matched == 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
