"""A practice SAP: a small stand-in for SAP's supplier invoice API, on this PC only.

Run with:  python practice_sap.py                    orders from purchase_orders.json
           python practice_sap.py --sap              orders from SAP's sandbox (read-only)
           python practice_sap.py --reset            forget every posted invoice first
           python practice_sap.py --fail lost-answer     post the next invoice, but don't answer
           python practice_sap.py --fail lost-request    lose the next invoice before posting it
           python practice_sap.py --fail busy            answer the next invoice with error 503

It isn't SAP software. It takes the same request as the real API and checks the
rules we know about, so passing here doesn't prove that a real SAP would accept
a posting. In particular, real SAP may only warn about a quantity that is too
high, and block the payment. This one refuses it.

It deliberately doesn't use checks.py or posting.py: if it shared their code, it
would share their mistakes too.
"""

import argparse
import json
import os
import re
import secrets
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from sap_client import SapClient, SapError

HERE = Path(__file__).parent
SERVICE = "/sap/opu/odata/sap/API_SUPPLIERINVOICE_PROCESS_SRV/"
PORT = 8100
FIRST_DOCUMENT = 5199000001
TAX_RATES = {"V1": 20, "V2": 19, "I0": 0}
REQUIRED = ["CompanyCode", "InvoicingParty", "DocumentDate", "PostingDate", "DocumentCurrency",
            "InvoiceGrossAmount", "SupplierInvoiceIDByInvcgParty"]


class Error(Exception):
    """A posting that isn't accepted."""


class DemoOrders:
    """purchase_orders.json, answering the same two questions as SapClient."""

    def __init__(self, data):
        self.data = data

    def purchase_order(self, number):
        return self.data["purchase_orders"].get(number)

    def posted_invoices(self, order):
        return [old for old in self.data["posted_invoices"]
                if set(old["supplier_tax_ids"]) & set(order["supplier_tax_ids"])]


class PracticeSap:
    def __init__(self, orders, file, source="demo"):
        self.orders, self.file, self.source = orders, Path(file), source
        self.invoices = json.loads(self.file.read_text(encoding="utf-8")) if self.file.exists() else []

    def post(self, data):
        """Check a posting and keep it. Returns the new document."""
        for field in REQUIRED:
            if not data.get(field):
                raise Error(f"Enter a value for {field}")
        lines = data.get("to_SuplrInvcItemPurOrdRef", {}).get("results", [])
        if not lines:
            raise Error("The invoice has no items")
        reference = data["SupplierInvoiceIDByInvcgParty"]
        if len(reference) > 16:
            raise Error("The reference is longer than 16 characters")
        dates = [re.fullmatch(r"/Date\((\d+)\)/", data[f]) for f in ("DocumentDate", "PostingDate")]
        if None in dates:
            raise Error("A date isn't in SAP's format")
        year = str(datetime.fromtimestamp(int(dates[1][1]) / 1000, timezone.utc).year)

        net = tax = Decimal(0)
        billed, orders = {}, {}
        for line in lines:
            number, key = line["PurchaseOrder"], line["PurchaseOrderItem"]
            if number not in orders:
                orders[number] = self.orders.purchase_order(number)
            order = orders[number]
            if order is None or key not in order["items"]:
                raise Error(f"Purchase order {number} item {key} doesn't exist in this practice SAP")
            item = order["items"][key]
            for field, value in [("CompanyCode", order["company_code"]), ("InvoicingParty", order["supplier_id"]),
                                 ("DocumentCurrency", order["currency"])]:
                if data[field] != value:
                    raise Error(f"{field} {data[field]} doesn't match purchase order {number}")
            if line["PurchaseOrderQuantityUnit"] != item["unit"]:
                raise Error(f"Item {key} is ordered in {item['unit']}")
            if line["TaxCode"] not in TAX_RATES:
                raise Error(f"Tax code {line['TaxCode']} doesn't exist")
            quantity = Decimal(line["QuantityInPurchaseOrderUnit"])
            amount = Decimal(line["SupplierInvoiceItemAmount"])
            if not (quantity > 0 and amount > 0):
                raise Error("Quantity and amount must be more than zero")

            # The quantity must be left on the item and, if GR-based, on the receipt
            basis = item["received"] if item["receipt_expected"] else item["ordered"]
            limits = [((number, key), Decimal(basis) - Decimal(item["invoiced"]), f"item {key}")]
            if item["gr_based"]:
                receipt = tuple(line.get(f) for f in ("ReferenceDocument", "ReferenceDocumentFiscalYear",
                                                      "ReferenceDocumentItem"))
                found = [r for r in item["receipts"] or [] if (r["document"], r["year"], r["item"]) == receipt]
                if not found:
                    raise Error(f"Item {key} needs a reference to one of its goods receipts")
                limits.append(((number, key, *receipt), Decimal(found[0]["open"]), f"goods receipt {receipt[0]}"))
            for place, limit, name in limits:
                billed[place] = billed.get(place, Decimal(0)) + quantity
                left = limit - self.already_billed(place)
                if billed[place] > left:
                    raise Error(f"Quantity {billed[place]} is more than the {left} left to invoice for {name}")
            net += amount
            tax += amount * TAX_RATES[line["TaxCode"]] / 100

        balance = Decimal(data["InvoiceGrossAmount"]) - net - tax
        if not abs(balance) <= Decimal("0.01") * len(lines):
            raise Error(f"The balance isn't zero: {balance:.2f} {data['DocumentCurrency']}")
        simple = lambda text: re.sub(r"\W", "", text).upper()
        old = ([i["invoice_number"] for i in self.orders.posted_invoices(order)]
               + [i["SupplierInvoiceIDByInvcgParty"] for i in self.invoices
                  if i["InvoicingParty"] == data["InvoicingParty"]])
        if simple(reference) in map(simple, old):
            raise Error(f"Invoice {reference} from this supplier has already been entered")

        document = {**data, "SupplierInvoice": str(FIRST_DOCUMENT + len(self.invoices)), "FiscalYear": year}
        self.save(self.invoices + [document])
        return document

    def already_billed(self, place):
        """Posted here before, for an order item or for one of its goods receipts."""
        fields = ("PurchaseOrder", "PurchaseOrderItem", "ReferenceDocument", "ReferenceDocumentFiscalYear",
                  "ReferenceDocumentItem")[:len(place)]
        return sum((Decimal(line["QuantityInPurchaseOrderUnit"]) for invoice in self.invoices
                    for line in invoice["to_SuplrInvcItemPurOrdRef"]["results"]
                    if tuple(line.get(field) for field in fields) == place), Decimal(0))

    def save(self, invoices):
        self.file.parent.mkdir(exist_ok=True)
        new = self.file.with_suffix(".new")  # a crash while writing can't damage the old file
        new.write_text(json.dumps(invoices, indent=1), encoding="utf-8")
        os.replace(new, self.file)
        self.invoices = invoices


class Server(HTTPServer):
    allow_reuse_address = False  # otherwise Windows lets two of these share the port


def make_server(sap, port=PORT, fail=None):
    """A web server that only this PC can reach. fail= goes wrong once."""
    token = secrets.token_hex(16)
    failures = [fail] if fail else []

    class Handler(BaseHTTPRequestHandler):
        def answer(self, status, body, **headers):
            content = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            for name, value in headers.items():
                self.send_header(name.replace("_", "-"), value)
            self.end_headers()
            self.wfile.write(content)

        def refuse(self, status, message, **headers):
            self.answer(status, {"error": {"code": "PRACTICE", "message": {"lang": "en", "value": message}}},
                        **headers)

        def do_GET(self):
            path = self.path.partition("?")[0]
            if path == SERVICE:
                self.answer(200, {"d": {"EntitySets": ["A_SupplierInvoice"], "PracticeOrders": sap.source}}, x_csrf_token=token,
                            Set_Cookie=f"practice_session={token}; HttpOnly")
            elif path == SERVICE + "A_SupplierInvoice":
                self.answer(200, {"d": {"results": sap.invoices}})
            else:
                self.refuse(404, "Not found")

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path != SERVICE + "A_SupplierInvoice":
                return self.refuse(404, "Not found")
            if (self.headers.get("x-csrf-token") != token
                    or f"practice_session={token}" not in (self.headers.get("Cookie") or "")):
                return self.refuse(403, "CSRF token validation failed", x_csrf_token="Required")
            failure = failures.pop() if failures else None
            if failure == "busy":
                return self.refuse(503, "Service unavailable")
            if failure == "lost-request":
                return None  # closes the connection without a word
            try:
                document = sap.post(json.loads(body))
            except Error as error:
                return self.refuse(400, str(error))
            except SapError as error:
                return self.refuse(400, f"The order couldn't be read from the sandbox: {error}")
            except (ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
                return self.refuse(400, "The request couldn't be understood")
            if failure != "lost-answer":
                self.answer(201, {"d": document})

    return Server(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser(description="A practice SAP on this PC")
    parser.add_argument("--sap", action="store_true", help="use orders from SAP's sandbox")
    parser.add_argument("--reset", action="store_true", help="forget every posted invoice first")
    parser.add_argument("--fail", choices=["lost-answer", "lost-request", "busy"], help="go wrong once")
    options = parser.parse_args()
    if options.sap:
        from dotenv import load_dotenv
        load_dotenv(HERE / ".env")
        key = os.environ.get("SAP_API_KEY", "").strip()
        if not key:
            raise SystemExit("Set SAP_API_KEY in .env first.")
        orders, file = SapClient(key), HERE / "results" / "practice_sap_sandbox.json"
    else:
        orders = DemoOrders(json.loads((HERE / "purchase_orders.json").read_text(encoding="utf-8")))
        file = HERE / "results" / "practice_sap.json"
    sap = PracticeSap(orders, file, "sandbox" if options.sap else "demo")
    try:
        server = make_server(sap, fail=options.fail)
    except OSError:
        raise SystemExit(f"Port {PORT} is in use. Is a practice SAP already running?")
    if options.reset:
        sap.save([])
    print(f"Practice SAP is running on this PC, with orders from "
          f"{'the SAP sandbox' if options.sap else 'purchase_orders.json'} and "
          f"{len(sap.invoices)} invoices posted so far. Press Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")


if __name__ == "__main__":
    main()
