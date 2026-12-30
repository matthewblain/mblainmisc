"""Backfill QBO Customer Notes with a JSON metadata dict mapping Givebutter Contact IDs.

Reads a CSV with headers `QBO_ID` and `Givebutter_ID` and merges
`{<lookup_key>: <gb_contact_id>}` into each target QBO Customer's `Notes`
field using a full-entity QBO update (preserving all existing customer fields
and `SyncToken`).

Prerequisites:
    uv add intuit-oauth keyring requests

Required Environment Variables (QBO, managed via qbo_auth.py):
    QBO_CLIENT_ID       Intuit Developer App Client ID
    QBO_CLIENT_SECRET   Intuit Developer App Client Secret
    QBO_REALM_ID        QuickBooks Online Company ID (if not already in keyring)
    QBO_ENV             'sandbox' or 'production' (defaults to 'sandbox')

Usage (Windows CMD):
    :: Dry-run (fetches QBO customers, no QBO writes)
    uv run python qbo_set_customer_notes_gb_id.py ^
        --input-csv qbo_to_gb_contacts.csv ^
        --grantee-id-lookup-key CAMTB_GB_ID ^
        --dry-run

    :: Live update in QBO
    uv run python qbo_set_customer_notes_gb_id.py ^
        --input-csv qbo_to_gb_contacts.csv ^
        --grantee-id-lookup-key CAMTB_GB_ID
        
Author: Gemini on prompting of mblain.
"""

import argparse
import csv
import json
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

import requests

from qbo_auth import get_qbo_session

_JSON_BLOCK_RE = re.compile(r"\{[^{}]*\}")


def qbo_headers(access_token: str) -> Dict[str, str]:
    """Returns standard headers for QBO JSON API requests."""
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def qbo_query_all(
    base_url: str,
    realm_id: str,
    access_token: str,
    entity: str,
    where_clause: str = "",
    page_size: int = 500,
) -> List[Dict[str, Any]]:
    """Paginates through a QBO Query endpoint and returns all matching entities."""
    results: List[Dict[str, Any]] = []
    start_pos = 1

    while True:
        sql = f"SELECT * FROM {entity}"
        if where_clause:
            sql += f" WHERE {where_clause}"
        sql += f" STARTPOSITION {start_pos} MAXRESULTS {page_size}"

        resp = requests.get(
            f"{base_url}/{realm_id}/query",
            headers=qbo_headers(access_token),
            params={"query": sql},
            timeout=30,
        )
        resp.raise_for_status()
        batch = resp.json().get("QueryResponse", {}).get(entity, [])
        if not batch:
            break
        results.extend(batch)
        if len(batch) < page_size:
            break
        start_pos += len(batch)

    return results


def fetch_customers_map(
    base_url: str, realm_id: str, access_token: str
) -> Dict[str, Dict[str, Any]]:
    """Fetches QBO Customers (including inactive) keyed by Id string."""
    customers = qbo_query_all(
        base_url,
        realm_id,
        access_token,
        "Customer",
        where_clause="Active IN (true, false)",
    )
    return {str(c["Id"]): c for c in customers if "Id" in c}


def extract_notes_meta(notes: Optional[str]) -> Dict[str, Any]:
    """Extracts the last JSON object embedded in a QBO Customer Notes field."""
    if not notes:
        return {}
    matches = _JSON_BLOCK_RE.findall(notes)
    for raw in reversed(matches):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return {}


def upsert_notes_meta(notes: Optional[str], updates: Dict[str, Any]) -> str:
    """Merges updates into the trailing JSON dict while preserving prose notes."""
    text = (notes or "").strip()
    existing = extract_notes_meta(text)
    merged = {**existing, **updates}
    encoded = json.dumps(merged, separators=(",", ":"), sort_keys=True)

    matches = list(_JSON_BLOCK_RE.finditer(text))
    for match in reversed(matches):
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                prefix = text[: match.start()]
                suffix = text[match.end() :]
                parts = [p for p in (prefix, encoded, suffix) if p]
                return "".join(parts)
        except json.JSONDecodeError:
            continue

    return f"{text}\n{encoded}" if text else encoded


def read_mapping_csv(csv_path: str) -> List[Tuple[str, str]]:
    """Reads (QBO_ID, Givebutter_ID) pairs from a CSV with required headers."""
    rows: List[Tuple[str, str]] = []
    with open(csv_path, mode="r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = set(reader.fieldnames or [])
        required = {"QBO_ID", "Givebutter_ID"}
        if not required.issubset(fieldnames):
            missing = sorted(required - fieldnames)
            raise ValueError(
                f"CSV missing required header(s): {', '.join(missing)}. "
                f"Found: {reader.fieldnames}"
            )
        for line_num, row in enumerate(reader, start=2):
            qbo_id = (row.get("QBO_ID") or "").strip()
            gb_id = (row.get("Givebutter_ID") or "").strip()
            if not qbo_id and not gb_id:
                continue
            if not qbo_id or not gb_id:
                raise ValueError(
                    f"CSV row {line_num} missing required ID: QBO_ID={qbo_id!r}, Givebutter_ID={gb_id!r}"
                )
            rows.append((qbo_id, gb_id))
    return rows


def update_qbo_customer_notes(
    base_url: str,
    realm_id: str,
    access_token: str,
    customer: Dict[str, Any],
    new_notes: str,
    updates: Dict[str, Any],
    max_retries: int = 2,
) -> Dict[str, Any]:
    """Updates QBO Customer.Notes using full-entity POST with SyncToken retry."""
    payload = dict(customer)
    payload["Notes"] = new_notes
    url = f"{base_url}/{realm_id}/customer"

    for attempt in range(max_retries + 1):
        resp = requests.post(
            url,
            headers=qbo_headers(access_token),
            json=payload,
            timeout=30,
        )
        if (
            resp.status_code == 400
            and "Stale Object Error" in resp.text
            and attempt < max_retries
        ):
            cid = str(customer["Id"])
            fresh = requests.get(
                f"{base_url}/{realm_id}/customer/{cid}",
                headers=qbo_headers(access_token),
                timeout=30,
            )
            fresh.raise_for_status()
            latest = fresh.json().get("Customer", {})
            payload = dict(latest)
            payload["Notes"] = upsert_notes_meta(latest.get("Notes"), updates)
            continue
        resp.raise_for_status()
        return resp.json().get("Customer", {})

    raise RuntimeError(f"Exceeded retries updating QBO Customer {customer.get('Id')}.")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Write Givebutter Contact IDs into QBO Customer Notes JSON metadata."
    )
    parser.add_argument(
        "--input-csv",
        required=True,
        help="Path to CSV with headers QBO_ID and Givebutter_ID.",
    )
    parser.add_argument(
        "--grantee-id-lookup-key",
        default="CAMTB_GB_ID",
        help="JSON key stored in QBO Customer.Notes (default: CAMTB_GB_ID).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check mappings and print planned Notes changes without updating QBO.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    try:
        mappings = read_mapping_csv(args.input_csv)
        if not mappings:
            print("[WARN] No mappings found in input CSV.")
            return

        # Deduplicate while preserving order; fail loudly on conflicting IDs.
        deduped: Dict[str, str] = {}
        for qbo_cid, gb_contact_id in mappings:
            if qbo_cid in deduped and deduped[qbo_cid] != gb_contact_id:
                raise ValueError(
                    f"Conflicting Givebutter Contact IDs for QBO Customer {qbo_cid}: "
                    f"{deduped[qbo_cid]} vs {gb_contact_id}"
                )
            deduped[qbo_cid] = gb_contact_id

        base_url, realm_id, access_token = get_qbo_session()
        print("Fetching QBO Customers...")
        customers_map = fetch_customers_map(base_url, realm_id, access_token)

        updated = 0
        unchanged = 0
        errors = 0

        for qbo_cid, gb_contact_id in deduped.items():
            cust = customers_map.get(qbo_cid)
            if not cust:
                print(
                    f"[ERROR] QBO Customer Id={qbo_cid} not found.",
                    file=sys.stderr,
                )
                errors += 1
                continue
            
            display_name = (
                cust.get("DisplayName") or cust.get("FullyQualifiedName") or qbo_cid
            )
            
            if gb_contact_id == "#N/A":
                print(
                    f"[ERROR] Customer {qbo_cid} ({display_name}) has GB id #N/A."
                )
                errors += 1
                continue

            updates = {args.grantee_id_lookup_key: gb_contact_id}
            old_notes = cust.get("Notes") or ""
            new_notes = upsert_notes_meta(old_notes, updates)


            if new_notes == old_notes:
                print(
                    f"[SKIP] Customer {qbo_cid} ({display_name}) already has "
                    f"{args.grantee_id_lookup_key}={gb_contact_id}."
                )
                unchanged += 1
                continue

            if args.dry_run:
                print(
                    f"[DRY-RUN] Customer {qbo_cid} ({display_name}) <- "
                    f"{args.grantee_id_lookup_key}={gb_contact_id}"
                )
                print("OLD: " + old_notes)
                print("NEW: " + new_notes)
                updated += 1
                continue

            try:
                saved = update_qbo_customer_notes(
                    base_url, realm_id, access_token, cust, new_notes, updates
                )
                customers_map[qbo_cid] = saved
                print(
                    f"[OK] Updated Customer {qbo_cid} ({display_name}) <- "
                    f"{args.grantee_id_lookup_key}={gb_contact_id}"
                )
                updated += 1
            except requests.RequestException as exc:
                detail = (
                    exc.response.text
                    if getattr(exc, "response", None) is not None
                    else str(exc)
                )
                print(
                    f"[ERROR] Failed updating Customer {qbo_cid}: {detail}",
                    file=sys.stderr,
                )
                errors += 1

        print(
            f"Done: {updated} {'would update' if args.dry_run else 'updated'}, "
            f"{unchanged} unchanged, {errors} errors."
        )
        if errors:
            sys.exit(1)

    except (KeyError, ValueError, RuntimeError, FileNotFoundError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
    except requests.HTTPError as exc:
        detail = exc.response.text if exc.response is not None else str(exc)
        print(f"[API ERROR] {detail}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
