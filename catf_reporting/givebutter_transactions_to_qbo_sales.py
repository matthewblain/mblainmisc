"""Givebutter to QuickBooks Online API Importer (SalesReceipts & Deposits).

Reads Givebutter transaction and payout CSV exports and creates corresponding
multi-line SalesReceipt records and linked Deposit batches directly in
QuickBooks Online via the QBO Accounting API.

Prerequisites:
    pip install intuit-oauth requests

Required Environment Variables:
    QBO_CLIENT_ID       Intuit Developer App Client ID
    QBO_CLIENT_SECRET   Intuit Developer App Client Secret
    QBO_REFRESH_TOKEN   OAuth2 Refresh Token for the target QBO company
    QBO_REALM_ID        QuickBooks Online Company ID (Realm ID)
    QBO_ENV             'sandbox' or 'production' (defaults to 'sandbox')

Usage:
    # Dry-run both transactions and payouts (prints JSON payloads only)
    python givebutter_transactions_to_qbo_sales.py --sales-receipts tx.csv --payouts payouts.csv --dry-run

    # Create SalesReceipts only (create missing QBO Customers first)
    python givebutter_transactions_to_qbo_sales.py --sales-receipts tx.csv --create-customers

    # Create Deposits only (links existing SalesReceipts in QBO)
    python givebutter_transactions_to_qbo_sales.py --payouts payouts.csv

    # Run full pipeline: create SalesReceipts, then create Deposits
    python givebutter_transactions_to_qbo_sales.py --sales-receipts tx.csv --payouts payouts.csv --create-customers

Author: Gemini at the prompting (and testing) of mblain.
"""

import argparse
from collections import defaultdict
import csv
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
import os
import sys

from intuitlib.client import AuthClient
import requests

__author__ = "CAMTB"
__version__ = "2.1.0"

# --- QBO Configuration Constants ---
if os.environ.get("QBO_ENV", "sandbox").lower() == "sandbox":
    DEPOSIT_TO_ACCOUNT_REF = {
        "value": "4",
        "name": "Undeposited Funds",
    }

    GIVEBUTTER_FUNDS_ACCOUNT_REF = {
        "value": "1150040000",
        "name": "Givebutter Funds",
    }

    FEES_EXPENSE_ACCOUNT_REF = {
        "value": "1150040001",
        "name": "Givebutter Fees",
    }

    GIVEBUTTER_VENDOR_REF = {
        "value": "63",
        "type": "VENDOR",
    }

    FUND_ITEM_MAP = {
        "CAMTBImpactFund": {
            "value": "23",
            "name": "The CAMTB Impact Fund",
        },
        "TeenAmbassador": {
            "value": "25",
            "name": "The Teen Ambassador Fund",
        },
        "Unrestricted": {
            "value": "26",
            "name": "Unrestricted Donation",
        },
    }
else:
    DEPOSIT_TO_ACCOUNT_REF = {
        "value": "32",
        "name": "Payments to Deposit",
    }

    GIVEBUTTER_FUNDS_ACCOUNT_REF = {
        "value": "1150040005",
        "name": "GiveButter balance account",
    }

    FEES_EXPENSE_ACCOUNT_REF = {
        "value": "1150040006",
        "name": "Givebutter Fees",
    }

    GIVEBUTTER_VENDOR_REF = {
        "value": "63",
        "type": "VENDOR",
    }

    FUND_ITEM_MAP = {
        "CAMTBImpactFund": {
            "value": "9",
            "name": "The CAMTB Impact Fund",
        },
        "TeenAmbassador": {
            "value": "16",
            "name": "The Teen Ambassador Fund",
        },
        "Unrestricted": {
            "value": "11",
            "name": "Unrestricted Donation",
        },
    }

DEFAULT_FUND_CODE = "Unrestricted"

CONTACT_INFO_COLUMNS = [
    "Contact ID",
    "Contact External ID",
    "Contact First Name",
    "Contact Last Name",
    "Contact Preferred First Name",
    "Contact Type",
    "Contact Company Name",
    "Contact Email",
    "Contact Phone",
    "Contact Address Line 1",
    "Contact Address Line 2",
    "Contact City",
    "Contact State",
    "Contact Postal Code",
    "Contact Country",
]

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


def get_qbo_session():
    """Refreshes and returns (base_url, realm_id, access_token) for QBO."""
    env = os.environ.get("QBO_ENV", "sandbox").lower()
    if env not in QBO_BASE_URLS:
        raise ValueError(f"QBO_ENV must be 'sandbox' or 'production', got '{env}'.")

    auth_client = AuthClient(
        client_id=os.environ["QBO_CLIENT_ID"],
        client_secret=os.environ["QBO_CLIENT_SECRET"],
        redirect_uri="https://developer.intuit.com/v2/OAuth2Playground/RedirectUrl",
        environment=env,
    )
    auth_client.refresh(refresh_token=os.environ["QBO_REFRESH_TOKEN"])
    return QBO_BASE_URLS[env], os.environ["QBO_REALM_ID"], auth_client.access_token


def qbo_headers(access_token):
    """Returns standard headers for QBO JSON API requests."""
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def parse_decimal(val):
    """Safely parses a currency/numeric string into a Decimal."""
    cleaned = (val or "").strip().replace("$", "").replace(",", "")
    if not cleaned:
        return Decimal("0")
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return Decimal("0")


def format_iso_date(date_str):
    """Converts Givebutter UTC timestamps to QBO ISO date (YYYY-MM-DD)."""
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


def get_contact_info(row):
    """Extracts relevant Givebutter contact fields from a transaction row."""
    return {col: (row.get(col) or "").strip() for col in CONTACT_INFO_COLUMNS}


def find_customer_by_display_name(base_url, realm_id, access_token, display_name):
    """Returns QBO Customer Id if DisplayName already exists, else None."""
    if not display_name:
        return None
    safe_name = display_name.replace("'", "''")
    sql = f"SELECT Id FROM Customer WHERE DisplayName = '{safe_name}'"
    resp = requests.get(
        f"{base_url}/{realm_id}/query",
        headers=qbo_headers(access_token),
        params={"query": sql},
        timeout=30,
    )
    resp.raise_for_status()
    customers = resp.json().get("QueryResponse", {}).get("Customer", [])
    return str(customers[0]["Id"]) if customers else None


def build_customer_payload(contact_info):
    """Builds a QBO Customer JSON payload from get_contact_info() output."""
    first = contact_info.get("Contact First Name", "")
    last = contact_info.get("Contact Last Name", "")
    company = contact_info.get("Contact Company Name", "")
    email = contact_info.get("Contact Email", "")
    phone = contact_info.get("Contact Phone", "")
    contact_type = contact_info.get("Contact Type", "").lower()

    if company and contact_type == "organization":
        display_name = company
    else:
        display_name = f"{first} {last}".strip() or company or email

    payload = {"DisplayName": display_name[:500]}
    if first:
        payload["GivenName"] = first[:100]
    if last:
        payload["FamilyName"] = last[:100]
    if company:
        payload["CompanyName"] = company[:100]
    if email:
        payload["PrimaryEmailAddr"] = {"Address": email[:100]}
    if phone:
        payload["PrimaryPhone"] = {"FreeFormNumber": phone[:30]}

    bill_addr = {
        k: v
        for k, v in {
            "Line1": contact_info.get("Contact Address Line 1", ""),
            "Line2": contact_info.get("Contact Address Line 2", ""),
            "City": contact_info.get("Contact City", ""),
            "CountrySubDivisionCode": contact_info.get("Contact State", ""),
            "PostalCode": contact_info.get("Contact Postal Code", ""),
            "Country": contact_info.get("Contact Country", ""),
        }.items()
        if v
    }
    if bill_addr:
        payload["BillAddr"] = bill_addr

    return payload


def create_customer(base_url, realm_id, access_token, payload):
    """Posts a new Customer payload to QuickBooks Online."""
    resp = requests.post(
        f"{base_url}/{realm_id}/customer",
        headers=qbo_headers(access_token),
        json=payload,
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["Customer"]


def build_sales_receipt_payload(row, customer_id):
    """Builds a QBO SalesReceipt JSON payload from a Givebutter transaction row."""
    ref_num = (row.get("Reference Number") or "").strip()
    cust_id = (customer_id or "").strip()
    if not cust_id:
        return None

    amount = parse_decimal(row.get("Amount"))
    fee_covered = parse_decimal(row.get("Fee Covered"))
    item_ref = get_item_ref(row.get("Fund Code"), ref_num)

    lines = []
    if amount > 0:
        amt_float = float(amount.quantize(Decimal("0.01")))
        lines.append(
            {
                "DetailType": "SalesItemLineDetail",
                "Amount": amt_float,
                "Description": "Donation",
                "SalesItemLineDetail": {
                    "ItemRef": item_ref,
                    "Qty": 1,
                    "UnitPrice": amt_float,
                },
            }
        )

    if fee_covered > 0:
        fee_float = float(fee_covered.quantize(Decimal("0.01")))
        lines.append(
            {
                "DetailType": "SalesItemLineDetail",
                "Amount": fee_float,
                "Description": "Fee Covered",
                "SalesItemLineDetail": {
                    "ItemRef": item_ref,
                    "Qty": 1,
                    "UnitPrice": fee_float,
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
        "CustomerRef": {"value": cust_id},
        "DepositToAccountRef": DEPOSIT_TO_ACCOUNT_REF,
        "PrivateNote": build_memo(row),
        "Line": lines,
    }


def find_sales_receipt_by_doc_number(base_url, realm_id, access_token, doc_number):
    """Returns (Id, TotalAmt, private_note) for a SalesReceipt matching DocNumber."""
    if not doc_number:
        return None
    safe_doc = doc_number.replace("'", "''")
    sql = f"SELECT Id, TotalAmt, PrivateNote FROM SalesReceipt WHERE DocNumber = '{safe_doc}'"
    resp = requests.get(
        f"{base_url}/{realm_id}/query",
        headers=qbo_headers(access_token),
        params={"query": sql},
        timeout=30,
    )
    resp.raise_for_status()
    receipts = resp.json().get("QueryResponse", {}).get("SalesReceipt", [])
    if not receipts:
        return None
    r = receipts[0]
    return str(r["Id"]), float(r["TotalAmt"]), r.get("PrivateNote", "")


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


def process_sales_receipts(
    csv_file, qbo_session=None, dry_run=False, create_customers=False
):
    """Reads a Givebutter transaction CSV and creates SalesReceipts in QBO."""
    base_url, realm_id, access_token = qbo_session or (None, None, None)
    created = 0
    skipped = 0

    missing_customers = {}
    customer_id_map = {}

    with open(csv_file, mode="r", encoding="utf-8-sig") as infile:
        reader = csv.DictReader(infile)
        for row in reader:
            if not row or not any((v or "").strip() for v in row.values()):
                continue

            status = (row.get("Status Friendly") or "").strip().lower()
            if status and status not in ("succeeded", "paid", "completed"):
                skipped += 1
                continue

            ref_num = (row.get("Reference Number") or "").strip()

            tx_external_id = (row.get("Transaction External ID") or "").strip()
            if tx_external_id:
                print(
                    f"Note: Skipping transaction '{ref_num}'. Already has External ID {tx_external_id}.",
                    file=sys.stderr,
                )
                skipped += 1
                continue

            customer_id = (row.get("Contact External ID") or "").strip()
            contact_id = (row.get("Contact ID") or "").strip()

            if not customer_id and create_customers:
                if contact_id in customer_id_map:
                    customer_id = customer_id_map[contact_id]
                else:
                    contact_info = get_contact_info(row)
                    cust_payload = build_customer_payload(contact_info)
                    if dry_run:
                        print(f"[DRY RUN] Customer '{cust_payload['DisplayName']}':")
                        print(json.dumps(cust_payload, indent=2))
                        customer_id = f"<new:{contact_id}>"
                    else:
                        existing_id = find_customer_by_display_name(
                            base_url,
                            realm_id,
                            access_token,
                            cust_payload["DisplayName"],
                        )
                        if existing_id:
                            customer_id = existing_id
                            print(
                                f"Matched existing Customer Id={customer_id} "
                                f"DisplayName='{cust_payload['DisplayName']}'."
                            )
                        else:
                            cust = create_customer(
                                base_url, realm_id, access_token, cust_payload
                            )
                            customer_id = str(cust["Id"])
                            print(
                                f"Created Customer Id={customer_id} "
                                f"DisplayName='{cust['DisplayName']}'."
                            )
                    if contact_id:
                        customer_id_map[contact_id] = customer_id

            if not customer_id:
                print(
                    f"Warning: Skipping transaction '{ref_num}' (missing Contact External ID).",
                    file=sys.stderr,
                )
                skipped += 1
                key = contact_id or f"ref:{ref_num}"
                if key not in missing_customers:
                    missing_customers[key] = get_contact_info(row)
                continue

            payload = build_sales_receipt_payload(row, customer_id)
            if not payload:
                skipped += 1
                continue

            doc_num = payload["DocNumber"]
            if dry_run:
                print(f"[DRY RUN] SalesReceipt '{doc_num}':")
                print(json.dumps(payload, indent=2))
                created += 1
                continue

            if find_sales_receipt_by_doc_number(
                base_url, realm_id, access_token, doc_num
            ):
                print(f"Skipping duplicate SalesReceipt DocNumber='{doc_num}'.")
                skipped += 1
                continue

            receipt = create_sales_receipt(base_url, realm_id, access_token, payload)
            print(
                f"Created SalesReceipt Id={receipt['Id']} "
                f"DocNumber='{doc_num}' Total={receipt['TotalAmt']}"
            )
            created += 1

    print(f"SalesReceipts summary — Created/Previewed: {created}, Skipped: {skipped}.")
    if missing_customers:
        print(f"Missing Customer ID for {len(missing_customers)} customers.")
    return missing_customers, customer_id_map


def build_deposit_payload(txn_date, doc_numbers, fee_total, memo, qbo_session=None):
    """Builds a QBO Deposit payload linking full SalesReceipts (TxnLineId='0')."""
    base_url, realm_id, access_token = qbo_session or (None, None, None)
    lines = []

    for doc_num in doc_numbers:
        if qbo_session is None:
            lines.append(
                {
                    "Amount": None,
                    "DepositLineDetail": {"CheckNum": doc_num},
                    "LinkedTxn": [
                        {
                            "TxnId": f"<lookup:{doc_num}>",
                            "TxnType": "SalesReceipt",
                            "TxnLineId": "0",
                        }
                    ],
                }
            )
            continue

        match = find_sales_receipt_by_doc_number(
            base_url, realm_id, access_token, doc_num
        )
        if not match:
            print(
                f"Warning: SalesReceipt '{doc_num}' not found in QBO; skipping.",
                file=sys.stderr,
            )
            continue

        txn_id, total_amt, private_note = match
        line = {
            "Amount": total_amt,
            "DepositLineDetail": {"CheckNum": doc_num},
            "LinkedTxn": [
                {
                    "TxnId": txn_id,
                    "TxnType": "SalesReceipt",
                    "TxnLineId": "0",
                }
            ],
        }
        if private_note:
            line["Description"] = private_note
        lines.append(line)

    if not lines:
        return None

    if fee_total != Decimal("0"):
        lines.append(
            {
                "Amount": float(-abs(fee_total.quantize(Decimal("0.01")))),
                "DetailType": "DepositLineDetail",
                "Description": "Givebutter Fees",
                "DepositLineDetail": {
                    "AccountRef": FEES_EXPENSE_ACCOUNT_REF,
                    "Entity": GIVEBUTTER_VENDOR_REF,
                },
            }
        )

    return {
        "TxnDate": txn_date,
        "DepositToAccountRef": GIVEBUTTER_FUNDS_ACCOUNT_REF,
        "PrivateNote": memo,
        "Line": lines,
    }


def create_deposit(base_url, realm_id, access_token, payload):
    """Posts a new Deposit payload to QuickBooks Online."""
    resp = requests.post(
        f"{base_url}/{realm_id}/deposit",
        headers=qbo_headers(access_token),
        json=payload,
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["Deposit"]


def is_already_deposited_error(resp):
    """Returns True if QBO 6000 explicitly indicates a duplicate/linked deposit."""
    if resp.status_code != 400:
        return False
    try:
        errors = resp.json().get("Fault", {}).get("Error", [])
    except ValueError:
        return False

    for err in errors:
        if str(err.get("code")) == "6000":
            detail = (err.get("Detail") or "").lower()
            if "already been applied" in detail or "already deposited" in detail:
                return True
    return False


def process_payouts(csv_file, qbo_session=None, dry_run=False):
    """Reads a Givebutter payout CSV and creates one QBO Deposit per Transaction Ref #."""
    tx_batches = defaultdict(lambda: {"doc_numbers": set(), "fee_total": Decimal("0")})

    with open(csv_file, mode="r", encoding="utf-8-sig") as infile:
        reader = csv.DictReader(infile)
        for row in reader:
            if not row or not any((v or "").strip() for v in row.values()):
                continue

            if (row.get("Record Type") or "").strip() != "Transaction":
                continue

            tx_ref = (row.get("Transaction Ref #") or "").strip()
            payout_ref = (row.get("Payout Ref") or "").strip()
            posted_date = format_iso_date(row.get("Date Posted (UTC)"))
            fund_type = (row.get("Fund Type") or "").strip()
            amount = parse_decimal(row.get("Amount"))

            if not tx_ref:
                continue

            key = (tx_ref, payout_ref, posted_date)
            batch = tx_batches[key]

            if fund_type == "Amount":
                batch["doc_numbers"].add(f"givebutter-{tx_ref}"[:21])
            elif fund_type == "Fee" and amount < 0:
                batch["fee_total"] += amount

    created = 0
    skipped = 0

    for (tx_ref, payout_ref, posted_date), batch in sorted(tx_batches.items()):
        if not batch["doc_numbers"]:
            skipped += 1
            continue

        memo = f"Givebutter Tx Ref: {tx_ref}"
        if payout_ref:
            memo += f"; Payout Ref: {payout_ref}"

        payload = build_deposit_payload(
            txn_date=posted_date,
            doc_numbers=sorted(batch["doc_numbers"]),
            fee_total=batch["fee_total"],
            memo=memo,
            qbo_session=None if dry_run else qbo_session,
        )
        if not payload:
            skipped += 1
            continue

        if dry_run:
            print(f"[DRY RUN] Deposit TxRef='{tx_ref}' ({posted_date}):")
            print(json.dumps(payload, indent=2))
            created += 1
            continue

        base_url, realm_id, access_token = qbo_session
        try:
            deposit = create_deposit(base_url, realm_id, access_token, payload)
        except requests.HTTPError as e:
            if e.response is not None and is_already_deposited_error(e.response):
                print(
                    f"Warning: Skipping TxRef='{tx_ref}' — "
                    f"already applied to a Deposit in QBO.",
                    file=sys.stderr,
                )
                skipped += 1
                continue
            raise
        print(
            f"Created Deposit Id={deposit['Id']} "
            f"TxRef='{tx_ref}' Date={posted_date} Total={deposit['TotalAmt']}"
        )
        created += 1

    print(f"Deposits summary — Created/Previewed: {created}, Skipped: {skipped}.")


def parse_args():
    """Parses CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Import Givebutter transactions and payouts into QuickBooks Online."
    )
    parser.add_argument(
        "--sales-receipts",
        help="Path to Givebutter Transactions CSV export.",
    )
    parser.add_argument(
        "--payouts",
        help="Path to Givebutter Payouts CSV export.",
    )
    parser.add_argument(
        "--create-customers",
        action="store_true",
        help="Create QBO Customers for rows missing Contact External ID.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print JSON payloads without connecting to QuickBooks Online.",
    )
    args = parser.parse_args()
    if not args.sales_receipts and not args.payouts:
        parser.error("Provide at least one of --sales-receipts or --payouts.")
    return args


def main():
    """CLI entry point."""
    args = parse_args()

    try:
        qbo_session = None if args.dry_run else get_qbo_session()

        if args.sales_receipts:
            missing_customers, customer_id_map = process_sales_receipts(
                args.sales_receipts,
                qbo_session=qbo_session,
                dry_run=args.dry_run,
                create_customers=args.create_customers,
            )
        else:
            missing_customers, customer_id_map = None, None

        if args.payouts:
            process_payouts(
                args.payouts, qbo_session=qbo_session, dry_run=args.dry_run
            )

        if customer_id_map:
            print("Created/Matched Customers (Contact ID -> QBO Customer Id)")
            print(json.dumps(customer_id_map, indent=2))

        if missing_customers:
            print("Missing Customers")
            print(json.dumps(missing_customers, indent=2))

    except FileNotFoundError as e:
        print(f"Error: File not found - {e.filename}", file=sys.stderr)
        sys.exit(1)
    except KeyError as e:
        print(f"Error: Missing required environment variable {e}.", file=sys.stderr)
        sys.exit(1)
    except requests.HTTPError as e:
        print(
            f"QBO API Error: {e.response.status_code} - {e.response.text}",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
