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


def clean_str(val) -> str:
    return str(val).strip() if val is not None else ""


def normalize_street(addr: str) -> str:
    street = addr.split(",")[0].strip().upper()
    street = re.sub(r"\s+(UNIT|STE|SUITE|APT|BLDG|#).*$", "", street)
    return re.sub(r"\s+", " ", street)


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


def print_code_domains() -> None:
    try:
        meta_url = SAGIS_QUERY_URL.rsplit("/query", 1)[0] + "?f=json"
        resp = requests.get(meta_url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        for field in resp.json().get("fields", []):
            if field.get("name") not in ("Commercial_Cat", "Property_Use"):
                continue
            coded = (field.get("domain") or {}).get("codedValues") or []
            if not coded:
                print(f"Domain for {field['name']}: none published")
                continue
            print(f"Domain for {field['name']}: {len(coded)} codes")
            for cv in coded:
                print(f"  {cv.get('code')} = {cv.get('name')}")
    except Exception as exc:
        print(f"Could not read code domains: {exc}")


def query_sagis_by_address(street: str) -> list[dict]:
    safe_street = street.replace("'", "''")
    params = {
        "where": f"UPPER(PropAddress_Full) LIKE '{safe_street}%'",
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


def pick_best_candidate(candidates: list[dict], normalized_street: str) -> dict | None:
    for attrs in candidates:
        prop_addr = re.sub(r"\s+", " ", clean_str(attrs.get("PropAddress_Full")).upper())
        if prop_addr == normalized_street:
            return attrs
    return candidates[0] if len(candidates) == 1 else None


def query_sagis_by_pin(pin: str) -> dict | None:
    safe_pin = pin.strip().replace("'", "''")
    params = {
        "where": f"PIN = '{safe_pin}'",
        "outFields": "*",
        "returnGeometry": "false",
        "f": "json",
    }
    resp = requests.get(SAGIS_QUERY_URL, params=params, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if "error" in data:
        raise RuntimeError(f"SAGIS API error: {data['error']}")
    features = data.get("features", [])
    return features[0].get("attributes") if features else None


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
    print_code_domains()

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
    unmatched = 0
    errors = 0
    keys_printed = False
    retrieved_date = datetime.now(timezone.utc).date().isoformat()

    for idx, row in enumerate(listings, 1):
        listing_id = row["id"]
        raw_addr = clean_str(row.get("address"))

        attrs = None
        try:
            existing_pin = lookup_existing_pin(listing_id)
            if existing_pin:
                attrs = query_sagis_by_pin(existing_pin)
            if not attrs and raw_addr:
                street = normalize_street(raw_addr)
                if street:
                    candidates = query_sagis_by_address(street)
                    attrs = pick_best_candidate(candidates, street)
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

        if not keys_printed:
            print(f"SAGIS attribute keys (first match): {sorted(attrs.keys())}")
            keys_printed = True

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
            "zoning_code": clean_str(attrs.get("Property_Use")) or None,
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
        print(f"[{idx}/{len(listings)}] MATCHED PIN {pin} <- {raw_addr}")
        time.sleep(0.25)

    print(f"\nDone. Matched: {matched} | Unmatched: {unmatched} | Errors: {errors}")

    if errors > 0 and matched == 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
