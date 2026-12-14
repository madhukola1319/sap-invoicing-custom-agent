"""Reads PDF invoices, checks them, and says which are ready for approval.

Run with:  python process_invoices.py                 every demo invoice
           python process_invoices.py some.pdf        just the ones you name
           python process_invoices.py --sap           check against SAP's sandbox

Normally invoices are checked against purchase_orders.json. With --sap they are
checked against SAP's free API sandbox, using the invoices in sandbox_invoices/
(make them first with make_sandbox_invoices.py).

Nothing is posted anywhere: this step only reads and checks. Use made-up
invoices only, because each PDF is sent to the Claude API.
"""

import json
import os
import sys
from decimal import InvalidOperation
from pathlib import Path

import anthropic
from dotenv import load_dotenv

from checks import check_invoice, po_key, reserve
from invoice_reader import ReadError, read_invoice
from sap_client import SapClient, SapError

HERE = Path(__file__).parent


def load_from_sap(sap, invoice, data):
    """Fetch the invoice's order and its supplier's posted invoices, once each."""
    number = po_key(invoice)
    if not number or number in data["purchase_orders"]:
        return
    try:
        order = sap.purchase_order(number)
        if order is None:
            return  # the checks will say that it doesn't exist
        if order["supplier_id"] not in data["suppliers_loaded"]:
            data["posted_invoices"] += sap.posted_invoices(order)
            data["suppliers_loaded"].add(order["supplier_id"])
    except (KeyError, TypeError, InvalidOperation) as error:
        raise SapError(f"SAP's data wasn't as expected ({type(error).__name__})") from error
    data["purchase_orders"][number] = order


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # so Windows can print any supplier name
    load_dotenv(HERE / ".env")
    names = [name for name in sys.argv[1:] if name != "--sap"]
    sap = None
    if "--sap" in sys.argv[1:]:
        key = os.environ.get("SAP_API_KEY", "").strip()
        if not key:
            sys.exit("Set SAP_API_KEY in .env first.")
        sap = SapClient(key)
        data = {"purchase_orders": {}, "posted_invoices": [], "suppliers_loaded": set()}
        folder = HERE / "sandbox_invoices"
    else:
        data = json.loads((HERE / "purchase_orders.json").read_text(encoding="utf-8"))
        folder = HERE / "demo_invoices"
    files = [Path(name) for name in names] or sorted(folder.glob("*.pdf"))
    if not files:
        sys.exit(f"There are no invoices in {folder.name}/. Make them first.")
    print(f"Checking against {'the SAP sandbox (read-only)' if sap else 'purchase_orders.json'}")
    client = anthropic.Anthropic()
    ready = total_cost = 0

    for file in files:
        print(f"\n{file.name}")
        try:
            invoice, cost = read_invoice(file, client)
        except anthropic.AuthenticationError:
            sys.exit("The API key was refused. Check ANTHROPIC_API_KEY in .env.")
        except (ReadError, OSError, anthropic.APIError) as error:
            print(f"  COULDN'T READ IT: {error}")
            continue
        total_cost += cost
        print(f"  {invoice.supplier} | {invoice.invoice_number} | {invoice.invoice_date} | "
              f"PO {invoice.po_number or 'none'} | {invoice.gross_total} {invoice.currency}")
        if sap:
            try:
                load_from_sap(sap, invoice, data)
            except SapError as error:
                print(f"  COULDN'T CHECK IT: {error}")
                continue
        problems = check_invoice(invoice, data)
        if problems:
            print("  NEEDS REVIEW")
            for problem in problems:
                print(f"   - {problem}")
        else:
            ready += 1
            reserve(invoice, data["purchase_orders"])
            print("  READY FOR YOUR APPROVAL")
        # Within one run, the same invoice sent twice is a duplicate too
        data["posted_invoices"].append({
            "supplier_tax_ids": [invoice.supplier_tax_id],
            "invoice_number": invoice.invoice_number,
            "document": f"earlier in this run: {file.name}",
        })

    print(f"\n{ready} of {len(files)} ready for approval. Nothing was posted. Cost ${total_cost:.4f}")


if __name__ == "__main__":
    main()
