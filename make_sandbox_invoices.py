"""Makes PDF invoices that match purchase orders in SAP's API sandbox.

Run with:  python make_sandbox_invoices.py      (needs SAP_API_KEY in .env)

The orders are SAP's own sample data, and the invoices are made up from them.
They go in sandbox_invoices/, which git ignores, because SAP's data isn't ours
to publish.
"""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from make_invoices import ENGLISH, make
from sap_client import SapClient, SapError

HERE = Path(__file__).parent
FOLDER = HERE / "sandbox_invoices"
WORDS = {**ENGLISH, "vat_id": "Tax ID", "tax": "Tax {rate}%"}  # these suppliers are in the US


def main():
    load_dotenv(HERE / ".env")
    key = os.environ.get("SAP_API_KEY", "").strip()
    if not key:
        sys.exit("Set SAP_API_KEY in .env first.")
    sap = SapClient(key)
    FOLDER.mkdir(exist_ok=True)

    def invoice(file, number, po, item, quantity, price=None, bank=None, printed_po=None):
        order = sap.purchase_order(po)
        if order is None or item not in order["items"]:
            sys.exit(f"The sandbox no longer has order {po} item {item}. Pick another one.")
        details = order["items"][item]
        supplier = (order["supplier"], (order["supplier_tax_ids"] or ["none"])[0],
                    (order["supplier_bank_accounts"] or ["none"])[0])
        line = (item, details["material"], details["description"][:30])
        make(file, supplier, number, "10 December 2026", printed_po or po,
             [(line, quantity, price or details["unit_price"])], rate="0",
             currency=order["currency"], words=WORDS, bank=bank, folder=FOLDER, per=int(details["price_per"]))
        basis = "received" if details["receipt_expected"] else "ordered"
        print(f"{file}: PO {po} item {item}, {details[basis]} {basis}, {details['invoiced']} invoiced")

    try:
        invoice("01_good.pdf", "DEMO-SB-001", "4500000049", "10", "20")
        invoice("02_good_no_receipt_expected.pdf", "DEMO-SB-002", "4500000035", "10", "1")
        invoice("03_price_too_high.pdf", "DEMO-SB-003", "4500000049", "10", "5", price="12.50")
        invoice("04_more_than_received.pdf", "DEMO-SB-004", "4500000049", "10", "90")
        invoice("05_already_invoiced_per_100.pdf", "DEMO-SB-005", "4500000033", "10", "100")
        invoice("06_wrong_bank.pdf", "DEMO-SB-006", "4500000049", "10", "5", bank="DEMO-BANK-9999")
        invoice("07_no_such_order.pdf", "DEMO-SB-007", "4500000049", "10", "5", printed_po="4599999999")
        # A supplier reference that is already posted in the sandbox
        order = sap.purchase_order("4500000049")
        used = next((old["invoice_number"] for old in sap.posted_invoices(order)), None)
        if used:
            invoice("08_already_posted.pdf", used, "4500000049", "10", "5")
    except SapError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
