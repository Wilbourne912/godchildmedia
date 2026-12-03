import os
import re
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
    "https://pubgis.sagis.org/arcgis/rest/services/"
    "OpenData/OpenData_All/MapServer/27/query"
)

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; GCM-Sync/1.0)"}

def clean_str(val) -> str:
    return str(val).strip() if val is not None else ""

def normalize_street(addr: str) -> str:
    street = addr.split(",")[0].strip().upper()
    street = re.sub(r"\s+(UNIT|STE|SUITE|APT|#).*$", "", street)
    return re.sub(r"\s+", " ", street)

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
    return [f["attributes"] for f in data.get("features", [])]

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
    features = data.get("features", [])
    return features[0]["attributes"] if features else None

def extract_building_sqft(attrs: dict) -> int | None:
    for key in ("Heated_SqFt", "HeatedSqFt", "Bldg_SqFt", "Total_SqFt", "SqFt", "SQFT"):
        val = attrs.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return int(round(val))
    return None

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
        .select("id, address, parcel_id, property_id")
        .eq("county_id", chatham_id)
        .execute()
    )
    listings = listings_res.data or []
    print(f"Found {len(listings)} Chatham County listings to process.")

    matched = 0
    unmatched = 0
    retrieved_date = datetime.now(timezone.utc).date().isoformat()

    for idx, row in enumerate(listings, 1):
        listing_id = row["id"]
        raw_addr = clean_str(row.get("address"))
        existing_pin = clean_str(row.get("parcel_id"))

        attrs = None
        try:
            if existing_pin:
                attrs = query_sagis_by_pin(existing_pin)
            if not attrs and raw_addr:
                street = normalize_street(raw_addr)
                if street:
                    candidates = query_sagis_by_address(street)
                    if candidates:
                        attrs = candidates[0]
        except Exception as exc:
            print(f"[{idx}/{len(listings)}] Error querying '{raw_addr}': {exc}")
            time.sleep(0.5)
            continue

        if not attrs or not clean_str(attrs.get("PIN")):
            unmatched += 1
            print(f"[{idx}/{len(listings)}] UNMATCHED: {raw_addr}")
            time.sleep(0.25)
            continue

        pin = clean_str(attrs["PIN"])
        year_built = attrs.get("YearBuilt") or attrs.get("Effective_YB")
        owner_1 = clean_str(attrs.get("Owner"))
        owner_2 = clean_str(attrs.get("Owner2"))
        owner_of_record = " / ".join(p for p in (owner_1, owner_2) if p) or None

        prop_payload = {
            "county_id": chatham_id,
            "parcel_id": pin,
            "address": clean_str(attrs.get("PropAddress_Full")) or raw_addr,
            "zoning_code": clean_str(attrs.get("Property_Use")) or None,
            "year_built": year_built if isinstance(year_built, int) and year_built > 0 else None,
            "building_sqft": extract_building_sqft(attrs),
            "lot_acres": attrs.get("Acres"),
            "property_type": clean_str(attrs.get("Commercial_Cat") or attrs.get("Land_Use_1")) or None,
            "owner_of_record": owner_of_record,
            "source_url": f"{SAGIS_QUERY_URL}?where=PIN%3D%27{pin}%27&outFields=*&f=json",
            "retrieved_at": retrieved_date,
        }

        upsert_res = (
            supabase.table("properties")
            .upsert(prop_payload, on_conflict="county_id,parcel_id")
            .execute()
        )
        prop_id = upsert_res.data[0]["id"]

        supabase.table("listings").update({
            "parcel_id": pin,
            "property_id": prop_id,
        }).eq("id", listing_id).execute()

        matched += 1
        print(f"[{idx}/{len(listings)}] MATCHED PIN {pin} <- {raw_addr}")
        time.sleep(0.25)

    print(f"\nDone. Matched: {matched} | Unmatched: {unmatched}")

if __name__ == "__main__":
    main()
          
