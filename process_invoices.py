"""Reads PDF invoices, checks them, and says which are ready for approval.

Run with:  python process_invoices.py                 every demo invoice
           python process_invoices.py some.pdf        just the ones you name

Nothing is posted anywhere: this step only reads and checks. Use made-up
invoices only, because each PDF is sent to the Claude API.
"""

import json
import sys
from pathlib import Path

import anthropic
from dotenv import load_dotenv

from checks import check_invoice, reserve
from invoice_reader import ReadError, read_invoice

HERE = Path(__file__).parent


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # so Windows can print any supplier name
    load_dotenv(HERE / ".env")
    data = json.loads((HERE / "purchase_orders.json").read_text(encoding="utf-8"))
    files = [Path(name) for name in sys.argv[1:]] or sorted((HERE / "demo_invoices").glob("*.pdf"))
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
            "supplier_vat_id": invoice.supplier_vat_id,
            "invoice_number": invoice.invoice_number,
            "document": f"earlier in this run: {file.name}",
        })

    print(f"\n{ready} of {len(files)} ready for approval. Nothing was posted. Cost ${total_cost:.4f}")


if __name__ == "__main__":
    main()
