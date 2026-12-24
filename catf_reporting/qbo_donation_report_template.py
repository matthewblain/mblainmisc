"""QuickBooks Online to CATF/CAMTB Donation Report (.xlsx) using an Excel Template.

Loads an existing Excel template (.xltx or .xlsx) containing pre-built
PivotTables, Defined Names, and formatting, populates `SalesDetailsTable`
with QBO SalesReceipt and Invoice line items, updates the named cells
`DateOfSalesDetail` and `dategenerated`, and saves as a standard `.xlsx`
workbook with `refreshOnLoad` enabled on all PivotTables.

Prerequisites:
    pip install intuit-oauth requests openpyxl

Required Environment Variables:
    QBO_CLIENT_ID       Intuit Developer App Client ID
    QBO_CLIENT_SECRET   Intuit Developer App Client Secret
    QBO_REFRESH_TOKEN   OAuth2 Refresh Token for the target QBO company
    QBO_REALM_ID        QuickBooks Online Company ID (Realm ID)
    QBO_ENV             'sandbox' or 'production' (defaults to 'sandbox')

Usage:
    python qbo_donation_report_template.py --template MonthlyReportTemplate.xltx ^
        --start-date 2026-01-01 --end-date 2026-06-30 ^
        --output "CATF-CAMTB-donation-report-June-2026.xlsx"


Written by Google Gemini prompted by mblain Dec2026.
"""

import argparse
from datetime import date, datetime
import errno
import os
import sys

from intuitlib.client import AuthClient
import openpyxl
from openpyxl.utils import get_column_letter, range_boundaries
import requests

QBO_BASE_URLS = {
    "sandbox": "https://sandbox-quickbooks.api.intuit.com/v3/company",
    "production": "https://quickbooks.api.intuit.com/v3/company",
}

TABLE_NAME = "SalesDetailsTable"
DEFINED_NAME_DATE_RANGE = "DateOfSalesDetail"
DEFINED_NAME_GENERATED = "dategenerated"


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
    }


def qbo_query_all(
    base_url, realm_id, access_token, entity, where_clause="", page_size=500
):
    """Paginates through a QBO Query endpoint and returns all matching entities."""
    results = []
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


def fetch_departments(base_url, realm_id, access_token):
    """Returns {department_id: department_name} for QBO Locations/Departments."""
    depts = qbo_query_all(base_url, realm_id, access_token, "Department")
    return {
        str(d["Id"]): (d.get("FullyQualifiedName") or d.get("Name") or "")
        for d in depts
    }


def extract_rows(transactions, dept_map):
    """Flattens SalesReceipt / Invoice line items into SalesDetails rows."""
    rows = []

    for txn in transactions:
        donor = (txn.get("CustomerRef") or {}).get("name", "")
        raw_date = (txn.get("TxnDate") or "").strip()
        try:
            txn_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            txn_date = raw_date

        doc_number = txn.get("DocNumber", "")
        txn_id = txn.get("Id", "")
        txn_type = txn.get("TxnType", "")

        dept_ref = txn.get("DepartmentRef") or {}
        dept_id = str(dept_ref.get("value", "")) if dept_ref else ""
        division = dept_ref.get("name") or dept_map.get(dept_id, "")

        for line in txn.get("Line", []):
            if line.get("DetailType") != "SalesItemLineDetail":
                continue

            detail = line.get("SalesItemLineDetail") or {}
            item_ref = detail.get("ItemRef") or {}
            product_name = (item_ref.get("name") or "").strip()
            description = (line.get("Description") or "").strip()
            amount = float(line.get("Amount") or 0.0)

            rows.append(
                {
                    "donor": donor,
                    "txn_date": txn_date,
                    "product_name": product_name,
                    "description": description,
                    "txn_type": txn_type,
                    "txn_id": txn_id,
                    "doc_number": doc_number,
                    "amount": amount,
                    "division": division.strip(),
                }
            )

    rows.sort(
        key=lambda r: (
            r["donor"].lower(),
            r["txn_date"] if isinstance(r["txn_date"], date) else date.min,
            r["product_name"].lower(),
        )
    )
    return rows


def set_defined_name_value(wb, name, value, number_format=None):
    """Writes a value to the target cell of a workbook Defined Name."""
    if name not in wb.defined_names:
        print(f"Warning: Defined name '{name}' not found in template.", file=sys.stderr)
        return

    dn = wb.defined_names[name]
    for sheet_name, coord in dn.destinations:
        ws = wb[sheet_name]
        cell = ws[coord]
        cell.value = value
        if number_format:
            cell.number_format = number_format


def find_table(wb, table_name):
    """Finds (worksheet, table) by Excel Table name across the workbook."""
    for ws in wb.worksheets:
        if table_name in ws.tables:
            return ws, ws.tables[table_name]
    raise KeyError(f"Excel Table '{table_name}' not found in template.")


def write_from_template(template_path, output_path, rows, start_dt, end_dt):
    """Populates SalesDetailsTable and defined names in the template and saves .xlsx."""
    wb = openpyxl.load_workbook(template_path)

    # Convert .xltx template metadata so Excel opens the saved .xlsx normally
    wb.template = False

    # 1. Update named cells
    date_range_text = (
        f"{start_dt.strftime('%Y-%m-%d')} to {end_dt.strftime('%Y-%m-%d')}"
    )
    set_defined_name_value(wb, DEFINED_NAME_DATE_RANGE, date_range_text)
    set_defined_name_value(
        wb,
        DEFINED_NAME_GENERATED,
        datetime.now(),
        number_format="yyyy-mm-dd hh:mm",
    )

    # 2. Locate SalesDetailsTable
    ws, tbl = find_table(wb, TABLE_NAME)
    min_col, header_row, max_col, old_max_row = range_boundaries(tbl.ref)
    data_start_row = header_row + 1

    # Clear existing data rows (keep header row intact)
    clear_end = max(ws.max_row, old_max_row)
    for r in range(data_start_row, clear_end + 1):
        for c in range(min_col, max_col + 1):
            ws.cell(row=r, column=c).value = None

    # 3. Write new QBO rows
    for idx, r in enumerate(rows):
        rr = data_start_row + idx
        ws.cell(row=rr, column=min_col, value=r["donor"])

        date_cell = ws.cell(row=rr, column=min_col + 1)
        if isinstance(r["txn_date"], date):
            date_cell.value = datetime.combine(r["txn_date"], datetime.min.time())
            date_cell.number_format = "yyyy-mm-dd"
        else:
            date_cell.value = r["txn_date"]

        ws.cell(row=rr, column=min_col + 2, value=r["product_name"])
        ws.cell(row=rr, column=min_col + 3, value=r["description"])

        amt_cell = ws.cell(row=rr, column=min_col + 4, value=r["amount"])
        amt_cell.number_format = '#,##0.00;(#,##0.00);"-"'

        ws.cell(row=rr, column=min_col + 5, value=r["division"])
        ws.cell(row=rr, column=min_col + 6, value=r["txn_type"])
        ws.cell(row=rr, column=min_col + 7, value=r["txn_id"])
        ws.cell(row=rr, column=min_col + 8, value=r["doc_number"])

    # 4. Resize SalesDetailsTable (and its AutoFilter) to match the new row count
    new_max_row = max(data_start_row, data_start_row + len(rows) - 1)
    new_ref = f"{get_column_letter(min_col)}{header_row}:{get_column_letter(max_col)}{new_max_row}"
    tbl.ref = new_ref
    if tbl.autoFilter is not None:
        tbl.autoFilter.ref = new_ref

    # Keep worksheet-level _xlnm._FilterDatabase in sync if present
    if "_xlnm._FilterDatabase" in wb.defined_names:
        wb.defined_names["_xlnm._FilterDatabase"].attr_text = (
            f"'{ws.title}'!${get_column_letter(min_col)}${header_row}:${get_column_letter(max_col)}${new_max_row}"
        )

    # 5. Force all PivotTables to refresh when opened in Excel
    for ws_iter in wb.worksheets:
        for pivot in getattr(ws_iter, "_pivots", []):
            if getattr(pivot, "cache", None) is not None:
                pivot.cache.refreshOnLoad = True

    wb.save(output_path)


def parse_args():
    """Parses CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Populate a CATF/CAMTB Excel template (.xltx/.xlsx) from QuickBooks Online."
    )
    parser.add_argument(
        "--template",
        required=True,
        help=f"Path to Excel template file.",
    )
    parser.add_argument(
        "--start-date",
        required=True,
        help="Start date inclusive (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--end-date",
        required=True,
        help="End date inclusive (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="Output .xlsx filename.",
    )
    return parser.parse_args()


def main():
    """CLI entry point."""
    args = parse_args()

    try:
        if not (os.path.exists(args.template)):
            raise FileNotFoundError(
                errno.ENOENT, os.strerror(errno.ENOENT), args.template
            )

        start_dt = datetime.strptime(args.start_date, "%Y-%m-%d").date()
        end_dt = datetime.strptime(args.end_date, "%Y-%m-%d").date()
        if end_dt < start_dt:
            raise ValueError("--end-date must be on or after --start-date.")

        base_url, realm_id, access_token = get_qbo_session()
        where = f"TxnDate >= '{args.start_date}' AND TxnDate <= '{args.end_date}'"

        print("Fetching Departments (Divisions)...")
        dept_map = fetch_departments(base_url, realm_id, access_token)

        print(f"Fetching SalesReceipts ({args.start_date} to {args.end_date})...")
        sales_receipts = qbo_query_all(
            base_url, realm_id, access_token, "SalesReceipt", where
        )
        for r in sales_receipts:
            r["TxnType"] = "salesreceipt"
        print(f"Found ({len(sales_receipts)}) SalesReceipts.")

        print(f"Fetching Invoices ({args.start_date} to {args.end_date})...")
        invoices = qbo_query_all(base_url, realm_id, access_token, "Invoice", where)
        for i in invoices:
            i["TxnType"] = "invoice"

        print(f"Found ({len(invoices)}) SalesReceipts.")

        rows = extract_rows(sales_receipts + invoices, dept_map)
        print(
            f"Fetched {len(sales_receipts)} SalesReceipts and {len(invoices)} Invoices "
            f"({len(rows)} line items)."
        )

        write_from_template(args.template, args.output, rows, start_dt, end_dt)
        print(f"Wrote {args.output}")

    except FileNotFoundError as e:
        print(f"Error: File not found - {e.filename}", file=sys.stderr)
        sys.exit(1)
    except KeyError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except requests.HTTPError as e:
        print(
            f"QBO API Error: {e.response.status_code} - {e.response.text}",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
