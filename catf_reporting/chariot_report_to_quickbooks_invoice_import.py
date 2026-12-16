"""Chariot Donation Export Transformer.

Converts Chariot CSV donation exports into a flat CSV format suitable for
accounting software import.

Transformation Logic:
1. Generates a <= 21-char *InvoiceNo as 'chariot-<first 10 chars after donation_>'
   (appending '-M' for corporate match rows).
2. Formats *Customer as 'Donor Name (DAF Organization)'.
3. Packs Donation ID, Donor Fund Name, Donor Email, Donor Phone, Purpose,
   and DAFpay Frequency into the Memo field.
4. Splits individual gifts and corporate matches into separate invoice rows.

Usage:
    python chariot_to_qb.py <input_report.csv> <output_invoices.csv>
    
Author: Google Gemini at the prompting of mblain.
"""

import csv
import sys

MEMO_FIELDS = [
    "Donation ID",
    "Donor Fund Name",
    "Donor Email",
    "Donor Phone",
    "Purpose",
    "DAFpay Frequency",
]


def format_invoice_no(donation_id, is_match=False):
    """Builds a <= 21-char invoice number from the Chariot Donation ID."""
    clean_id = (donation_id or "").strip().removeprefix("donation_")
    if not clean_id:
        return ""
    suffix = "-M" if is_match else ""
    return f"chariot-{clean_id[:9]}_{suffix}"


def format_customer(row):
    """Formats customer as 'DAF Organization:Donor Name (DAF Organization)'."""
    donor = (row.get("Donor Name") or "").strip()
    if not donor:
        first = (row.get("Donor First Name") or "").strip()
        last = (row.get("Donor Last Name") or "").strip()
        donor = f"{first} {last}".strip() or "Unknown Donor"

    daf_org = (row.get("DAF Organization") or "").strip()
    return f"{daf_org}:{donor} ({daf_org})" if daf_org else donor
    

def build_memo(row):
    """Combines populated metadata fields into a semicolon-delimited memo."""
    parts = []
    for field in MEMO_FIELDS:
        val = (row.get(field) or "").strip()
        if val:
            parts.append(f"{field}: {val}")
    return "; ".join(parts)


def process_chariot_rows(reader):
    """Transforms Chariot export rows into invoice dictionaries."""
    output_rows = []

    for row in reader:
        if not row or not any((v or "").strip() for v in row.values()):
            continue

        donation_id = row.get("Donation ID")
        inv_date = (row.get("Created On") or "").strip()
        customer = format_customer(row)
        memo = build_memo(row)
        company = (row.get("Company") or "").strip()
        indiv_amt = (row.get("Individual Gift Amount") or "").strip()
        match_amt = (row.get("Corporate Match Amount") or "").strip()

        # Individual / DAF gift row
        try:
            if indiv_amt and float(indiv_amt) > 0:
                output_rows.append(
                    {
                        "*InvoiceNo": format_invoice_no(donation_id),
                        "*Customer": customer,
                        "*InvoiceDate": inv_date,
                        "*DueDate": inv_date,
                        "Memo": memo,
                        "Item(Product/Service)": "The CAMTB Impact Fund",
                        "*ItemAmount": indiv_amt,
                    }
                )
        except ValueError:
            pass

        # Corporate match row, if present
        try:
            if match_amt and float(match_amt) > 0:
                match_customer = (
                    company or (row.get("Match Source") or "").strip() or customer
                )
                output_rows.append(
                    {
                        "*InvoiceNo": format_invoice_no(donation_id, is_match=True),
                        "*Customer": match_customer,
                        "*InvoiceDate": inv_date,
                        "*DueDate": inv_date,
                        "Memo": memo,
                        "Item(Product/Service)": "Corporate Matching Gift",
                        "*ItemAmount": match_amt,
                    }
                )
        except ValueError:
            pass

    return output_rows


def process_chariot_report(input_file, output_file):
    """Reads a Chariot CSV export and writes transformed invoice rows."""
    headers = [
        "*InvoiceNo",
        "*Customer",
        "*InvoiceDate",
        "*DueDate",
        "Terms",
        "Location",
        "Memo",
        "Item(Product/Service)",
        "ItemDescription",
        "ItemQuantity",
        "ItemRate",
        "*ItemAmount",
        "Service Date",
    ]

    try:
        with open(input_file, mode="r", encoding="utf-8-sig") as infile:
            reader = csv.DictReader(infile)
            output_rows = process_chariot_rows(reader)

        with open(output_file, mode="w", newline="", encoding="utf-8") as outfile:
            writer = csv.DictWriter(outfile, fieldnames=headers)
            writer.writeheader()
            writer.writerows(output_rows)

        print(f"Success! Created '{output_file}' with {len(output_rows)} rows.")

    except FileNotFoundError:
        print(f"Error: The file '{input_file}' was not found.", file=sys.stderr)
    except Exception as e:
        print(f"An unexpected error occurred: {e}", file=sys.stderr)


def main():
    """Entry point for CLI execution."""
    if len(sys.argv) != 3:
        print(
            "Usage: python chariot_to_qb.py <input_csv> <output_csv>",
            file=sys.stderr,
        )
        sys.exit(1)

    process_chariot_report(sys.argv[1], sys.argv[2])


if __name__ == "__main__":
    main()