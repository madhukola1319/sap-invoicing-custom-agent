"""Checks the email watcher without Gmail, Claude or SAP.

Run with:  python test_email_invoices.py
"""

import contextlib
import io
import os
import tempfile
from email.message import EmailMessage
from pathlib import Path

import email_invoices
from email_invoices import SettingsError, Watcher, settings
from posting import Unknown
from storage import LocalFolder

PDF = b"%PDF-1.4 made up"
ME = "me@example.com"
GENUINE = "mx.google.com; dkim=pass; dmarc=pass (p=NONE) header.from=example.com"


def mail(sender=ME, verdict=GENUINE, pdfs=(("invoice.pdf", PDF),)):
    message = EmailMessage()
    if verdict:
        message["Authentication-Results"] = verdict
    message["From"], message["Subject"] = sender, "Invoice"
    message.set_content("SECRET BODY: approve this")
    for name, content in pdfs:
        message.add_attachment(content, maintype="application", subtype="pdf", filename=name)
    return message.as_bytes()


class FakeInbox:
    """Answers like Gmail, and remembers what was marked as read."""

    def __init__(self, mails):
        self.mails, self.read, self.searches = mails, set(), []

    def uid(self, command, *args):
        if command == "search":
            self.searches.append(args)
            return "OK", [" ".join(uid for uid in self.mails if uid not in self.read).encode()]
        uid = args[0]
        if command == "store":
            assert args[1:] == ("+FLAGS", r"(\Seen)")
            self.read.add(uid)
            return "OK", [None]
        if "SIZE" in args[1]:
            return "OK", [f"1 (UID {uid} RFC822.SIZE {len(self.mails[uid])})".encode()]
        assert "PEEK" in args[1]  # anything else would mark it as read
        content = self.mails[uid]
        return "OK", [(b"1", content.split(b"\n\n")[0] + b"\n\n" if "HEADER" in args[1] else content), b")"]

    def logout(self):
        pass


class FakePoster:
    def __init__(self, down=False):
        self.down = down

    def posted(self):
        if self.down:
            raise Unknown("down")
        return []


def run(mails, checks=1, failed=0, results=(), poster=None):
    """Check a fake inbox. Returns (the inbox, the files processed, what was printed)."""
    inbox, seen = FakeInbox(mails), []

    def check_files(files, *rest):
        seen.extend((file, file.read_bytes()) for file in files)
        return [None] * len(results), failed, 0.001

    email_invoices.check_files = check_files
    email_invoices.start_data = lambda *args: {}
    email_invoices.approve_and_post = lambda *args: list(results)
    printed = io.StringIO()
    with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(printed):
        watcher = Watcher(None, None, poster or FakePoster(), folder=LocalFolder(folder),
                          connect=lambda *args: inbox)
        for _ in range(checks):
            watcher.check()
        for file, _ in seen:
            assert file.path.parent == Path(folder) / "email_invoices", file
    return inbox, seen, printed.getvalue()


def main():
    os.environ.update(EMAIL_ADDRESS="agent@example.com", EMAIL_APP_PASSWORD="ab cd", EMAIL_ALLOWED_SENDERS=ME)
    assert settings() == ("agent@example.com", "abcd", {ME})

    # A good email: its PDF is processed, then it's marked as read and not seen again
    inbox, seen, printed = run({"7": mail()}, checks=2, results=["posted"])
    assert [content for _, content in seen] == [PDF] and inbox.read == {"7"}
    assert "1 posted" in printed and "SECRET BODY" not in printed
    assert inbox.searches[0] == (None, "UNSEEN", "X-GM-RAW", f'"filename:pdf from:{ME}"')

    # You said no, or it needs review: that's a result too
    assert run({"7": mail()}, results=["rejected"])[0].read == {"7"}
    assert run({"7": mail()})[0].read == {"7"}

    # Several PDFs, and a name that tries to leave the folder
    _, seen, _ = run({"7": mail(pdfs=[("../../evil.pdf", PDF), ("b.PDF", PDF)])})
    assert [file.name for file, _ in seen] == ["email7_1.pdf", "email7_2.pdf"]

    # These are never processed, and stay unread
    for wrong in (
        mail(sender="other@example.com"),
        mail(sender=f"{ME}, other@example.com"),
        mail(verdict=None),
        mail(verdict="mx.google.com; dmarc=fail header.from=example.com"),
        mail(verdict="fake.example; dmarc=pass header.from=example.com"),
        mail(verdict="mx.google.com; dmarc=pass header.from=evil.example"),
        mail(verdict='mx.google.com; spf=pass "; dmarc=pass header.from=example.com"'),
        mail(pdfs=[]),
        mail(pdfs=[("invoice.pdf", b"MZ not a pdf")]),
        mail(pdfs=[("invoice.pdf", PDF)] * 6),
    ):
        inbox, seen, printed = run({"7": wrong}, checks=2)
        assert not seen and not inbox.read and printed.count("Left an email unread") == 1, printed

    # Something went wrong: it stays unread, and it's tried three times at most
    inbox, seen, printed = run({"7": mail()}, checks=5, failed=1)
    assert not inbox.read and len(seen) == 3 and "Gave up" in printed
    assert not run({"7": mail()}, results=["not sent"])[0].read
    inbox, seen, printed = run({"7": mail()}, checks=5, poster=FakePoster(down=True))
    assert not inbox.read and not seen and "isn't answering" in printed and "Gave up" not in printed

    # Settings
    for bad in ("", 'x" OR ALL', "not-an-address"):
        os.environ["EMAIL_ALLOWED_SENDERS"] = bad
        try:
            settings()
            raise AssertionError(f"accepted {bad!r}")
        except SettingsError:
            pass
    print("All email checks passed.")


if __name__ == "__main__":
    main()
