import json
import os
import sys
import time
import httpx

SERVICE_URL = "https://pub.sagis.org/arcgis/rest/services/OpenData/Parcels/MapServer"


def get_json_with_retry(client: httpx.Client, url: str, params: dict, max_retries: int = 4) -> dict:
    for attempt in range(max_retries):
        try:
            resp = client.get(url, params=params)
            if resp.status_code in (429, 500, 502, 503, 504):
                raise httpx.HTTPStatusError(
                    f"Transient HTTP {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            if attempt == max_retries - 1:
                raise
            sleep_sec = 2 ** attempt
            print(f"[retry {attempt + 1}/{max_retries}] {exc} — sleeping {sleep_sec}s", file=sys.stderr)
            time.sleep(sleep_sec)
    raise RuntimeError("Exhausted retries")


def main() -> None:
    layer_id = os.getenv("SAGIS_LAYER_ID", "27").strip() or "27"
    where_clause = os.getenv("SAGIS_WHERE", "1=1").strip() or "1=1"
    limit = int(os.getenv("SAGIS_LIMIT", "5"))

    headers = {
        "User-Agent": "GCM-912-Pipeline/1.0 (Chatham County Public Data Sync)"
    }

    with httpx.Client(timeout=30.0, headers=headers, follow_redirects=True) as client:
        # 1. List available layers on OpenData/Parcels/MapServer
        meta = get_json_with_retry(client, SERVICE_URL, {"f": "json"})
        layers = meta.get("layers", [])
        print("=== Available SAGIS Parcels Layers ===")
        for lyr in layers:
            print(f"  ID {lyr.get('id')}: {lyr.get('name')}")

        # 2. Query sample features from target layer
        query_url = f"{SERVICE_URL}/{layer_id}/query"
        params = {
            "where": where_clause,
            "outFields": "*",
            "returnGeometry": "true",
            "outSR": "4326",
            "resultRecordCount": str(limit),
            "resultOffset": "0",
            "f": "json",
        }
        data = get_json_with_retry(client, query_url, params)

    if "error" in data:
        print("\nArcGIS returned an error:", json.dumps(data["error"], indent=2), file=sys.stderr)
        sys.exit(1)

    print(f"\n=== Layer {layer_id} Field Definitions ===")
    for field in data.get("fields", []):
        print(f"  {field.get('name')} ({field.get('type')}) — alias: {field.get('alias')}")

    features = data.get("features", [])
    print(f"\n=== Sample Records Returned: {len(features)} ===")
    if features:
        print(json.dumps(features[0].get("attributes", {}), indent=2))

    with open("sagis_sample.json", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    print("\nSaved full response to sagis_sample.json")


if __name__ == "__main__":
    main()
  
