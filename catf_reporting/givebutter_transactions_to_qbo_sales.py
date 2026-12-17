"""Givebutter Transactions to QuickBooks Online SalesReceipt Importer.

Reads a Givebutter transaction CSV export and creates multi-line SalesReceipt
records directly in QuickBooks Online via the QBO Accounting API.

Prerequisites:
    pip install intuit-oauth requests

Required Environment Variables:
    QBO_CLIENT_ID       Intuit Developer App Client ID
    QBO_CLIENT_SECRET   Intuit Developer App Client Secret
    QBO_REFRESH_TOKEN   OAuth2 Refresh Token for the target QBO company
    QBO_REALM_ID        QuickBooks Online Company ID (Realm ID)
    QBO_ENV             'sandbox' or 'production' (defaults to 'sandbox')

Usage:
    python givebutter_to_qbo_sales.py <input_givebutter.csv>
    
    
Author: Gemini promoted by mblain 17dec2026.
"""

import csv
from datetime import datetime
from decimal import Decimal, InvalidOperation
import os
import sys

from intuitlib.client import AuthClient
import requests


# --- QBO Configuration Constants ---
DEPOSIT_TO_ACCOUNT_REF = {
    "value": "4",  # TODO: Replace with your Undeposited Funds or clearing account ID
    "name": "Undeposited Funds",
}

FUND_ITEM_MAP_MAP = {
    "sandbox": {
        "CAMTBImpactFund": {
            "value": "23",
            "name": "The CAMTB Impact Fund",
        },
        "TeenAmbassador": {
            "value": "25",
            "name": "The Teen Ambassador Fund",
        },
        "Unrestricted": {
            "value": "26",  # TODO: Replace with actual QBO Item ID
            "name": "Unrestricted Donation",
        },
    },
    "production": {
        "CAMTBImpactFund": {
            "value": "",  # TODO: Fill this in
            "name": "The CAMTB Impact Fund",
        },
        "TeenAmbassador": {
            "value": "",  # TODO: Fill this in
            "name": "The Teen Ambassador Fund",
        },
        "Unrestricted": {
            "value": "",  # TODO: Fill this in
            "name": "Unrestricted Donation",
        },
    },
}

FUND_ITEM_MAP = FUND_ITEM_MAP_MAP[os.environ.get("QBO_ENV", "sandbox").lower()]

DEFAULT_FUND_CODE = "Unrestricted"

MEMO_FIELDS = [
    "Reference Number",
    "Campaign Title",
    "Fund Name",
    "Appeal Name",
    "Frequency",
    "Method",
    "Email",
    "Public Message",
    "Internal Note",
    "Fee",
    "Fee Covered",
]

QBO_BASE_URLS = {
    "sandbox": "https://sandbox-quickbooks.api.intuit.com/v3/company",
    "production": "https://quickbooks.api.intuit.com/v3/company",
}


def get_qbo_access_token():
    """Refreshes and returns a short-lived QBO OAuth2 access token."""
    env = os.environ.get("QBO_ENV", "sandbox").lower()
    auth_client = AuthClient(
        client_id=os.environ["QBO_CLIENT_ID"],
        client_secret=os.environ["QBO_CLIENT_SECRET"],
        redirect_uri="https://developer.intuit.com/v2/OAuth2Playground/RedirectUrl",
        environment=env,
    )
    auth_client.refresh(refresh_token=os.environ["QBO_REFRESH_TOKEN"])
    return auth_client.access_token, os.environ["QBO_REALM_ID"], env


def parse_decimal(val):
    """Safely parses a numeric string into a Decimal, defaulting to 0.00."""
    cleaned = (val or "").strip().replace("$", "").replace(",", "")
    if not cleaned:
        return Decimal("0")
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return Decimal("0")


def format_iso_date(date_str):
    """Converts Givebutter UTC timestamps to QBO API ISO date (YYYY-MM-DD)."""
    val = (date_str or "").strip()
    if not val:
        return ""
    date_part = val.split("T")[0].split(" ")[0]
    try:
        dt = datetime.strptime(date_part, "%Y-%m-%d")
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return val


def build_memo(row):
    """Combines populated metadata fields into a semicolon-delimited memo."""
    parts = []
    for field in MEMO_FIELDS:
        val = (row.get(field) or "").strip()
        if val:
            parts.append(f"{field}: {val}")
    return "; ".join(parts)


def get_item_ref(fund_code, ref_num=""):
    """Resolves a Givebutter Fund Code to its QBO ItemRef dict."""
    code = (fund_code or "").strip()
    if code in FUND_ITEM_MAP:
        return FUND_ITEM_MAP[code]

    if code:
        print(
            f"Warning: Unmapped Fund Code '{code}' on transaction '{ref_num}'; "
            f"defaulting to '{DEFAULT_FUND_CODE}'.",
            file=sys.stderr,
        )
    return FUND_ITEM_MAP[DEFAULT_FUND_CODE]


def build_sales_receipt_payload(row):
    """Builds a QBO SalesReceipt JSON payload from a Givebutter CSV row."""
    ref_num = (row.get("Reference Number") or "").strip()
    customer_id = (row.get("Contact External ID") or "").strip()
    if not customer_id:
        print(
            f"Warning: Skipping transaction '{ref_num}' (missing Contact External ID).",
            file=sys.stderr,
        )
        return None

    amount = parse_decimal(row.get("Amount"))
    fee_covered = parse_decimal(row.get("Fee Covered"))
    item_ref = get_item_ref(row.get("Fund Code"), ref_num)

    lines = []
    if amount > 0:
        lines.append(
            {
                "DetailType": "SalesItemLineDetail",
                "Amount": float(amount.quantize(Decimal("0.01"))),
                "Description": "Donation",
                "SalesItemLineDetail": {
                    "ItemRef": item_ref,
                    "Qty": 1,
                    "UnitPrice": float(amount.quantize(Decimal("0.01"))),
                },
            }
        )

    if fee_covered > 0:
        lines.append(
            {
                "DetailType": "SalesItemLineDetail",
                "Amount": float(fee_covered.quantize(Decimal("0.01"))),
                "Description": "Fee Covered",
                "SalesItemLineDetail": {
                    "ItemRef": item_ref,
                    "Qty": 1,
                    "UnitPrice": float(fee_covered.quantize(Decimal("0.01"))),
                },
            }
        )

    if not lines:
        return None

    raw_date = (
        row.get("Payment Captured (UTC)") or row.get("Transaction Date (UTC)") or ""
    )

    return {
        "DocNumber": f"givebutter-{ref_num}"[:21] if ref_num else "",
        "TxnDate": format_iso_date(raw_date),
        "CustomerRef": {"value": customer_id},
        "DepositToAccountRef": DEPOSIT_TO_ACCOUNT_REF,
        "PrivateNote": build_memo(row),
        "Line": lines,
    }


def qbo_headers(access_token):
    """Returns standard headers for QBO JSON API requests."""
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def sales_receipt_exists(base_url, realm_id, access_token, doc_number):
    """Checks whether a SalesReceipt with the given DocNumber already exists."""
    if not doc_number:
        return False
    sql = f"SELECT Id FROM SalesReceipt WHERE DocNumber = '{doc_number}'"
    resp = requests.get(
        f"{base_url}/{realm_id}/query",
        headers=qbo_headers(access_token),
        params={"query": sql},
        timeout=30,
    )
    resp.raise_for_status()
    return bool(resp.json().get("QueryResponse", {}).get("SalesReceipt"))


def create_sales_receipt(base_url, realm_id, access_token, payload):
    """Posts a new SalesReceipt payload to QuickBooks Online."""
    resp = requests.post(
        f"{base_url}/{realm_id}/salesreceipt",
        headers=qbo_headers(access_token),
        json=payload,
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["SalesReceipt"]


def process_givebutter_to_qbo(input_file):
    """Reads a Givebutter CSV export and creates SalesReceipts in QBO."""
    access_token, realm_id, env = get_qbo_access_token()
    base_url = QBO_BASE_URLS[env]

    created = 0
    skipped = 0

    try:
        with open(input_file, mode="r", encoding="utf-8-sig") as infile:
            reader = csv.DictReader(infile)
            for row in reader:
                if not row or not any((v or "").strip() for v in row.values()):
                    continue

                status = (row.get("Status Friendly") or "").strip().lower()
                if status and status not in ("succeeded", "paid", "completed"):
                    skipped += 1
                    continue

                payload = build_sales_receipt_payload(row)
                if not payload:
                    skipped += 1
                    continue

                doc_num = payload["DocNumber"]
                if sales_receipt_exists(base_url, realm_id, access_token, doc_num):
                    print(f"Skipping duplicate DocNumber '{doc_num}'.")
                    skipped += 1
                    continue

                receipt = create_sales_receipt(
                    base_url, realm_id, access_token, payload
                )
                print(
                    f"Created SalesReceipt Id={receipt['Id']} "
                    f"DocNumber='{doc_num}' Total={receipt['TotalAmt']}"
                )
                created += 1

        print(f"Done. Created: {created}, Skipped: {skipped}.")

    except FileNotFoundError:
        print(f"Error: The file '{input_file}' was not found.", file=sys.stderr)
        sys.exit(1)
    except requests.HTTPError as e:
        print(
            f"QBO API Error: {e.response.status_code} - {e.response.text}",
            file=sys.stderr,
        )
        sys.exit(1)


def main():
    """Entry point for CLI execution."""
    if len(sys.argv) != 2:
        print(
            "Usage: python givebutter_to_qbo_sales.py <input_csv>",
            file=sys.stderr,
        )
        sys.exit(1)

    process_givebutter_to_qbo(sys.argv[1])


if __name__ == "__main__":
    main()
