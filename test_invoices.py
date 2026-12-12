"""Checks the invoice rules without calling Claude (no API key needed).

Run with:  python test_invoices.py
"""

import copy
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from checks import check_invoice, reserve
from invoice_reader import Invoice, ReadError, read_invoice

HERE = Path(__file__).parent
DATA = json.loads((HERE / "purchase_orders.json").read_text(encoding="utf-8"))
TODAY = date(2026, 12, 12)

GOOD = {
    "supplier": "Northwind Paper Demo Ltd", "supplier_vat_id": "GB 000 000 101",
    "bank_account": "demo-bank-0101", "invoice_number": "NW-1", "invoice_date": "2026-12-07",
    "po_number": "4500000101", "currency": "GBP",
    "lines": [
        {"po_item": "00010", "material": "PAPER-A4", "description": "Paper",
         "quantity": "40", "unit_price": "18.50", "amount": "740.00"},
        {"po_item": "20", "material": None, "description": "Toner",
         "quantity": "5", "unit_price": "62.00", "amount": "310.00"},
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
    assert "Duplicate" not in problems(invoice_number="NW-2026-0900", supplier_vat_id="GB000000103")

    # The purchase order
    assert "no purchase order number" in problems(po_number=None)
    assert "doesn't exist" in problems(po_number="4500009999")
    assert "supplier isn't the one" in problems(supplier_vat_id="GB000000103")
    assert "supplier isn't the one" in problems(supplier_vat_id=None)
    assert "bank account isn't" in problems(bank_account="DEMO-BANK-9999")
    assert "bank account isn't" in problems(bank_account=None)
    assert "currency is EUR" in problems(currency="EUR")
    assert "no item 30" in problems({"po_item": "30"})
    assert "no item (none given)" in problems({"po_item": None})
    assert "material PENS" in problems({"material": "PENS"})

    # Price: up to 2% over the order is accepted
    assert "the price is" not in problems({"unit_price": "18.87"})
    assert "the price is 18.88" in problems({"unit_price": "18.88"})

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
    check_reader()
    print("All invoice checks passed.")
