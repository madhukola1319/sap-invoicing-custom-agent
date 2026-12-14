"""Checks the approval desk and its web page without Gmail, Claude or SAP's sandbox.

Run with:  python test_web.py
           python test_web.py postgresql://...@127.0.0.1:...    also with a throwaway database
"""

import copy
import json
import os
import re
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

from werkzeug.datastructures import Headers

import desk as desk_module
import process_invoices
from desk import Desk, DeskWatcher
from posting import Poster
from practice_sap import SERVICE, DemoOrders, PracticeSap, make_server
from test_email_invoices import ME, FakeInbox, mail
from test_invoices import DATA, invoice
from storage import DatabaseFolder, InUse, LocalFolder, StorageError
from web import Service, create_app


class Setup:
    """A desk with demo orders, a fake reader and a practice SAP of its own."""

    def __init__(self, folder, fail=None):
        self.folder = folder
        self.sap = PracticeSap(DemoOrders(copy.deepcopy(DATA)), folder.file("sap.json"))
        self.server = make_server(self.sap, port=0, fail=fail)
        self.server.RequestHandlerClass.log_message = lambda *args: None
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.answers = {}  # file name -> what "Claude" reads, or an error
        process_invoices.read_invoice = self.read
        self.open()

    def read(self, file, client):
        assert file.read_bytes().startswith(b"%PDF")
        answer = self.answers[Path(file.name).name]
        if isinstance(answer, Exception):
            raise answer
        return answer, 0.001

    def open(self):
        """Start the program, or start it again."""
        poster = Poster(f"http://127.0.0.1:{self.server.server_port}{SERVICE}", self.folder.file("log.jsonl"), timeout=10)
        self.desk = Desk(None, None, poster, self.folder)
        self.desk.log = lambda text, public=None: self.desk.messages.appendleft(text)
        self.inbox = SimpleNamespace(busy=False, status="Checked", problem="", wake=threading.Event())
        running = SimpleNamespace(desk=self.desk, inbox=self.inbox, address="agent@example.com", broken=False)
        self.service = Service(lambda: running)
        self.web = create_app(self.service, {}).test_client()
        self.base = "http://127.0.0.1:5001"

    def add(self, key, answer, name="invoice.pdf"):
        file = self.desk.pdf(f"{key}.pdf")
        file.write_bytes(b"%PDF-1.4")
        self.answers[f"{key}.pdf"] = answer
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
    records = json.loads(t.desk.file.read_text())
    records["y"]["status"] = "posting"
    t.desk.file.write_text(json.dumps(records))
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


def check_login(t):
    """On the internet: nothing without the password."""
    env = {"RENDER": "true", "RENDER_EXTERNAL_HOSTNAME": "demo.onrender.com", "APP_PASSWORD": "four random words here",
           "SECRET_KEY": "x" * 32, "DATABASE_URL": "x", "ANTHROPIC_API_KEY": "x", "SAP_API_KEY": "x",
           "EMAIL_ADDRESS": "x", "EMAIL_APP_PASSWORD": "x", "EMAIL_ALLOWED_SENDERS": "x"}
    for change in [{name: ""} for name in env if name not in ("RENDER", "RENDER_EXTERNAL_HOSTNAME")] + [
            {"APP_PASSWORD": "short"}, {"SECRET_KEY": "short"}]:
        try:
            create_app(t.service, {**env, **change})
            raise AssertionError(f"started with {change}")
        except RuntimeError as error:
            assert "four random" not in str(error)

    t.add("a", invoice())
    started = []
    service = Service(lambda: started.append(1) or t.service.get())
    at = {"base_url": "https://demo.onrender.com"}
    web = create_app(service, env).test_client()
    token = lambda page: re.search(r'name="token" value="([^"]+)"', page.get_data(as_text=True))[1]
    version = t.desk.records["a"]["version"]

    # Logged out: no invoices, no PDFs, no actions, and nothing even starts
    assert web.get("/", **at).location == "/login"
    form = {"token": token(web.get("/login", **at)), "version": version}
    assert web.get("/list", **at).status_code == web.get("/pdf/a", **at).status_code == 401
    for path in ("/invoice/a/approve", "/invoice/a/reject", "/check-inbox"):
        assert web.post(path, data=form, **at).status_code == 401
    wrong = web.post("/login", data={**form, "password": "four random words"}, **at)
    assert "right" in wrong.get_data(as_text=True) and web.get("/list", **at).status_code == 401
    assert web.post("/login", data={"password": env["APP_PASSWORD"]}, **at).status_code == 403  # no token
    assert started == [] and t.sap.invoices == []

    # Logged in
    answer = web.post("/login", data={**form, "password": env["APP_PASSWORD"]}, **at)
    cookie = answer.headers["Set-Cookie"]
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie
    page = web.get("/", **at)
    assert "Approve and post" in page.get_data(as_text=True) and "Log out" in page.get_data(as_text=True)
    assert web.get("/", base_url="https://evil.example").status_code == 403
    assert started == [1]

    # The login survives a restart, but not a new password
    cookie = cookie.split(";")[0]
    visit = lambda changes: create_app(service, {**env, **changes}).test_client(use_cookies=False).get(
        "/list", headers=Headers({"Cookie": cookie}), **at).status_code
    assert visit({}) == 200
    assert visit({"APP_PASSWORD": "another long password"}) == 401
    assert visit({"SECRET_KEY": "y" * 32}) == 401

    web.post("/invoice/a/approve", data={"token": token(page), "version": version}, **at)
    assert t.status("a") == "posted" and len(t.sap.invoices) == 1
    web.post("/logout", data={"token": token(page)}, **at)
    assert web.get("/list", **at).status_code == 401


def check_database(url):
    """Only for a throwaway database: it deletes the invoice agent's data in it."""
    first = DatabaseFolder(url)
    try:
        DatabaseFolder(url)
        raise AssertionError("two copies could use the data")
    except InUse:
        pass
    file = first.file("log.jsonl")
    file.append_text("one\n")
    file.append_text("twö\n")
    assert file.read_text() == "one\ntwö\n"
    first.close()
    second = DatabaseFolder(url)  # closing gives the lock back
    assert second.file("log.jsonl").read_text() == "one\ntwö\n" and second.file("nope").read_bytes() is None
    second.file("log.jsonl").delete()
    assert second.file("log.jsonl").read_text() is None

    # The connection is lost while an invoice is being posted
    t = Setup(second)
    assert t.add("a", invoice()) == "waiting"
    post = t.desk.poster.post

    def post_then_lose(posting):
        document = post(posting)
        second.connection.close()
        return document
    t.desk.poster.post = post_then_lose
    answer = t.click("a", "approve")
    assert answer.status_code == 503 and second.broken
    assert url not in answer.get_data(as_text=True)
    try:
        second.file("x").write_text("x")
        raise AssertionError("it was used without the lock")
    except StorageError:
        pass
    t.close()

    # Starting again: it's unclear, and looking finds the one document
    t = Setup(DatabaseFolder(url))
    assert t.status("a") == "unclear" and len(t.sap.invoices) == 1
    t.click("a", "look")
    assert t.status("a") == "posted" and len(t.sap.invoices) == 1
    t.close()
    t.folder.run("DELETE FROM sap_invoices.files")
    t.folder.close()


def check_restart():
    """After losing the database, the next visit starts everything again."""
    stopped = []
    make = lambda: SimpleNamespace(broken=False, stop=lambda: stopped.append(1))
    service = Service(make)
    one = service.get()
    assert service.get() is one
    one.broken = True
    assert service.get() is not one and stopped == [1]


def main():
    database = sys.argv[1] if len(sys.argv) > 1 else None  # the address of a throwaway Postgres
    if database:
        if "@127.0.0.1:" not in database:
            sys.exit("Only for a throwaway database on this PC: the test deletes data.")
        check_database(database)
    for check, fail in [(check_approval, None), (check_trouble, "lost-request"), (check_email, None),
                        (check_login, None)]:
        for use_database in ([False, True] if database else [False]):
            with tempfile.TemporaryDirectory() as path:
                folder = DatabaseFolder(database) if use_database else LocalFolder(path)
                t = Setup(folder, fail)
                check(t)
                if check is not check_trouble:
                    t.close()
                if use_database:
                    folder.run("DELETE FROM sap_invoices.files")
                folder.close()
    check_restart()
    print(f"All web checks passed{', also with a database' if database else ''}.")


if __name__ == "__main__":
    main()
