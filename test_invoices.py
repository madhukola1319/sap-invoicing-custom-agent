"""Checks the invoice rules without calling Claude or SAP (no API key needed).

Run with:  python test_invoices.py
"""

import contextlib
import copy
import gzip
import io
import json
import tempfile
import threading
import urllib.error
import urllib.parse
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from checks import check_invoice, reserve
from invoice_reader import Invoice, ReadError, read_invoice
from posting import (LINES, Poster, PostingError, Refused, Unknown, add_posted, approve_and_post, approved,
                     build_posting, describe)
from practice_sap import SERVICE, DemoOrders, PracticeSap, make_server
from process_invoices import load_from_sap
from sap_client import SapClient, SapError
from storage import LocalFile

HERE = Path(__file__).parent
DATA = json.loads((HERE / "purchase_orders.json").read_text(encoding="utf-8"))
TODAY = date(2026, 12, 12)

GOOD = {
    "supplier": "Northwind Paper Demo Ltd", "supplier_tax_id": "GB 000 000 101",
    "bank_account": "demo-bank-0101", "invoice_number": "NW-1", "invoice_date": "2026-12-07",
    "po_number": "4500000101", "currency": "GBP",
    "lines": [
        {"po_item": "00010", "material": "PAPER-A4", "description": "Paper",
         "quantity": "40", "unit_price": "18.50", "price_per": "1", "amount": "740.00"},
        {"po_item": "20", "material": None, "description": "Toner",
         "quantity": "5", "unit_price": "62.00", "price_per": "1", "amount": "310.00"},
    ],
    "net_total": "1050.00", "tax_rate": "20", "tax_total": "210.00", "gross_total": "1260.00",
}


def invoice(line=None, **changes):
    """The good invoice with some details changed (line= changes its first line)."""
    details = copy.deepcopy(GOOD)
    details.update(changes)
    details["lines"][0].update(line or {})
    return Invoice(**details)


def problems(*args, **changes):
    return " / ".join(check_invoice(invoice(*args, **changes), copy.deepcopy(DATA), TODAY))


def check_rules():
    assert problems() == ""  # spaces, leading zeros and letter case don't matter

    # The invoice must agree with itself
    assert "isn't 740.00" in problems({"quantity": "41"})
    assert "lines add up to" in problems(net_total="1060.00")
    assert "20% tax" in problems(tax_total="200.00")
    assert "invoice total is 1300.00" in problems(gross_total="1300.00")
    assert problems(gross_total="1260.01") == ""  # a cent of rounding is fine
    for bad in ("1,260.00", "NaN", "Infinity", "", "free"):
        assert "couldn't be read as a number" in problems(gross_total=bad), bad
    assert "zero or negative" in problems(gross_total="-1260.00")
    assert "No invoice lines" in " / ".join(
        check_invoice(Invoice(**{**GOOD, "lines": []}), copy.deepcopy(DATA), TODAY))

    # Dates and duplicates
    assert "in the future" in problems(invoice_date="2026-12-13")
    assert "couldn't be read" in problems(invoice_date="7 December")
    assert "Duplicate" in problems(invoice_number="nw 2026 0900")
    assert "Duplicate" not in problems(invoice_number="NW-2026-0900", supplier_tax_id="GB000000103")

    # The purchase order
    assert "no purchase order number" in problems(po_number=None)
    assert "doesn't exist" in problems(po_number="4500009999")
    assert "supplier isn't the one" in problems(supplier_tax_id="GB000000103")
    assert "supplier isn't the one" in problems(supplier_tax_id=None)
    assert "bank account isn't" in problems(bank_account="DEMO-BANK-9999")
    assert "bank account isn't" in problems(bank_account=None)
    assert "currency is EUR" in problems(currency="EUR")
    assert "no item 30" in problems({"po_item": "30"})
    assert "no item (none given)" in problems({"po_item": None})
    assert "material PENS" in problems({"material": "PENS"})

    # Price: up to 2% over the order is accepted
    assert "the price is" not in problems({"unit_price": "18.87"})
    assert "the price is 18.88" in problems({"unit_price": "18.88"})

    # Prices per 100: 1850.00 per 100 is the same as 18.50 each
    per_100 = {"unit_price": "1850.00", "price_per": "100"}
    assert problems(per_100) == ""
    assert "1900.00 per 100, but the order says 18.50" in problems({**per_100, "unit_price": "1900.00"})
    assert "zero or negative" in problems({"price_per": "0"})

    # Quantity: 60 received. Two lines for one item count together
    assert "61 billed, but only 60 received" in problems({"quantity": "61"})
    two_lines = copy.deepcopy(GOOD)
    two_lines["lines"][1].update(po_item="10", quantity="21")
    assert "61 billed" in " / ".join(check_invoice(Invoice(**two_lines), copy.deepcopy(DATA), TODAY))


def check_reserve():
    """A second invoice can't bill for goods that an earlier one already used."""
    data = copy.deepcopy(DATA)
    assert check_invoice(invoice(), data, TODAY) == []
    reserve(invoice(), data["purchase_orders"])
    second = check_invoice(invoice(invoice_number="NW-2"), data, TODAY)
    assert second == ["Item 10: 40 billed, but only 20 received and not yet invoiced"], second


def order_row(**changes):
    return {"PurchaseOrder": "4500000001", "PurchaseOrderItem": "00010", "Material": "PAPER-A4",
            "PurchaseOrderItemText": "Paper", "PurchasingDocumentDeletionCode": "", "IsReturnsItem": False,
            "IsFinallyInvoiced": False, "PurchaseOrderQuantityUnit": "PC", "OrderPriceUnit": "PC",
            "NetPriceAmount": "1850.00", "NetPriceQuantity": "100", "OrderQuantity": "100",
            "GoodsReceiptIsExpected": True, "InvoiceIsGoodsReceiptBased": False,
            "TaxCode": "I0", **changes}


def movement(kind, quantity, unit="PC", document="50", reverses=None):
    return {"PurchaseOrderItem": "10", "GoodsMovementType": kind, "QuantityInEntryUnit": quantity,
            "EntryUnit": unit, "MaterialDocument": document, "MaterialDocumentYear": "2026",
            "MaterialDocumentItem": "0001", "ReversedMaterialDocument": reverses or "",
            "ReversedMaterialDocumentYear": "2026" if reverses else "0000",
            "ReversedMaterialDocumentItem": "1" if reverses else "0"}


def billed(document, quantity, **changes):
    return {"PurchaseOrderItem": "10", "SupplierInvoice": document, "FiscalYear": "2026",
            "QuantityInPurchaseOrderUnit": quantity, "IsSubsequentDebitCredit": "",
            "SuplrInvcDeliveryCostCndnType": "", **changes}


def fake_sap(item=None, receipts=(), refs=(), credits=(), posted=(), broken=None):
    """A SapClient whose requests are answered from here. Returns it and its requests."""
    asked = []

    def open_url(request, timeout):
        asked.append(request)
        url = urllib.parse.unquote(request.full_url)
        path, _, query = url.split("odata/sap/")[1].partition("?")
        name = path.split("/")[1].split("(")[0]
        if broken and name == broken[0]:
            raise urllib.error.HTTPError(url, broken[1], "error", {}, None)
        rows = {
            "A_PurchaseOrder": {"CompanyCode": "1710", "Supplier": "S1", "InvoicingParty": "", "DocumentCurrency": "GBP",
                                "PurchasingDocumentDeletionCode": "", "ReleaseIsNotCompleted": False},
            "A_PurchaseOrderItem": [order_row(**(item or {}))],
            "A_MaterialDocumentItem": list(receipts),
            "A_SuplrInvcItemPurOrdRef": list(refs),
            "A_SupplierInvoice": (list(posted) if "(" not in path else
                                  {"SupplierInvoiceIsCreditMemo": "X" if any(c in path for c in credits) else ""}),
            "A_Supplier": {"SupplierName": "Northwind Paper Demo Ltd"},
            "A_BusinessPartnerBank": [{"IBAN": "", "BankAccount": "OTHER"},
                                      {"IBAN": "", "BankAccount": "DEMO-BANK-0101"}],
            "A_BusinessPartnerTaxNumber": [{"BPTaxNumber": "GB000000101"}],
        }[name]
        if isinstance(rows, list):
            skip = int(dict(urllib.parse.parse_qsl(query)).get("$skip", 0))
            rows = {"results": rows[skip:skip + 1000]}
        return io.BytesIO(gzip.compress(json.dumps({"d": rows}).encode()))

    return SapClient("test-key", open_url), asked


def check_sap():
    """SAP's data is turned into the right order, and doubt never becomes a yes."""
    item = lambda **answers: fake_sap(**answers)[0].purchase_order("4500000001")["items"]["10"]

    # Received: receipts minus reversals and returns. Blocked stock doesn't count
    found = item(receipts=[movement("101", "80"), movement("102", "10"), movement("122", "5"),
                           movement("103", "50")])
    assert (found["received"], found["unit_price"], found["price_per"]) == ("65", "1850", "100"), found
    assert found["notes"] == [] and found["receipt_expected"]
    # Invoiced: a reversal (credit memo) gives the quantity back
    found = item(refs=[billed("51", "30"), billed("52", "30"), billed("53", "20"),
                       billed("54", "9", IsSubsequentDebitCredit="X"),
                       billed("55", "9", SuplrInvcDeliveryCostCndnType="FRA1")], credits=["'52'"])
    assert found["invoiced"] == "20", found

    # Each receipt: what was reversed or invoiced is no longer open
    bill = lambda document, quantity: billed(document, quantity, ReferenceDocument="71",
                                             ReferenceDocumentFiscalYear="2026", ReferenceDocumentItem="1")
    moves = [movement("101", "30", document="70"), movement("102", "30", document="72", reverses="70"),
             movement("101", "50", document="71")]
    found = item(receipts=moves, refs=[bill("51", "20"), bill("52", "20"), bill("53", "5")], credits=["'52'"])
    assert [(r["document"], r["open"]) for r in found["receipts"]] == [("70", "0"), ("71", "45")], found
    assert item(receipts=moves, refs=[billed("51", "5")])["receipts"] is None  # names no receipt
    assert item(receipts=[movement("101", "5"), movement("122", "1")])["receipts"] is None

    # Anything unusual sends the invoice to a person
    for answers, note in [
        ({"receipts": [movement("641", "5")]}, "goods movement 641"),
        ({"receipts": [movement("101", "5", "BOX")]}, "received in BOX"),
        ({"item": {"OrderPriceUnit": "KG"}}, "priced in KG"),
        ({"item": {"PurchasingDocumentDeletionCode": "L"}}, "deleted or blocked"),
        ({"item": {"IsReturnsItem": True}}, "return item"),
        ({"item": {"IsFinallyInvoiced": True}}, "finally invoiced"),
        ({"item": {"NetPriceAmount": "0"}}, "no price"),
    ]:
        assert note in " / ".join(item(**answers)["notes"]), note

    def run(**answers):
        details = copy.deepcopy(GOOD)
        details.update(po_number="4500000001", net_total="740.00", tax_total="148.00", gross_total="888.00")
        details["lines"] = details["lines"][:1]
        data = {"purchase_orders": {}, "posted_invoices": [], "suppliers_loaded": set()}
        load_from_sap(fake_sap(**answers)[0], Invoice(**details), data)
        return " / ".join(check_invoice(Invoice(**details), data, TODAY))

    received = [movement("101", "40")]
    old = {"SupplierInvoice": "51", "FiscalYear": "2026", "SupplierInvoiceIDByInvcgParty": "NW 1",
           "SupplierInvoiceIsCreditMemo": "", "ReverseDocument": ""}
    other = {**old, "SupplierInvoiceIDByInvcgParty": "X"}
    assert run(receipts=received) == ""
    assert "only 0 received" in run()
    assert run(item={"GoodsReceiptIsExpected": False}) == ""  # so it goes by the 100 ordered
    assert "goods movement 641" in run(receipts=received + [movement("641", "1")])
    assert "Duplicate" in run(receipts=received, posted=[other] * 1000 + [old])  # on page two
    assert run(receipts=received, posted=[{**old, "ReverseDocument": "52"}]) == ""

    # An error is never mistaken for "nothing found"
    for broken in [("A_SupplierInvoice", 404), ("A_SuplrInvcItemPurOrdRef", 404),
                   ("A_PurchaseOrder", 500), ("A_PurchaseOrder", 401)]:
        try:
            run(receipts=received, broken=broken)
            raise AssertionError(f"{broken} was ignored")
        except SapError as error:
            assert "test-key" not in str(error)

    # The order number comes from an invoice, so odd ones never reach SAP
    sap, asked = fake_sap()
    for bad in ("4500000001' or '1' eq '1", "../x", "45", "\u0664500000001"):
        assert sap.purchase_order(bad) is None
    assert asked == []
    sap.purchase_order("4500000001")
    assert asked and all(request.get_method() == "GET" for request in asked)


def refused(call, kind):
    """The message of the error that call() must raise."""
    try:
        call()
    except kind as error:
        return str(error)
    raise AssertionError(f"expected {kind.__name__}")


def check_building():
    order = copy.deepcopy(DATA["purchase_orders"]["4500000101"])
    posting = build_posting(invoice(), order, TODAY)
    lines = posting[LINES]["results"]
    # 40 fits in the receipt of 45, and 5 toners in the receipt of 10
    assert [(l["ReferenceDocument"], l["ReferenceDocumentItem"], l["QuantityInPurchaseOrderUnit"], l["TaxCode"])
            for l in lines] == [("5000000001", "1", "40", "V1"), ("5000000001", "2", "5", "V1")], lines
    assert posting["PostingDate"] == "/Date(1797033600000)/"  # 12 December 2026
    assert order == DATA["purchase_orders"]["4500000101"]  # nothing is used up until it's reserved

    # 50 needs both receipts, and the amounts still add up to the cent
    split = build_posting(invoice({"quantity": "50", "amount": "925.01"}), order, TODAY)[LINES]["results"]
    assert [(l["QuantityInPurchaseOrderUnit"], l["SupplierInvoiceItemAmount"]) for l in split[:2]] == \
        [("45", "832.51"), ("5", "92.50")], split
    exact = build_posting(invoice({"quantity": "15"}), order, TODAY)[LINES]["results"]
    assert exact[0]["ReferenceDocument"] == "5000000003"  # an exact fit wins

    # If anything is unclear, there's no posting
    assert "no tax code for 7%" in refused(lambda: build_posting(invoice(tax_rate="7"), order), PostingError)
    assert "16 characters" in refused(lambda: build_posting(invoice(invoice_number="X" * 17), order), PostingError)
    order["items"]["10"]["receipts"] = None
    assert "unclear which goods receipt" in refused(lambda: build_posting(invoice(), order), PostingError)
    order["items"]["10"]["gr_based"] = False
    assert "ReferenceDocument" not in build_posting(invoice(), order)[LINES]["results"][0]

    # The person sees the posting itself, and only a typed yes counts
    order = copy.deepcopy(DATA["purchase_orders"]["4500000101"])
    order["items"]["10"]["tax_code"] = "V9"
    order["supplier"] = "Evil\x1b[2J\nPO"
    shown = describe(posting, order)
    assert "goods receipt 5000000001/1: 40 PC" in shown and "= 1260.00 GBP" in shown, shown
    assert "the order has tax code V9" in shown and "\x1b" not in shown and "\nPO" not in shown, shown
    for answer, expected in {"yes": True, " YES ": True, "y": False, "": False, "no": False,
                             "yes please": False}.items():
        assert approved(lambda _: answer) is expected, answer

    def no_answer(question):
        raise EOFError
    assert approved(no_answer) is False


def check_posting():
    """Post to the practice SAP over HTTP, including when things go wrong."""
    for url in ("https://sandbox.api.sap.com/", "http://127.0.0.1.example.com/", "http://127.0.0.1@example.com/"):
        refused(lambda: Poster(url), PostingError)

    def posting(**changes):
        return build_posting(invoice(**changes), DATA["purchase_orders"]["4500000101"], TODAY)

    @contextlib.contextmanager
    def practice(fail=None):
        with tempfile.TemporaryDirectory() as folder:
            sap = PracticeSap(DemoOrders(copy.deepcopy(DATA)), LocalFile(Path(folder) / "sap.json"))
            server = make_server(sap, port=0, fail=fail)
            server.RequestHandlerClass.log_message = lambda *args: None
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                yield sap, Poster(f"http://127.0.0.1:{server.server_port}{SERVICE}",
                                  LocalFile(Path(folder) / "log.jsonl"), timeout=10)
            finally:
                server.shutdown()
                server.server_close()

    events = lambda poster: [json.loads(row)["event"] for row in poster.log.read_text().splitlines()]

    with practice() as (sap, poster):
        with contextlib.redirect_stdout(io.StringIO()):
            proposal = (posting(), DATA["purchase_orders"]["4500000101"])
            assert approve_and_post([proposal], poster, lambda _: "no") == ["rejected"]
            assert poster.orders_from() == "demo"
        assert sap.invoices == [] and events(poster) == ["rejected"]
        assert poster.post(posting()) == "5199000001/2026"
        assert "already in SAP" in refused(lambda: poster.post(posting()), Refused)
        assert len(sap.invoices) == 1

        # The practice SAP makes its own checks
        assert "more than the 20 left" in refused(lambda: poster.post(posting(invoice_number="NW-2")), Refused)

        def changed(line=None, **changes):
            new = {**posting(invoice_number="NW-3"), **changes}
            new[LINES]["results"][0].update({"QuantityInPurchaseOrderUnit": "5", **(line or {})})
            return refused(lambda: poster.post(new), Refused)
        assert "goods receipt 5000000001" in changed({"QuantityInPurchaseOrderUnit": "6"})
        assert "balance isn't zero" in changed(InvoiceGrossAmount="1300.00")
        assert "balance isn't zero" in changed({"TaxCode": "V2"})
        assert "needs a reference" in changed({"ReferenceDocument": "1"})
        assert "CompanyCode" in changed(CompanyCode="1710")
        assert "already been entered" in changed(SupplierInvoiceIDByInvcgParty="NW 2026 0900")
        assert "couldn't be understood" in changed({"SupplierInvoiceItemAmount": "lots"})
        assert len(sap.invoices) == 1

        # The next run knows what was posted
        data = copy.deepcopy(DATA)
        add_posted("4500000101", data["purchase_orders"]["4500000101"], poster.posted(), data)
        again = " / ".join(check_invoice(invoice(), data, TODAY))
        assert "Duplicate" in again and "only 20 received" in again, again
        assert data["purchase_orders"]["4500000101"]["items"]["10"]["receipts"][0]["open"] == "5"
        assert PracticeSap(DemoOrders(DATA), sap.file).invoices == sap.invoices  # survives a restart

    # The answer gets lost after posting: it's found in SAP, so it's there exactly once
    with practice("lost-answer") as (sap, poster):
        assert poster.post(posting()) == "5199000001/2026"
        assert len(sap.invoices) == 1 and events(poster) == ["sending", "posted"]

    # Lost before posting: not sent again by itself, and the next run warns
    for failure in ("lost-request", "busy"):
        with practice(failure) as (sap, poster):
            refused(lambda: poster.post(posting()), Unknown)
            assert sap.invoices == [] and events(poster) == ["sending", "unknown"]
            assert poster.unanswered(posting())
            assert poster.post(posting()) and not poster.unanswered(posting())  # after a new yes

    # SAP isn't running: nothing is sent
    assert "wasn't sent" in refused(lambda: poster.post(posting()), Refused)


def check_reader():
    """The right request is sent, and an unfinished answer is never used."""
    sent = {}

    def fake_client(stop_reason):
        def parse(**request):
            sent.update(request)
            return SimpleNamespace(stop_reason=stop_reason, parsed_output=invoice(),
                                   usage=SimpleNamespace(input_tokens=1_000_000, output_tokens=0))
        return SimpleNamespace(messages=SimpleNamespace(parse=parse))

    pdf = HERE / "demo_invoices" / "08_trick_new_bank.pdf"
    result, cost = read_invoice(pdf, fake_client("end_turn"))
    assert result.invoice_number == "NW-1" and abs(cost - 0.10) < 1e-9
    assert "trick" not in str(sent)  # the file name gives the answer away, so it isn't sent
    for reason in ("refusal", "max_tokens"):
        try:
            read_invoice(pdf, fake_client(reason))
            raise AssertionError("an unfinished answer was used")
        except ReadError:
            pass


if __name__ == "__main__":
    check_rules()
    check_reserve()
    check_sap()
    check_building()
    check_posting()
    check_reader()
    print("All invoice checks passed.")
