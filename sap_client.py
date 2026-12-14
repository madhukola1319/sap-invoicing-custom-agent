"""Reads purchase orders, receipts, invoices and suppliers from SAP.

Read-only: this file can only send GET requests, so it can't post or change
anything. It uses SAP's free API sandbox (shared sample data) and turns SAP's
answers into the same shape as purchase_orders.json, so checks.py doesn't need
to know where the data came from.

Anything this file doesn't understand becomes a "note" on the order, and a note
always sends the invoice to a person. It never guesses.
"""

import gzip
import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal

SANDBOX = "https://sandbox.api.sap.com/s4hanacloud/sap/opu/odata/sap/"
ORDERS = "API_PURCHASEORDER_PROCESS_SRV/"
INVOICES = "API_SUPPLIERINVOICE_PROCESS_SRV/"
RECEIPTS = "API_MATERIAL_DOCUMENT_SRV/"
PARTNERS = "API_BUSINESS_PARTNER/"

PAGE = 1000
MAX_PAGES = 20

# Goods movements that change how much of an order counts as received
ADDS = {"101", "105", "123"}       # receipt, release from blocked stock, reversed return
SUBTRACTS = {"102", "106", "122"}  # their reversals, and return to supplier
NO_EFFECT = {"103", "104", "124", "125", "543", "544"}  # blocked stock, subcontracting parts


class SapError(Exception):
    """SAP couldn't be reached, or gave an answer we can't use."""


def quoted(text):
    """A value for an OData request. Doubling quotes stops text from an invoice
    changing the meaning of the request."""
    return "'" + str(text).replace("'", "''") + "'"


def plain(number):
    """100.000 -> 100"""
    return format(Decimal(number).normalize(), "f")


class SapClient:
    def __init__(self, api_key, open_url=urllib.request.urlopen):
        self.api_key = api_key
        self.open_url = open_url  # the tests replace this
        self.suppliers = {}

    # --- Requests -----------------------------------------------------------------

    def get(self, path, **options):
        """One GET request. Returns a list of rows, or None if it doesn't exist."""
        url = SANDBOX + urllib.parse.quote(path, safe="/(),='")
        if options:
            url += "?" + urllib.parse.urlencode(
                {f"${name}": value for name, value in options.items()},
                quote_via=urllib.parse.quote)
        request = urllib.request.Request(
            url, headers={"APIKey": self.api_key, "Accept": "application/json"})
        try:
            with self.open_url(request, timeout=60) as response:
                body = response.read()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            if error.code in (401, 403):
                raise SapError("SAP refused the key. Check SAP_API_KEY in .env") from None
            raise SapError(f"SAP answered with error {error.code}") from None
        except (OSError, http.client.HTTPException) as error:
            raise SapError(f"SAP couldn't be reached ({type(error).__name__})") from None
        try:
            if body[:2] == b"\x1f\x8b":  # SAP compresses its answers
                body = gzip.decompress(body)
            data = json.loads(body)["d"]
        except (OSError, EOFError, ValueError, KeyError, TypeError):
            raise SapError("SAP's answer couldn't be understood") from None
        return data["results"] if "results" in data else [data]

    def get_all(self, path, orderby, **options):
        """Every row, page by page. Missing some could hide a duplicate."""
        rows = []
        for page in range(MAX_PAGES):
            batch = self.get(path, top=PAGE, skip=page * PAGE, orderby=orderby, **options)
            if batch is None:  # never mistake an error for an empty list
                raise SapError("SAP couldn't find the data to check against")
            rows += batch
            if len(batch) < PAGE:
                return rows
        raise SapError("There's too much data to check safely")

    # --- Purchase order -------------------------------------------------------------

    def purchase_order(self, number):
        """The order in the shape checks.py uses, or None if it doesn't exist."""
        # The number comes from an invoice, so only accept what a real one looks like
        if not re.fullmatch(r"[0-9]{10}", number):
            return None
        found = self.get(f"{ORDERS}A_PurchaseOrder({quoted(number)})")
        if not found:
            return None
        header = found[0]
        this_order = f"PurchaseOrder eq {quoted(number)}"
        items = self.get_all(f"{ORDERS}A_PurchaseOrderItem", "PurchaseOrderItem", filter=this_order)
        receipts = self.get_all(f"{RECEIPTS}A_MaterialDocumentItem",
                                "MaterialDocumentYear,MaterialDocument,MaterialDocumentItem",
                                filter=this_order)
        billed = self.get_all(f"{INVOICES}A_SuplrInvcItemPurOrdRef",
                              "FiscalYear,SupplierInvoice,SupplierInvoiceItem", filter=this_order)
        credits = self.credit_memos(billed)

        # Invoices can come from a different partner than the goods
        supplier = header.get("InvoicingParty") or header.get("Supplier") or ""
        notes = []
        if header.get("PurchasingDocumentDeletionCode"):
            notes.append("The order is marked as deleted")
        if header.get("ReleaseIsNotCompleted"):
            notes.append("The order hasn't been fully approved (released) in SAP")
        order = {
            **self.supplier(supplier),
            "supplier_id": supplier,
            "company_code": header["CompanyCode"],
            "currency": header["DocumentCurrency"],
            "notes": notes,
            "items": {},
        }
        for item in items:
            key = item["PurchaseOrderItem"].lstrip("0")
            mine = lambda rows: [r for r in rows if r["PurchaseOrderItem"].lstrip("0") == key]
            order["items"][key] = self.order_item(item, mine(receipts), mine(billed), credits)
        return order

    def order_item(self, item, receipts, billed, credits):
        notes = []
        unit = item["PurchaseOrderQuantityUnit"]
        if item.get("PurchasingDocumentDeletionCode"):
            notes.append("it's deleted or blocked on the order")
        if item.get("IsReturnsItem"):
            notes.append("it's a return item, which isn't supported yet")
        if item.get("IsFinallyInvoiced"):
            notes.append("it's marked as finally invoiced")
        if item["OrderPriceUnit"] != unit:
            notes.append(f"it's ordered in {unit} but priced in {item['OrderPriceUnit']}, "
                         "which isn't supported yet")
        price, price_per = Decimal(item["NetPriceAmount"]), Decimal(item["NetPriceQuantity"])
        if price <= 0 or price_per <= 0:
            notes.append("it has no price on the order")
            price_per = max(price_per, Decimal(1))

        received = Decimal(0)
        for row in receipts:
            movement, quantity = row["GoodsMovementType"], Decimal(row["QuantityInEntryUnit"])
            if movement in NO_EFFECT:
                continue
            if movement not in ADDS | SUBTRACTS:
                notes.append(f"it has goods movement {movement}, which isn't supported yet")
            elif row["EntryUnit"] != unit:
                notes.append(f"it was received in {row['EntryUnit']} but ordered in {unit}, "
                             "which isn't supported yet")
            else:
                received += quantity if movement in ADDS else -quantity

        invoiced = Decimal(0)
        for row in billed:
            # Later price corrections and delivery costs don't bill any more goods
            if row.get("IsSubsequentDebitCredit") or row.get("SuplrInvcDeliveryCostCndnType"):
                continue
            quantity = Decimal(row["QuantityInPurchaseOrderUnit"])
            is_credit = credits[row["SupplierInvoice"], row["FiscalYear"]]
            invoiced += -quantity if is_credit else quantity

        return {
            "material": item["Material"], "description": item["PurchaseOrderItemText"],
            "unit_price": plain(price), "price_per": plain(price_per),
            "ordered": plain(item["OrderQuantity"]), "received": plain(received),
            "invoiced": plain(invoiced),
            "unit": unit, "tax_code": item.get("TaxCode") or "",
            "gr_based": bool(item["InvoiceIsGoodsReceiptBased"]),
            "receipts": self.open_receipts(receipts, billed, credits),
            "receipt_expected": bool(item["GoodsReceiptIsExpected"] or item["InvoiceIsGoodsReceiptBased"]),
            "notes": sorted(set(notes)),
        }

    def open_receipts(self, receipts, billed, credits):
        """What's left to invoice on each goods receipt, oldest first.

        None means that it can't be worked out, so nobody should choose one."""
        left = {}
        name = lambda row, document, year, item: (row.get(document), row.get(year),
                                                  str(row.get(item) or "").lstrip("0"))
        for row in receipts:
            if row["GoodsMovementType"] == "101":
                left[name(row, "MaterialDocument", "MaterialDocumentYear", "MaterialDocumentItem")] = \
                    Decimal(row["QuantityInEntryUnit"])
        changes = [(name(row, "ReversedMaterialDocument", "ReversedMaterialDocumentYear",
                         "ReversedMaterialDocumentItem"),
                    Decimal(row["QuantityInEntryUnit"]) * (1 if row["GoodsMovementType"] in ADDS else -1))
                   for row in receipts if row["GoodsMovementType"] not in NO_EFFECT | {"101"}]
        for row in billed:
            if row.get("IsSubsequentDebitCredit") or row.get("SuplrInvcDeliveryCostCndnType"):
                continue
            quantity = Decimal(row["QuantityInPurchaseOrderUnit"])
            changes.append((name(row, "ReferenceDocument", "ReferenceDocumentFiscalYear", "ReferenceDocumentItem"),
                            quantity if credits[row["SupplierInvoice"], row["FiscalYear"]] else -quantity))
        for receipt, change in changes:
            if receipt not in left:
                return None
            left[receipt] += change
        if any(quantity < 0 for quantity in left.values()):
            return None
        return [{"document": document, "year": year, "item": item, "open": plain(quantity)}
                for (document, year, item), quantity in left.items()]

    def credit_memos(self, billed):
        """Which invoices are credit memos? SAP reverses an invoice by posting one."""
        result = {}
        for number, year in {(row["SupplierInvoice"], row["FiscalYear"]) for row in billed}:
            found = self.get(f"{INVOICES}A_SupplierInvoice("
                             f"SupplierInvoice={quoted(number)},FiscalYear={quoted(year)})")
            # If it can't be seen, count it as billed: that's the careful choice
            result[number, year] = bool(found and found[0]["SupplierInvoiceIsCreditMemo"])
        return result

    # --- Supplier ---------------------------------------------------------------------

    def supplier(self, number):
        if number not in self.suppliers:
            found = self.get(f"{PARTNERS}A_Supplier({quoted(number)})") if number else None
            partner = f"BusinessPartner eq {quoted(number)}"
            banks = self.get(f"{PARTNERS}A_BusinessPartnerBank", filter=partner) if found else []
            taxes = self.get(f"{PARTNERS}A_BusinessPartnerTaxNumber", filter=partner) if found else []
            self.suppliers[number] = {
                "supplier": found[0]["SupplierName"] if found else "(unknown)",
                "supplier_bank_accounts": [
                    account for bank in banks or [] for account in (bank.get("IBAN"), bank.get("BankAccount"))
                    if account],
                "supplier_tax_ids": [tax["BPTaxNumber"] for tax in taxes or [] if tax.get("BPTaxNumber")],
            }
        return dict(self.suppliers[number])

    def posted_invoices(self, order):
        """What this supplier has already billed, leaving out reversed invoices."""
        rows = self.get_all(
            f"{INVOICES}A_SupplierInvoice", "FiscalYear,SupplierInvoice",
            filter=f"InvoicingParty eq {quoted(order['supplier_id'])}",
            select="SupplierInvoice,FiscalYear,SupplierInvoiceIDByInvcgParty,"
                   "SupplierInvoiceIsCreditMemo,ReverseDocument")
        return [
            {"supplier_tax_ids": order["supplier_tax_ids"],
             "invoice_number": row["SupplierInvoiceIDByInvcgParty"],
             "document": f"SAP document {row['SupplierInvoice']}/{row['FiscalYear']}"}
            for row in rows
            if row["SupplierInvoiceIDByInvcgParty"]
            and not row["SupplierInvoiceIsCreditMemo"] and not row["ReverseDocument"]
        ]
