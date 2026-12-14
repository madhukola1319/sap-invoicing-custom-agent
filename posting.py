"""Turns a checked invoice into a posting, asks a person, and sends it.

It can only send to the practice SAP on this PC: any other address is refused.

Rules that matter most:
- Nothing is sent unless a person types yes to that invoice.
- An invoice is never sent twice just because the answer got lost. The program
  looks in SAP first, and if it still can't tell, it says so and stops there.
"""

import copy
import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from calendar import timegm
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from checks import item_key, number, po_key, same_id

PRACTICE_SAP = "http://127.0.0.1:8100/sap/opu/odata/sap/API_SUPPLIERINVOICE_PROCESS_SRV/"
LOG = Path(__file__).with_name("results") / "postings.jsonl"
LINES = "to_SuplrInvcItemPurOrdRef"
CENT = Decimal("0.01")

# Company code and tax rate -> tax code. A rate that isn't here goes to a person.
TAX_CODES = {
    ("DEMO", "20"): "V1",
    ("DEMO", "19"): "V2",
    ("1710", "0"): "I0",  # the sandbox's US company
}


class PostingError(Exception):
    """There's no safe way to post this invoice."""


class Refused(Exception):
    """SAP said no, so nothing was posted."""


class NotSent(Refused):
    """SAP couldn't be reached beforehand, so it's safe to try again."""


class Unknown(Exception):
    """No clear answer: it may or may not have been posted."""


def printable(text):
    """Text from an invoice, without characters that could disguise what's on screen."""
    return "".join(c if c.isprintable() else "?" for c in str(text))


def plain(value):
    return format(Decimal(value).normalize(), "f")


def sap_date(day):
    return f"/Date({timegm(day.timetuple()) * 1000})/"


# --- Building the posting -------------------------------------------------------------

def choose_receipts(receipts, quantity):
    """Which goods receipts does this quantity bill? Takes it off what's open.

    One receipt that covers it all is best (an exact fit first, then the oldest).
    Otherwise use several, oldest first.
    """
    still_open = [r for r in receipts if Decimal(r["open"]) > 0]
    single = ([r for r in still_open if Decimal(r["open"]) == quantity]
              or [r for r in still_open if Decimal(r["open"]) > quantity])
    chosen = []
    for receipt in single[:1] or still_open:
        part = min(quantity, Decimal(receipt["open"]))
        receipt["open"] = plain(Decimal(receipt["open"]) - part)
        chosen.append((receipt, part))
        quantity -= part
        if not quantity:
            return chosen
    raise PostingError("the open goods receipts don't cover the quantity")


def build_posting(invoice, order, today=None):
    """The request for SAP's supplier invoice API. Only call it for an invoice
    that passed every check. Raises PostingError if something is unclear."""
    reference = invoice.invoice_number.strip()
    if len(reference) > 16 or not reference.isprintable():
        raise PostingError("the invoice number doesn't fit SAP's 16 characters")
    tax_code = TAX_CODES.get((order["company_code"], plain(number(invoice.tax_rate))))
    if tax_code is None:
        raise PostingError(f"there's no tax code for {invoice.tax_rate}% in company {order['company_code']}")

    lines = []
    items = copy.deepcopy(order["items"])  # reserve_receipts() makes it final
    for line in invoice.lines:
        key = item_key(line)
        item, quantity, amount = items[key], number(line.quantity), number(line.amount)
        if item["gr_based"]:
            if item["receipts"] is None:
                raise PostingError(f"it's unclear which goods receipt of item {key} is still open")
            parts = choose_receipts(item["receipts"], quantity)
        else:
            parts = [(None, quantity)]
        left = amount
        for position, (receipt, part) in enumerate(parts, 1):
            # The last part takes the rest, so that rounding never loses a cent
            share = left if position == len(parts) else (amount * part / quantity).quantize(CENT)
            left -= share
            lines.append({
                "SupplierInvoiceItem": str(len(lines) + 1),
                "PurchaseOrder": po_key(invoice), "PurchaseOrderItem": key,
                **({"ReferenceDocument": receipt["document"],
                    "ReferenceDocumentFiscalYear": receipt["year"],
                    "ReferenceDocumentItem": receipt["item"]} if receipt else {}),
                "TaxCode": tax_code, "DocumentCurrency": order["currency"],
                "SupplierInvoiceItemAmount": str(share),
                "PurchaseOrderQuantityUnit": item["unit"], "QuantityInPurchaseOrderUnit": plain(part),
            })
    return {
        "CompanyCode": order["company_code"], "InvoicingParty": order["supplier_id"],
        "SupplierInvoiceIDByInvcgParty": reference,
        "DocumentDate": sap_date(date.fromisoformat(invoice.invoice_date)),
        "PostingDate": sap_date(today or date.today()),
        "DocumentCurrency": order["currency"], "InvoiceGrossAmount": str(number(invoice.gross_total)),
        "TaxIsCalculatedAutomatically": True,
        LINES: {"results": lines},
    }


def reserve_receipts(posting, order):
    """Take a posting's quantities off the goods receipts it names."""
    for line in posting[LINES]["results"]:
        for receipt in order["items"][line["PurchaseOrderItem"]].get("receipts") or []:
            if (receipt["document"], receipt["year"], receipt["item"]) == (
                    line.get("ReferenceDocument"), line.get("ReferenceDocumentFiscalYear"),
                    line.get("ReferenceDocumentItem")):
                receipt["open"] = plain(Decimal(receipt["open"]) - Decimal(line["QuantityInPurchaseOrderUnit"]))


def add_posted(order_number, order, posted, data):
    """Count what the practice SAP has already posted, which the order data can't know."""
    for old in posted:
        if old["InvoicingParty"] == order["supplier_id"]:
            data["posted_invoices"].append({
                "supplier_tax_ids": order["supplier_tax_ids"],
                "invoice_number": old["SupplierInvoiceIDByInvcgParty"],
                # desk.py also passes postings that still wait for approval
                "document": old.get("Where") or
                f"practice SAP document {old['SupplierInvoice']}/{old['FiscalYear']}"})
        mine = [line for line in old[LINES]["results"] if line["PurchaseOrder"] == order_number]
        for line in mine:
            item = order["items"][line["PurchaseOrderItem"]]
            item["invoiced"] = plain(Decimal(item["invoiced"]) + Decimal(line["QuantityInPurchaseOrderUnit"]))
        reserve_receipts({LINES: {"results": mine}}, order)


# --- Asking a person ------------------------------------------------------------------

def describe(posting, order):
    """What the person approves. It shows the posting itself, so what they see is
    what gets sent."""
    currency = posting["DocumentCurrency"]
    net = sum(Decimal(line["SupplierInvoiceItemAmount"]) for line in posting[LINES]["results"])
    gross = Decimal(posting["InvoiceGrossAmount"])
    text = [f"Invoice {posting['SupplierInvoiceIDByInvcgParty']} from {order['supplier']} "
            f"({posting['InvoicingParty']}), company {posting['CompanyCode']}"]
    for line in posting[LINES]["results"]:
        receipt = (f", goods receipt {line['ReferenceDocument']}/{line['ReferenceDocumentItem']}"
                   if "ReferenceDocument" in line else "")
        item = order["items"][line["PurchaseOrderItem"]]
        text.append(f"  PO {line['PurchaseOrder']} item {line['PurchaseOrderItem']}{receipt}: "
                    f"{line['QuantityInPurchaseOrderUnit']} {line['PurchaseOrderQuantityUnit']} "
                    f"{item['description']} = {line['SupplierInvoiceItemAmount']} {currency}, "
                    f"tax code {line['TaxCode']}")
        if item["tax_code"] and item["tax_code"] != line["TaxCode"]:
            text.append(f"    Please check: the order has tax code {item['tax_code']}")
    text.append(f"  Net {net} + tax {gross - net} = {gross} {currency}")
    return "\n".join(printable(line) for line in text)


def approved(ask=input):
    """Only a typed yes counts. Anything else, or no answer at all, is a no."""
    try:
        return ask("Post this invoice? (yes/no) ").strip().lower() == "yes"
    except EOFError:
        return False


# --- Sending ----------------------------------------------------------------------------

class Poster:
    def __init__(self, url=PRACTICE_SAP, log=LOG, timeout=180):
        address = urllib.parse.urlsplit(url)
        if address.scheme != "http" or address.hostname != "127.0.0.1":
            raise PostingError("Postings can only go to the practice SAP on this PC")
        self.url, self.log, self.timeout = url, log, timeout
        # No proxy, so that a posting can't leave this PC. Cookies go with SAP's token.
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor())

    def request(self, path, headers=None, body=None):
        request = urllib.request.Request(self.url + path, data=body, headers={
            "Accept": "application/json", "Content-Type": "application/json", **(headers or {})})
        with self.opener.open(request, timeout=self.timeout) as response:
            return response.headers, json.loads(response.read())

    def posted(self):
        """Every invoice in the practice SAP. Raises Unknown if it can't be read."""
        try:
            return self.request(f"A_SupplierInvoice?$expand={LINES}")[1]["d"]["results"]
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as error:
            raise Unknown(f"the practice SAP can't be read ({type(error).__name__})") from None

    def orders_from(self):
        """Which orders the practice SAP uses: "demo" or "sandbox"."""
        try:
            return self.request("")[1]["d"]["PracticeOrders"]
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as error:
            raise Unknown(f"the practice SAP can't be read ({type(error).__name__})") from None

    def find(self, posting):
        """The document number, if this supplier's invoice is already in SAP."""
        for old in self.posted():
            if (old["InvoicingParty"] == posting["InvoicingParty"]
                    and same_id(old["SupplierInvoiceIDByInvcgParty"], posting["SupplierInvoiceIDByInvcgParty"])):
                return f"{old['SupplierInvoice']}/{old['FiscalYear']}"
        return None

    def write_log(self, event, posting, detail=""):
        self.log.parent.mkdir(exist_ok=True)
        with open(self.log, "a", encoding="utf-8") as file:
            file.write(json.dumps({
                "time": datetime.now().isoformat(timespec="seconds"), "event": event,
                "supplier": posting["InvoicingParty"], "invoice": posting["SupplierInvoiceIDByInvcgParty"],
                "gross": posting["InvoiceGrossAmount"], "currency": posting["DocumentCurrency"],
                "detail": detail}) + "\n")

    def unanswered(self, posting):
        """Did an earlier attempt to send this invoice end without a clear answer?"""
        last = None
        if self.log.exists():
            for row in map(json.loads, self.log.read_text(encoding="utf-8").splitlines()):
                same = (row["supplier"], row["invoice"]) == (
                    posting["InvoicingParty"], posting["SupplierInvoiceIDByInvcgParty"])
                if same and row["event"] != "rejected":
                    last = row["event"]
        return last in ("sending", "unknown")

    def post(self, posting):
        """Send an approved posting once and return its document number."""
        try:
            existing = self.find(posting)  # it may have been posted while we waited for a yes
            token = self.request("", {"x-csrf-token": "Fetch"})[0]["x-csrf-token"]
        except (Unknown, OSError, http.client.HTTPException, ValueError):
            raise NotSent("it wasn't sent, because the practice SAP isn't answering") from None
        if existing:
            raise Refused(f"it's already in SAP as {existing}")

        self.write_log("sending", posting)  # written first, so that a crash leaves a trace
        try:
            answer = self.request("A_SupplierInvoice", {"x-csrf-token": token or ""},
                                  json.dumps(posting).encode())[1]["d"]
            document = f"{answer['SupplierInvoice']}/{answer['FiscalYear']}"
        except urllib.error.HTTPError as error:
            if error.code < 500:
                try:
                    reason = printable(json.loads(error.read())["error"]["message"]["value"])
                except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
                    reason = f"error {error.code}"
                self.write_log("refused", posting, reason)
                raise Refused(reason) from None
            document = self.after_lost_answer(posting)
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            document = self.after_lost_answer(posting)
        self.write_log("posted", posting, document)
        return document

    def after_lost_answer(self, posting):
        """Never send again. Look whether it arrived."""
        try:
            document = self.find(posting)
        except Unknown:
            document = None
        if document is None:
            self.write_log("unknown", posting)
            raise Unknown("SAP didn't answer clearly, and the invoice isn't visible there")
        return document


def approve_and_post(proposals, poster, ask=input):
    """Show each proposal, ask, and send the approved ones. Returns a result for each:
    posted, rejected (by you), refused (by SAP), not sent, or unknown."""
    results = []
    for posting, order in proposals:
        print("\n" + describe(posting, order))
        if poster.unanswered(posting):
            print("  WARNING: this was sent before without a clear answer. Check that it isn't in SAP "
                  "before you say yes")
        if not approved(ask):
            poster.write_log("rejected", posting)
            print("  NOT POSTED: you didn't approve it")
            results.append("rejected")
            continue
        try:
            document = poster.post(posting)
        except Refused as error:
            print(f"  NOT POSTED: {error}")
            results.append("not sent" if isinstance(error, NotSent) else "refused")
        except Unknown as error:
            print(f"  UNCLEAR: {error}. It won't be sent again by itself: look in SAP first")
            results.append("unknown")
        else:
            results.append("posted")
            print(f"  POSTED as document {document}")
    return results
