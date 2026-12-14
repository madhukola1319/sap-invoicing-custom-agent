"""Checks an invoice against its purchase order. Plain Python, no AI.

The result is a list of problems in plain English. An empty list means a person
can approve the invoice; it never means the invoice is approved.
"""

import re
from datetime import date
from decimal import Decimal, InvalidOperation

CENT = Decimal("0.01")
PRICE_TOLERANCE = Decimal("0.02")  # like SAP's price tolerance: 2% over the PO is accepted


def number(text):
    """A printed amount as an exact Decimal, or None if it isn't a plain number."""
    try:
        value = Decimal(str(text).strip())
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def close(a, b, allowed=CENT):
    return abs(a - b) <= allowed


def same_id(a, b):
    """Compare IDs without spaces, punctuation or upper and lower case."""
    plain = lambda text: re.sub(r"[^A-Z0-9]", "", str(text or "").upper())
    return bool(plain(a)) and plain(a) == plain(b)


def same_as_any(value, options):
    return any(same_id(value, option) for option in options)


def po_key(invoice):
    """The order number without spaces, as used to look the order up."""
    return re.sub(r"\s", "", invoice.po_number or "")


def item_key(line):
    """Item 00010 and item 10 are the same."""
    return (line.po_item or "").strip().lstrip("0")


def per_text(price, per):
    """35.00 or 35.00 per 100"""
    return f"{price}" if per == 1 else f"{price} per {per}"


def check_amounts(invoice):
    """Does the invoice agree with itself?"""
    problems = []
    totals = [number(v) for v in
              (invoice.net_total, invoice.tax_rate, invoice.tax_total, invoice.gross_total)]
    lines = [(number(l.quantity), number(l.unit_price), number(l.price_per), number(l.amount))
             for l in invoice.lines]
    if None in totals or any(None in line for line in lines):
        return ["An amount couldn't be read as a number"]
    net, rate, tax, gross = totals
    if not lines:
        problems.append("No invoice lines were found")
    if gross <= 0 or any(value <= 0 for line in lines for value in line):
        return problems + ["An amount is zero or negative (credit notes aren't supported yet)"]
    for position, (quantity, price, per, amount) in enumerate(lines, 1):
        if not close(quantity * price / per, amount):
            problems.append(f"Line {position}: {quantity} x {per_text(price, per)} isn't {amount}")
    added_up = sum(line[3] for line in lines)
    if lines and not close(added_up, net):
        problems.append(f"The lines add up to {added_up}, but the net total is {net}")
    # Tax may be rounded on each line, so allow a cent per line
    if not close(net * rate / 100, tax, CENT * max(len(lines), 1)):
        problems.append(f"{rate}% tax on {net} isn't {tax}")
    if not close(net + tax, gross):
        problems.append(f"Net {net} + tax {tax} is {net + tax}, but the invoice total is {gross}")
    return problems


def check_date(invoice, today):
    try:
        day = date.fromisoformat(invoice.invoice_date)
    except ValueError:
        return ["The invoice date couldn't be read"]
    return [f"The invoice date {day} is in the future"] if day > today else []


def check_duplicate(invoice, posted):
    for old in posted:
        if (same_as_any(invoice.supplier_tax_id, old["supplier_tax_ids"])
                and same_id(old["invoice_number"], invoice.invoice_number)):
            return [f"Duplicate: {invoice.invoice_number} was already handled ({old['document']})"]
    return []


def check_against_po(invoice, orders):
    """The three-way match: invoice against order and goods receipt."""
    if not invoice.po_number:
        return ["There's no purchase order number on the invoice"]
    order = orders.get(po_key(invoice))
    if order is None:
        return [f"Purchase order {invoice.po_number} doesn't exist"]

    problems = list(order.get("notes", []))  # what sap_client.py couldn't be sure about
    if not same_as_any(invoice.supplier_tax_id, order["supplier_tax_ids"]):
        problems.append(f"The supplier isn't the one on the purchase order ({order['supplier']})")
    if not same_as_any(invoice.bank_account, order["supplier_bank_accounts"]):
        problems.append("The bank account isn't the one on file for this supplier. "
                        "Confirm it with the supplier by phone, using a number you already have")
    if invoice.currency.upper() != order["currency"]:
        problems.append(f"The currency is {invoice.currency}, but the order is in {order['currency']}")

    billed = {}  # quantities per PO item, in case an item is on several lines
    for position, line in enumerate(invoice.lines, 1):
        key = item_key(line)
        item = order["items"].get(key)
        if item is None:
            problems.append(f"Line {position}: there's no item {line.po_item or '(none given)'} on the order")
            continue
        problems += [f"Line {position}: {note}" for note in item.get("notes", [])]
        if line.material and not same_id(line.material, item["material"]):
            problems.append(f"Line {position}: material {line.material} isn't "
                            f"{item['material'] or 'on the order'}")
        # SAP can price per 100 or per 1000, so compare the price of one
        price, per = number(line.unit_price), number(line.price_per)
        agreed, agreed_per = Decimal(item["unit_price"]), Decimal(item.get("price_per", "1"))
        if price and per and price / per > agreed / agreed_per * (1 + PRICE_TOLERANCE):
            problems.append(f"Line {position}: the price is {per_text(price, per)}, "
                            f"but the order says {per_text(agreed, agreed_per)}")
        billed[key] = billed.get(key, Decimal(0)) + (number(line.quantity) or Decimal(0))
    for key, quantity in billed.items():
        item = order["items"][key]
        # Go by what was received, unless the order says no receipt is expected
        basis = "received" if item.get("receipt_expected", True) else "ordered"
        open_quantity = Decimal(item[basis]) - Decimal(item["invoiced"])
        if quantity > open_quantity:
            problems.append(f"Item {key}: {quantity} billed, but only {max(open_quantity, Decimal(0))} "
                            f"{basis} and not yet invoiced")
    return problems


def reserve(invoice, orders):
    """Count an invoice that passed against its order, so that a second invoice
    can't bill for the same goods."""
    items = orders[po_key(invoice)]["items"]
    for line in invoice.lines:
        item = items[item_key(line)]
        item["invoiced"] = str(Decimal(item["invoiced"]) + number(line.quantity))


def check_invoice(invoice, data, today=None):
    """Run every check. Returns a list of problems, empty if there are none."""
    return (
        check_amounts(invoice)
        + check_date(invoice, today or date.today())
        + check_duplicate(invoice, data["posted_invoices"])
        + check_against_po(invoice, data["purchase_orders"])
    )
