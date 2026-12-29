"""QuickBooks Online API to Givebutter v1 Transactions Importer.

Queries Customer, Department, SalesReceipt, and Invoice records directly from
the QuickBooks Online Accounting API,
transforms line items into Givebutter StoreTransactionRequest payloads, and
optionally posts them to Givebutter's v1 Transactions API.
Saves a csv file for use to import soft credits.

Prerequisites:
    uv add intuit-oauth keyring requests

Required Environment Variables (QBO):
    QBO_CLIENT_ID       Intuit Developer App Client ID
    QBO_CLIENT_SECRET   Intuit Developer App Client Secret
    QBO_REFRESH_TOKEN   OAuth2 Refresh Token for the target QBO company
    QBO_REALM_ID        QuickBooks Online Company ID (Realm ID)
    QBO_ENV             'sandbox' or 'production' (defaults to 'sandbox')

Required/Optional Environment Variables (Givebutter):
    GIVEBUTTER_API_KEY  Givebutter API Secret Key (or pass --api-key)

Usage:
    # Dry-run (fetches from QBO, prints/saves payloads, no Givebutter POSTs)
    python qbo_api_to_gb_transactions.py --start-date 2026-01-01 --end-date 2026-06-30 ^
        --campaign-code YOUR_CAMPAIGN --dry-run

    # Live upload to Givebutter + write soft-credits sidecar
    python qbo_api_to_gb_transactions.py --start-date 2026-01-01 --end-date 2026-06-30 ^
        --campaign-code YOUR_CAMPAIGN --output-softcredits soft_credits.csv


Author: Gemini on prompting by mblain then significant further edits.
"""

import argparse
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from qbo_auth import get_qbo_session
import csv
import json
import os
import pprint
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

GIVEBUTTER_API_URL = "https://api.givebutter.com/v1/transactions"


PRODUCT_SERVICE_MAP = {
    "Corporate Matching Gift": "CAMTBImpactFund",
    "Givebutter Fees": "INVALID",
    "The CAMTB Impact Fund": "CAMTBImpactFund",
    "The CAMTB Impact Fund - no tax receipt": "CAMTBImpactFund",
    "The Teen Ambassador Fund": "TeenAmbassador",
    "Unrestricted Donation": "Unrestricted",
    "Unrestricted donation - no tax receipt": "Unrestricted",
    "Unrestricted Grant": "INVALID",
}


class TransactionMethod(str, Enum):
    CARD = "card"
    ACH = "ach"
    CHECK = "check"
    CASH = "cash"
    VENMO = "venmo"
    PAYPAL = "paypal"
    OTHER = "other"


class TransactionStatus(str, Enum):
    SUCCEEDED = "succeeded"
    PENDING = "pending"
    FAILED = "failed"
    REFUNDED = "refunded"


@dataclass
class Address:
    address_1: Optional[str] = None
    address_2: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    zip: Optional[str] = None
    country: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass
class LineItem:
    type: str
    title: str
    amount: float
    quantity: int = 1
    description: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass
class StoreTransactionRequest:
    """
    StoreTransactionRequest representation matching Givebutter v1 schema.
    """

    amount: float
    currency: str = "USD"
    campaign_id: Optional[str] = None
    campaign_code: Optional[str] = None
    contact_id: Optional[str] = None
    contact_external_id: Optional[str] = None
    external_id: Optional[str] = None
    external_label: Optional[str] = None

    # Status & Payment
    method: Optional[TransactionMethod] = None
    submethod: Optional[str] = None
    status: Optional[TransactionStatus] = None
    check_number: Optional[str] = None
    transacted_at: Optional[str] = None

    # Financial & Accounting
    fee: Optional[float] = None
    fee_covered: Optional[float] = None
    deductible_amount: Optional[float] = None
    fund_code: Optional[str] = None
    account_code: Optional[str] = None
    class_code: Optional[str] = None
    department_code: Optional[str] = None

    # Contact Details
    # Will create a new Contact with this info if no contact ID provided.
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    company: Optional[str] = None
    address_1: Optional[str] = None
    address_2: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    zip: Optional[str] = None
    country: Optional[str] = None

    # Notes & Dedication
    description: Optional[str] = None
    public_name: Optional[str] = None
    internal_note: Optional[str] = None
    thank_you_message: Optional[str] = None
    dedication_type: Optional[str] = None  # 'in_honor_of' or 'in_memory_of'
    dedication_name: Optional[str] = None
    dedication_recipient_name: Optional[str] = None

    # Line Items & Custom Fields
    line_items: List[LineItem] = field(default_factory=list)
    custom_fields: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Recursively converts dataclass instance into a clean dictionary."""
        data = {}
        for key, value in self.__dict__.items():
            if value is None:
                continue

            if isinstance(value, Enum):
                data[key] = value.value
            elif hasattr(value, "to_dict"):
                data[key] = value.to_dict()
            elif key == "line_items" and isinstance(value, list):
                if value:
                    data[key] = [
                        item.to_dict() if hasattr(item, "to_dict") else item
                        for item in value
                    ]
            elif key == "custom_fields" and isinstance(value, dict):
                if value:
                    data[key] = value
            else:
                data[key] = value

        return data


def qbo_headers(access_token: str) -> Dict[str, str]:
    """Returns standard headers for QBO JSON API requests."""
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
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


def fetch_customer_types_map(
    base_url: str, realm_id: str, access_token: str
) -> Dict[str, str]:
    """Fetches QBO CustomerTypes keyed by Id string."""
    customer_types = qbo_query_all(base_url, realm_id, access_token, "CustomerType")
    return {
        str(ct["Id"]): (ct.get("Name") or "").strip()
        for ct in customer_types
        if "Id" in ct
    }


def fetch_departments_map(
    base_url: str, realm_id: str, access_token: str
) -> Dict[str, str]:
    """Fetches QBO Departments/Locations keyed by Id string."""
    depts = qbo_query_all(base_url, realm_id, access_token, "Department")
    return {
        str(d["Id"]): (d.get("FullyQualifiedName") or d.get("Name") or "")
        for d in depts
        if "Id" in d
    }


def extract_qbo_transactions(
    transactions: List[Tuple[str, Dict[str, Any]]],
    customers_map: Dict[str, Dict[str, Any]],
    customer_types_map: Dict[str, Dict[str, Any]],
    dept_map: Dict[str, str],
    import_timestamp: str,
    campaign_code: str,
    external_label: str = "QBO-CATF",
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Transforms QBO SalesReceipt and Invoice JSON records into Givebutter payloads."""
    payloads: List[Dict[str, Any]] = []
    soft_credits: List[Dict[str, Any]] = []

    for txn_type, txn in transactions:
        txn_id = txn.get("Id").strip()

        currency_code = (txn.get("CurrencyRef") or {}).get("value", "USD")
        if currency_code and currency_code != "USD":
            print(
                f"[SKIP] Non-USD {txn_type} Id={txn_id} Currency={currency_code}",
                file=sys.stderr,
            )
            continue

        doc_number = txn.get("DocNumber", "").strip()
        if "givebutter" in doc_number:
            print(
                f"[SKIP] Transaction came from Givebutter {txn_type} Id={txn_id} DocNumber={doc_number}",
                file=sys.stderr,
            )
            continue

        txn_date = (txn.get("TxnDate") or "").strip()

        dept_ref = txn.get("DepartmentRef") or {}
        dept_id = str(dept_ref.get("value") or "").strip()
        dept_name = (dept_ref.get("name") or dept_map.get(dept_id, "")).strip()

        base_customer_id = str(
            (txn.get("CustomerRef") or {}).get("value") or ""
        ).strip()

        line_number = 0
        for line in txn.get("Line", []):
            if line.get("DetailType") != "SalesItemLineDetail":
                continue

            line_number += 1
            txn_line_id = f"{txn_id}#{line_number}"

            detail = line.get("SalesItemLineDetail") or {}
            item_ref = detail.get("ItemRef") or {}
            product_service = (item_ref.get("name") or "").strip()
            fund_code = PRODUCT_SERVICE_MAP.get(product_service, "")

            if fund_code == "INVALID":
                print(
                    f"[SKIP] {txn_type} {txn_line_id} Product/Service '{product_service}' marked INVALID."
                )
                continue

            amount = float(line.get("Amount") or 0.0)
            if amount <= 0:
                print(f"[SKIP] {txn_type} {txn_line_id} Negative amount '{amount}'.")
                continue

            method = TransactionMethod.OTHER  # TODO: Figure out a better mapping.

            customer_id = base_customer_id
            cust_info = customers_map.get(customer_id, {})
            parent_ref = (cust_info.get("ParentRef") or {}).get("value")

            internal_note_info: Dict[str, Any] = {}
            if txn_type == "SalesReceipt":
                internal_note_info["source"] = (
                    f"https://qbo.intuit.com/app/salesreceipt?txnId={txn_line_id}"
                )
            elif txn_type == "Invoice":
                internal_note_info["source"] = (
                    f"https://qbo.intuit.com/app/invoice?txnId={txn_line_id}"
                )
            internal_note_info["imported_at"] = import_timestamp

            # We're using "Department" to track which disbursement (if any)
            # this transaction is associated with.

            if dept_name:
                internal_note_info["disbursement"] = dept_name

            # Check if this is a DAF type situation.
            # That is, there's a parent ID for the customer. The true
            # donor is the parent, the attribution goes to the leaf.

            soft_credit: Optional[Dict[str, Any]] = None
            if parent_ref:
                fqn = (
                    cust_info.get("FullyQualifiedName")
                    or cust_info.get("DisplayName")
                    or customer_id
                )
                attribted_to = customer_id
                customer_id = str(parent_ref).strip()
                # RESET CUSTOMER INFO here.
                cust_info = customers_map.get(parent_ref)
                # TODO : Add a second attribution for 'corporate match' donations.
                donor_type_ref = cust_info.get("CustomerTypeRef") or {}
                type_id = str(donor_type_ref.get("value") or "").strip()
                donor_type = (
                    customer_types_map.get(type_id)
                    or (donor_type_ref.get("name") or "").strip()
                    or "DAF"
                )
                donor_name = (
                    cust_info.get("FullyQualifiedName")
                    or cust_info.get("DisplayName")
                    or customer_id
                )
                soft_credit = {
                    "external_transaction_id": txn_line_id,
                    "transaction_amount": amount,
                    "contact_external_id": attribted_to,
                    "note": f"{donor_type}: {donor_name}\n"
                    f"Date: {txn_date}\n"
                    f"Transaction id: {txn_line_id}\n",
                }

                internal_note_info["attribution"] = fqn

            description = (line.get("Description") or "").strip() or None
            if description:
                internal_note_info["description"] = description or ""
            if "PrivateNote" in txn:
                internal_note_info["private-note"] = txn["PrivateNote"]

            req = StoreTransactionRequest(
                campaign_code=campaign_code,
                amount=amount,
                method=method,
                fund_code=fund_code or None,
                transacted_at=txn_date or None,
                external_label=external_label,
                external_id=txn_line_id,
                internal_note=json.dumps(internal_note_info, sort_keys=True),
                contact_external_id=customer_id or None,
                currency="USD",
                description=description,
            )
            # Add contact info to create new contacts if needed.
            # Companies have a companyname. Individuals do not.
            # Warning: The API makes every new entry a 'contact' (invidividual)
            # not a 'company'. You can 'convert' it in the UI.
            # TODO: Flag off this feature/raise an error if contact not found?
            if cust_info.get("CompanyName"):
                req.company = cust_info.get("CompanyName")
            else:
                req.first_name = cust_info.get("GivenName")
                req.last_name = cust_info.get("FamilyName")
            req.email = cust_info.get("PrimaryEmailAddr", {}).get("Address")
            req.phone = cust_info.get("PrimaryPhone", {}).get("FreeFormNumber")

            payloads.append(req.to_dict())

            if soft_credit is not None:
                soft_credits.append(soft_credit)

    return payloads, soft_credits


def post_givebutter_transaction(
    payload: Dict[str, Any], api_key: str, max_retries: int = 3
) -> Dict[str, Any]:
    """Posts one transaction to Givebutter v1 API with 429 Retry-After backoff."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    for attempt in range(max_retries + 1):
        resp = requests.post(
            GIVEBUTTER_API_URL, json=payload, headers=headers, timeout=30
        )
        if resp.status_code == 429 and attempt < max_retries:
            retry_after = resp.headers.get("Retry-After")
            try:
                sleep_s = (
                    max(float(retry_after), 1.0) if retry_after else 2.0 * (attempt + 1)
                )
            except ValueError:
                sleep_s = 2.0 * (attempt + 1)
            print(
                f"[RATE LIMIT] 429 received; sleeping {sleep_s:.1f}s...",
                file=sys.stderr,
            )
            time.sleep(sleep_s)
            continue
        resp.raise_for_status()
        return resp.json()

    raise RuntimeError("Exceeded max retries posting to Givebutter.")


def upload_transactions_to_givebutter(
    payloads: List[Dict[str, Any]], api_key: str
) -> Tuple[List[Tuple[Dict[str, Any], Dict[str, Any]]], List[Dict[str, Any]]]:
    """Uploads transaction payloads to Givebutter and returns (successes, failures)."""
    successes: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    failures: List[Dict[str, Any]] = []

    print(f"Starting API upload for {len(payloads)} transactions to Givebutter...")
    for idx, tx in enumerate(payloads, start=1):
        ext_id = tx.get("external_id")
        try:
            resource = post_givebutter_transaction(tx, api_key)
            ref_number = resource.get("number")
            gb_api_id = resource.get("id")
            print(
                f"[{idx}/{len(payloads)}] Created external_id={ext_id} -> Givebutter={ref_number} / {gb_api_id}"
            )
            successes.append((tx, resource))
        except requests.RequestException as exc:
            detail = (
                exc.response.text
                if getattr(exc, "response", None) is not None
                else str(exc)
            )
            print(
                f"[{idx}/{len(payloads)}] FAILED external_id={ext_id}: {detail}",
                file=sys.stderr,
            )
            failures.append({"external_id": ext_id, "error": detail, "payload": tx})

    print(f"Upload complete: {len(successes)} succeeded, {len(failures)} failed.")
    return successes, failures


def attach_givebutter_ids_to_soft_credits(
    successes: List[Tuple[Dict[str, Any], Dict[str, Any]]],
    soft_credits: List[Dict[str, Any]],
) -> None:
    """Populates transaction_id on soft credits from successful Givebutter responses."""
    id_map: Dict[str, Any] = {}
    for req, resp_data in successes:
        ext_id = req.get("external_id")
        # Not sure why 'id' is tried here, that is the API ID only used in the
        # API and not in import etc. "Number" is the 'public' transaction reference#.
        gb_id = resp_data.get("number") or resp_data.get("id")
        if ext_id and gb_id is not None:
            id_map[str(ext_id)] = gb_id

    for sc in soft_credits:
        ext_tx_id = str(sc.get("external_transaction_id") or "")
        if ext_tx_id in id_map:
            sc["transaction_id"] = id_map[ext_tx_id]
        else:
            print(
                f"WARNING: No Givebutter transaction ID found for soft credit external_id={ext_tx_id}.",
                file=sys.stderr,
            )


def write_json(data: Any, file_path: str) -> None:
    """Writes JSON to disk with clean indentation."""
    with open(file_path, mode="w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def write_csv(data: List[Dict[str, Any]], file_path: str) -> None:
    """Saves output data as CSV ."""
    if not data:
        print(f"[WARN] No data to write for {file_path}")
        return

    keys = sorted({key for item in data for key in item.keys()})
    with open(file_path, mode="w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=keys)
        writer.writeheader()
        writer.writerows(data)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch QBO SalesReceipts/Invoices via API and post missing transactions to Givebutter."
    )
    parser.add_argument(
        "--start-date", required=True, help="Start date inclusive (YYYY-MM-DD)."
    )
    parser.add_argument(
        "--end-date", required=True, help="End date inclusive (YYYY-MM-DD)."
    )
    parser.add_argument(
        "--campaign-code", required=True, help="Givebutter campaign_code."
    )
    parser.add_argument(
        "--external-label", default="QBO-CATF", help="external_label value."
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("GIVEBUTTER_API_KEY", ""),
        help="Givebutter API key (defaults to GIVEBUTTER_API_KEY env var).",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Do not POST to Givebutter."
    )
    parser.add_argument(
        "--output-requests", help="Optional path to save transaction payloads JSON."
    )
    parser.add_argument(
        "--output-results", help="Optional path to save upload results JSON."
    )
    parser.add_argument(
        "--output-softcredits", help="Optional path to save soft credits CSV."
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    try:
        datetime.strptime(args.start_date, "%Y-%m-%d")
        datetime.strptime(args.end_date, "%Y-%m-%d")

        base_url, realm_id, access_token = get_qbo_session()
        where = f"TxnDate >= '{args.start_date}' AND TxnDate <= '{args.end_date}'"

        print("Fetching QBO Customers and Departments...")
        customers_map = fetch_customers_map(base_url, realm_id, access_token)
        customer_types_map = fetch_customer_types_map(base_url, realm_id, access_token)
        dept_map = fetch_departments_map(base_url, realm_id, access_token)

        # pprint.pprint(customers_map)
        # pprint.pprint(customer_types_map)
        # pprint.pprint(dept_map)

        print(
            f"Fetching QBO SalesReceipts and Invoices ({args.start_date} to {args.end_date})..."
        )
        sales_receipts = qbo_query_all(
            base_url, realm_id, access_token, "SalesReceipt", where
        )

        invoices = qbo_query_all(base_url, realm_id, access_token, "Invoice", where)

        tagged_txns = [("SalesReceipt", r) for r in sales_receipts] + [
            ("Invoice", i) for i in invoices
        ]
        # pprint.pprint(tagged_txns)

        import_timestamp = datetime.now().isoformat(timespec="seconds")
        payloads, soft_credits = extract_qbo_transactions(
            tagged_txns,
            customers_map=customers_map,
            customer_types_map=customer_types_map,
            dept_map=dept_map,
            import_timestamp=import_timestamp,
            campaign_code=args.campaign_code,
            external_label=args.external_label,
        )
        print(
            f"Prepared {len(payloads)} Givebutter payloads and {len(soft_credits)} soft credits."
        )

        if args.output_requests:
            write_json(payloads, args.output_requests)
            print(f"Wrote payloads to {args.output_requests}")

        if args.dry_run or not args.api_key:
            if not args.dry_run and not args.api_key:
                print(
                    "No Givebutter API key provided; skipping upload (dry-run behavior)."
                )
            if args.output_softcredits:
                write_csv(soft_credits, args.output_softcredits)
                print(f"Wrote soft credits to {args.output_softcredits}")
            return

        successes, failures = upload_transactions_to_givebutter(payloads, args.api_key)
        attach_givebutter_ids_to_soft_credits(successes, soft_credits)

        if args.output_results:
            write_json(
                {
                    "successes": [
                        {"request": req, "response": resp} for req, resp in successes
                    ],
                    "failures": failures,
                },
                args.output_results,
            )
            print(f"Wrote results to {args.output_results}")

        if args.output_softcredits:
            write_csv(soft_credits, args.output_softcredits)
            print(f"Wrote soft credits to {args.output_softcredits}")

    except (KeyError, ValueError, RuntimeError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
    except requests.HTTPError as exc:
        detail = exc.response.text if exc.response is not None else str(exc)
        print(f"[API ERROR] {detail}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
