"""The approval desk behind the web page: every invoice, its status, and what you can do.

web.py shows what's here. Invoices arrive by email, are checked, and then wait for you:

    waiting   passed every check. Approve and post it, or reject it
    review    a check found a problem, or SAP refused it
    failed    it couldn't be read or checked. Try again
    unclear   it was sent, but SAP's answer got lost. Look in SAP
    posted, rejected

Everything is kept in invoices.json, in results/ or in the database (see storage.py), so
a restart loses nothing.
"""

import json
import secrets
import threading
from collections import deque
from datetime import date, datetime
from decimal import Decimal
from pathlib import PurePosixPath

import anthropic

from email_invoices import Watcher
from posting import LINES, NotSent, Refused, Unknown, printable, sap_date
from process_invoices import check_one, start_data
from storage import StorageError


class Changed(Exception):
    """The invoice isn't in the state that the person saw on the page."""


class Desk:
    def __init__(self, sap, client, poster, folder):
        self.sap, self.client, self.poster = sap, client, poster
        self.folder, self.file = folder, folder.file("invoices.json")
        self.lock = threading.RLock()       # for the records: held only for a moment
        self.checking = threading.Lock()    # one check at a time, so that two invoices
        #                                     can't both claim the same goods receipt
        self.messages = deque(maxlen=20)
        self.records = json.loads(self.file.read_text() or "{}")
        for record in self.records.values():  # the program stopped in the middle of something
            if record["status"] == "posting":
                record.update(status="unclear", note="The program stopped while this was being posted")
            elif record["status"] == "checking":
                record.update(status="failed", note="The program stopped while this was being checked")

    # --- Records ------------------------------------------------------------------------

    def log(self, text, public=None):
        """Show a message on the page and print it. public= is printed instead, so that
        Render's logs don't collect email addresses and subjects."""
        now = f"{datetime.now():%H:%M:%S}"
        print(printable(f"{now}  {public or text}"), flush=True)
        self.messages.appendleft(printable(f"{now}  {text}"))

    def pdf(self, name):
        return self.folder.file(f"email_invoices/{name}")

    def save(self):
        self.file.write_text(json.dumps(self.records, indent=1))

    def update(self, key, **changes):
        """Change a record. Its new version makes older buttons on the page invalid."""
        with self.lock:
            self.records[key].update(changes, version=secrets.token_hex(8),
                                     changed=datetime.now().isoformat(timespec="seconds"))
            self.save()

    def take(self, key, version, allowed, status):
        """Claim a record for one action. A second click, or an old page, gets Changed."""
        with self.lock:
            record = self.records.get(key)
            if record is None or record["version"] != version or record["status"] not in allowed:
                raise Changed("That invoice has changed since the page was loaded. Please look again")
            self.update(key, status=status, note="")
            return dict(record)

    def listing(self):
        """Copies of all records, newest first."""
        with self.lock:
            records = [dict(record, id=key) for key, record in self.records.items()]
        return sorted(records, key=lambda r: r["received"], reverse=True)

    # --- Checking ------------------------------------------------------------------------

    def add(self, key, file, name, sender, subject):
        """A PDF from an email. Already waiting? Then there's nothing to do."""
        with self.lock:
            old = self.records.get(key)
            if old and old["status"] == "waiting":
                return
            if old and old["status"] != "failed":  # the email was marked as unread again
                key = f"{key}_{secrets.token_hex(3)}"
            self.records[key] = {"file": PurePosixPath(file.name).name, "name": printable(name)[:100], "sender": sender,
                                 "subject": printable(subject), "received": datetime.now().isoformat()}
            self.update(key, status="checking", note="")
        self.check(key)

    def check(self, key):
        """Read and check one PDF, and store the result."""
        file = self.pdf(self.records[key]["file"])
        with self.checking:
            try:
                # First the waiting ones, then SAP's: an invoice approved in between is
                # then in both, instead of in neither
                waiting = self.claimed(key)
                practice = self.poster.posted()
                posted = {(old["InvoicingParty"], old["SupplierInvoiceIDByInvcgParty"]) for old in practice}
                practice = practice + [old for old in waiting if
                                       (old["InvoicingParty"], old["SupplierInvoiceIDByInvcgParty"]) not in posted]
                result = check_one(file, self.client, self.sap, start_data(self.sap, practice), practice)
            except anthropic.AuthenticationError:
                return self.update(key, status="failed", note="The Claude API key was refused. "
                                                              "Check ANTHROPIC_API_KEY in .env")
            except Unknown as error:
                return self.update(key, status="failed", note=str(error))
            except StorageError:
                raise  # it couldn't be saved as failed either
            except Exception as error:  # whatever it is, it must never look like a good invoice
                self.log(f"Unexpected problem: {type(error).__name__}: {error}")
                return self.update(key, status="failed", note=f"Unexpected problem ({type(error).__name__})")

            invoice = result.invoice
            details = {"problems": [printable(problem) for problem in result.problems], "posting": None}
            if invoice:
                details["invoice"] = {name: printable(getattr(invoice, name) or "") for name in (
                    "supplier", "invoice_number", "invoice_date", "po_number", "gross_total", "currency")}
            if result.error:
                return self.update(key, status="failed", note=printable(result.error), **details)
            if result.problems:
                return self.update(key, status="review", **details)
            items = {line["PurchaseOrderItem"] for line in result.posting[LINES]["results"]}
            details.update(
                posting=result.posting, supplier=printable(result.order["supplier"]),
                items={i: {"description": printable(result.order["items"][i]["description"]),
                           "tax_code": result.order["items"][i]["tax_code"]} for i in items},
                warning="This was sent before without a clear answer. Check that it isn't in SAP before you "
                        "approve it" if self.poster.unanswered(result.posting) else "")
            self.update(key, status="waiting", **details)

    def claimed(self, key):
        """Postings that aren't in SAP yet but already use up goods receipts."""
        with self.lock:
            return [{**record["posting"], "Where": f"{record['status']} on this page"}
                    for other, record in self.records.items()
                    if other != key and record["status"] in ("waiting", "posting", "unclear")]

    # --- What the person can do ----------------------------------------------------------

    def approve(self, key, version):
        record = self.take(key, version, ["waiting"], "posting")
        posting = {**record["posting"], "PostingDate": sap_date(date.today())}
        try:
            document = self.poster.post(posting)
        except NotSent as error:
            self.update(key, status="waiting", note=f"Not posted: {error}")
        except Refused as error:
            self.update(key, status="review", problems=[f"SAP refused it: {error}"])
        except StorageError:
            raise  # it's still saved as "posting", so after a restart it's "unclear"
        except Exception as error:  # it may have been sent, so never call it unposted
            if not isinstance(error, Unknown):
                self.log(f"Unexpected problem while posting: {type(error).__name__}: {error}")
            self.update(key, status="unclear", note="SAP didn't answer clearly, so it may or may not be posted")
        else:
            self.update(key, status="posted", document=document)
            self.log(f"Posted {posting['SupplierInvoiceIDByInvcgParty']} as document {document}")

    def reject(self, key, version):
        record = self.take(key, version, ["waiting"], "rejected")
        self.poster.write_log("rejected", record["posting"])

    def check_again(self, key, version):
        self.take(key, version, ["review", "failed", "rejected"], "checking")
        self.check(key)

    def look_in_sap(self, key, version):
        """After a lost answer: is it there? This never sends anything."""
        record = self.take(key, version, ["unclear"], "posting")
        try:
            document = self.poster.find(record["posting"])
        except Exception:
            self.update(key, status="unclear", note="SAP isn't answering. Try again later")
            return
        if document:
            self.poster.write_log("posted", record["posting"], document)
            self.update(key, status="posted", document=document)
        else:
            self.update(key, status="waiting", warning="This was sent before without a clear answer, and it isn't "
                                                       "in SAP now. Approving sends it again")


class DeskWatcher(Watcher):
    """Puts emailed invoices on the desk, instead of asking in the terminal."""

    def __init__(self, desk, **options):
        super().__init__(desk.sap, desk.client, desk.poster, folder=desk.folder, log=desk.log, **options)
        self.desk = desk
        self.handled = set()  # done, but not marked as read yet

    def handle(self, uid, sender, subject, pdfs):
        if uid not in self.handled:
            self.log(f'Email from {sender}: "{subject}", {len(pdfs)} PDF(s)',
                     public=f"An email arrived with {len(pdfs)} PDF(s)")
            for file, (name, _) in zip(self.save_pdfs(uid, pdfs), pdfs):
                self.desk.add(PurePosixPath(file.name).stem, file, name, sender, subject)
            self.handled.add(uid)
        return True  # it's on the page now, also if it failed, so the email is done

    def mark_read(self, uid):
        super().mark_read(uid)
        self.handled.discard(uid)


def view(record):
    """What the page shows. Amounts and receipts come from the posting itself, so
    what you approve is what gets sent."""
    posting = record.get("posting")
    shown = {**record, "lines": [], "warnings": [w for w in [record.get("warning")] if w]}
    if posting:
        net = sum(Decimal(line["SupplierInvoiceItemAmount"]) for line in posting[LINES]["results"])
        gross = Decimal(posting["InvoiceGrossAmount"])
        shown.update(net=str(net), tax=str(gross - net), gross=str(gross), currency=posting["DocumentCurrency"],
                     number=posting["SupplierInvoiceIDByInvcgParty"], supplier_id=posting["InvoicingParty"],
                     company=posting["CompanyCode"])
        for line in posting[LINES]["results"]:
            item = record["items"][line["PurchaseOrderItem"]]
            shown["lines"].append({
                "po": f"{line['PurchaseOrder']} / {line['PurchaseOrderItem']}",
                "receipt": f"{line['ReferenceDocument']} / {line['ReferenceDocumentItem']}"
                           if "ReferenceDocument" in line else "none expected",
                "description": item["description"], "tax_code": line["TaxCode"],
                "quantity": f"{line['QuantityInPurchaseOrderUnit']} {line['PurchaseOrderQuantityUnit']}",
                "amount": line["SupplierInvoiceItemAmount"]})
            if item["tax_code"] and item["tax_code"] != line["TaxCode"]:
                shown["warnings"].append(f"The order has tax code {item['tax_code']}, "
                                         f"but this would be posted with {line['TaxCode']}")
    elif record.get("invoice"):
        invoice = record["invoice"]
        shown.update(number=invoice["invoice_number"], supplier=invoice["supplier"],
                     gross=invoice["gross_total"], currency=invoice["currency"])
    return shown
