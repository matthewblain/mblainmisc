"""QuickBooks Online API to CSV for Customers and related info.

Queries Customer, Department, CustomerType directly from 
the QuickBooks Online Accounting API,

Saves a csv file for each of them. Useful for e.g. using Excel.

Prerequisites:
    uv add intuit-oauth keyring 

Required Environment Variables (QBO):
    QBO_CLIENT_ID       Intuit Developer App Client ID
    QBO_CLIENT_SECRET   Intuit Developer App Client Secret
    QBO_REFRESH_TOKEN   OAuth2 Refresh Token for the target QBO company
    QBO_REALM_ID        QuickBooks Online Company ID (Realm ID)
    QBO_ENV             'sandbox' or 'production' (defaults to 'sandbox')

Author: mblain based on earlier Gemini created scripts.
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


def flatten_dict_1(d, separator="."):
    """Takes a dict with str and dict values and flattens the dicts to strs.

    Only does one level of flattening.
    """
    r = {}
    for key, value in d.items():
        r[key] = value
        if isinstance(value, dict):
            for k, v in value.items():
                r[f"{key}{separator}{k}"] = v

    return r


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

    parser.add_argument("--output-customers", help="Path to save customer CSV.")
    parser.add_argument(
        "--output-customer-types", help="Path to save customer types CSV."
    )
    parser.add_argument("--output-departments", help="Path to save departments CSV.")

    return parser.parse_args()


def main() -> None:
    args = parse_args()

    try:

        base_url, realm_id, access_token = get_qbo_session()

        print("Fetching QBO Customers and Departments...")
        dept_map = fetch_departments_map(base_url, realm_id, access_token)

        # pprint.pprint(customers_map)
        # pprint.pprint(customer_types_map)
        # pprint.pprint(dept_map)

        if args.output_customers:
            customers_map = fetch_customers_map(base_url, realm_id, access_token)
            customers = [flatten_dict_1(d) for d in customers_map.values()]
            write_csv(customers, args.output_customers)
        if args.output_customer_types:
            customer_types_map = fetch_customer_types_map(
                base_url, realm_id, access_token
            )
            customer_types = [
                {"id": k, "name": v} for (k, v) in customer_types_map.items()
            ]
            write_csv(customer_types, args.output_customer_types)
        if args.output_departments:
            departments_map = fetch_departments_map(base_url, realm_id, access_token)
            departments = [{"id": k, "name": v} for (k, v) in departments_map.items()]
            write_csv(departments, args.output_departments)

    except (KeyError, ValueError, RuntimeError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
    except requests.HTTPError as exc:
        detail = exc.response.text if exc.response is not None else str(exc)
        print(f"[API ERROR] {detail}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
