"""Checks the approval desk and its web page without Gmail, Claude or SAP's sandbox.

Run with:  python test_web.py
"""

import copy
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import desk as desk_module
import process_invoices
from desk import Desk, DeskWatcher
from posting import Poster, Unknown
from practice_sap import SERVICE, DemoOrders, PracticeSap, make_server
from test_email_invoices import ME, FakeInbox, mail
from test_invoices import DATA, invoice
from web import create_app


class Setup:
    """A desk with demo orders, a fake reader and a practice SAP of its own."""

    def __init__(self, folder, fail=None):
        self.folder = Path(folder)
        self.sap = PracticeSap(DemoOrders(copy.deepcopy(DATA)), self.folder / "sap.json")
        self.server = make_server(self.sap, port=0, fail=fail)
        self.server.RequestHandlerClass.log_message = lambda *args: None
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.answers = {}  # file name -> what "Claude" reads, or an error
        process_invoices.read_invoice = self.read
        self.open()

    def read(self, file, client):
        answer = self.answers[Path(file).name]
        if isinstance(answer, Exception):
            raise answer
        return answer, 0.001

    def open(self):
        """Start the program, or start it again."""
        poster = Poster(f"http://127.0.0.1:{self.server.server_port}{SERVICE}", self.folder / "log.jsonl", timeout=10)
        self.desk = Desk(None, None, poster, self.folder / "invoices.json", self.folder / "saved")
        self.desk.log = self.desk.messages.appendleft
        self.inbox = SimpleNamespace(busy=False, status="Checked", problem="", wake=threading.Event())
        self.web = create_app(self.desk, self.inbox, "agent@example.com").test_client()
        self.base = "http://127.0.0.1:5001"

    def add(self, key, answer, name="invoice.pdf"):
        file = self.desk.saved / f"{key}.pdf"
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(b"%PDF-1.4")
        self.answers[file.name] = answer
        self.desk.add(key, file, name, ME, "Invoice")
        return self.status(key)

    def status(self, key):
        return self.desk.records[key]["status"]

    def page(self):
        return self.web.get("/", base_url=self.base).get_data(as_text=True)

    def click(self, key, action, **form):
        token = re.search(r'name="token" value="([^"]+)"', self.page())[1]
        form = {"token": token, "version": self.desk.records[key]["version"], **form}
        return self.web.post(f"/invoice/{key}/{action}", data=form, base_url=self.base)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def check_approval(t):
    assert "No invoices yet" in t.page()
    assert t.add("a", invoice()) == "waiting"
    page = t.page()
    assert "Approve and post" in page and "5000000001 / 1" in page and "1260.00 GBP" in page
    assert t.sap.invoices == []  # nothing is posted before someone approves

    # These must not post anything
    version = t.desk.records["a"]["version"]
    assert t.click("a", "approve", token="wrong").status_code == 403
    assert t.click("a", "approve", token="").status_code == 403
    assert "changed=1" in t.click("a", "approve", version="old").location
    assert t.web.get("/invoice/a/approve", base_url=t.base).status_code == 405
    assert t.web.get("/", base_url="http://evil.example:5001").status_code == 403
    assert t.sap.invoices == [] and t.status("a") == "waiting"

    # While it waits, its goods are taken
    assert t.add("b", invoice(invoice_number="NW-2")) == "review"
    assert "only 20 received" in t.page()
    assert t.add("c", invoice()) == "review" and "waiting on this page" in " ".join(t.desk.records["c"]["problems"])

    t.click("a", "approve")
    assert t.status("a") == "posted" and "Posted as document 5199000001/2026" in t.page()
    assert "changed=1" in t.click("a", "approve", version=version).location  # a second click
    assert "changed=1" in t.click("a", "approve").location
    assert len(t.sap.invoices) == 1

    # Still blocked after a new check, because now it's in SAP
    t.click("b", "check-again")
    assert t.status("b") == "review" and "only 20 received" in t.desk.records["b"]["problems"][0]

    # Reject, and a restart keeps everything
    assert t.add("d", invoice({"quantity": "10", "amount": "185.00"}, invoice_number="NW-4", net_total="495.00",
                              tax_total="99.00", gross_total="594.00")) == "waiting"
    t.click("d", "reject")
    assert t.status("d") == "rejected" and len(t.sap.invoices) == 1
    t.open()
    assert [t.status(k) for k in "abcd"] == ["posted", "review", "review", "rejected"]
    t.click("d", "check-again")
    assert t.status("d") == "waiting"

    # Two clicks at the same moment post once
    version = t.desk.records["d"]["version"]
    results = []

    def approve():
        try:
            t.desk.approve("d", version)
            results.append("done")
        except desk_module.Changed:
            results.append("changed")
    threads = [threading.Thread(target=approve) for _ in range(5)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert sorted(results) == ["changed"] * 4 + ["done"] and len(t.sap.invoices) == 2


def check_trouble(t):
    # Text from an invoice can't become part of the page
    assert t.add("x", invoice(supplier="<script>alert(1)</script>", po_number="<b>1</b>")) == "review"
    t.desk.records["x"]["name"] = '"><img src=x>'
    page = t.page()
    assert "<script>alert" not in page and "<b>1" not in page and "<img" not in page
    headers = t.web.get("/", base_url=t.base).headers
    assert "script-src 'self'" in headers["Content-Security-Policy"]

    # Reading fails: it can be tried again
    assert t.add("y", process_invoices.ReadError("cut off")) == "failed" and "cut off" in t.page()
    t.answers["y.pdf"] = RuntimeError("surprise")
    t.click("y", "check-again")
    assert t.status("y") == "failed"
    t.answers["y.pdf"] = invoice()
    t.click("y", "check-again")
    assert t.status("y") == "waiting"

    # The answer was lost and it wasn't posted: unclear, then look, then a new approval
    t.click("y", "approve")
    assert t.status("y") == "unclear" and t.sap.invoices == []
    assert "changed=1" in t.click("y", "approve").location  # can't just be sent again
    t.click("y", "look")
    assert t.status("y") == "waiting" and "sent before without a clear answer" in t.page()
    t.click("y", "approve")
    assert t.status("y") == "posted" and len(t.sap.invoices) == 1

    # Stopped in the middle of posting: unclear, and looking finds it
    records = json.loads(t.desk.file.read_text(encoding="utf-8"))
    records["y"]["status"] = "posting"
    t.desk.file.write_text(json.dumps(records), encoding="utf-8")
    t.open()
    assert t.status("y") == "unclear"
    t.click("y", "look")
    assert t.status("y") == "posted" and t.desk.records["y"]["document"] == "5199000001/2026"

    # PDFs: only the ones on the page
    assert t.web.get("/pdf/y", base_url=t.base).data == b"%PDF-1.4"
    for bad in ("nope", "..%2F..%2F.env", "invoices.json"):
        assert t.web.get(f"/pdf/{bad}", base_url=t.base).status_code == 404

    # SAP isn't running: nothing is sent, and it still waits
    assert t.add("z", invoice({"quantity": "10", "amount": "185.00"}, invoice_number="NW-9", net_total="495.00",
                              tax_total="99.00", gross_total="594.00")) == "waiting"
    t.close()
    t.click("z", "approve")
    assert t.status("z") == "waiting" and "practice SAP isn" in t.page()


def check_email(t):
    os.environ.update(EMAIL_ADDRESS="agent@example.com", EMAIL_APP_PASSWORD="x", EMAIL_ALLOWED_SENDERS=ME)
    gmail = FakeInbox({"7": mail(), "8": mail(pdfs=[]), "9": mail()})
    t.answers = {"email7_1.pdf": invoice(), "email9_1.pdf": process_invoices.ReadError("cut off")}
    watcher = DeskWatcher(t.desk, connect=lambda *args: gmail)
    watcher.check()
    assert gmail.read == {"7", "9"}  # on the page, so done. The one without a PDF isn't ours
    assert t.status("email7_1") == "waiting" and t.status("email9_1") == "failed"
    assert t.sap.invoices == []

    # Couldn't be marked as read: the next check doesn't add it twice
    gmail.read.clear()
    gmail.mails = {"10": mail()}
    t.answers["email10_1.pdf"] = invoice(po_number=None)
    mark, DeskWatcher.mark_read = DeskWatcher.mark_read, lambda *args: (_ for _ in ()).throw(OSError())
    for _ in range(2):
        try:
            watcher.check()
        except OSError:
            pass
    DeskWatcher.mark_read = mark
    watcher.check()
    assert gmail.read == {"10"} and len(t.desk.records) == 3

    # Marked as unread by the person: checked again as a new one
    gmail.read.clear()
    watcher.check()
    assert len(t.desk.records) == 4


def main():
    for check, fail in [(check_approval, None), (check_trouble, "lost-request"), (check_email, None)]:
        with tempfile.TemporaryDirectory() as folder:
            t = Setup(folder, fail)
            check(t)
            if check is not check_trouble:
                t.close()
    print("All web checks passed.")


if __name__ == "__main__":
    main()
