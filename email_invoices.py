"""Watches an email inbox for PDF invoices, checks them, and posts the ones you approve.

Run with:  python practice_sap.py --sap        in another terminal, and leave it running
           python email_invoices.py            checks every minute (Ctrl+C stops)
           python email_invoices.py --once     checks once and stops

For each unread email with a PDF it does the same as process_invoices.py --sap --post:
read the invoice, check it against SAP's sandbox, ask you, and post to the practice SAP.

Anyone can send an email, so emails are treated as untrusted:
  - Only senders in EMAIL_ALLOWED_SENDERS are read, and only if Gmail confirms that
    the sender is genuine, because a From address is easy to fake.
  - Only the PDFs are used. The text of the email is never read or sent to Claude.
  - An email can't approve anything. Only a yes typed here can.

Emails without a PDF aren't touched, so that other programs can use the same inbox.
An email is marked as read once every invoice in it has a result. If something went
wrong on the way, it stays unread and is tried again.
"""

import email
import email.policy
import imaplib
import os
import re
import sys
import time
from datetime import datetime
from email.utils import getaddresses
from pathlib import Path

import anthropic
from dotenv import load_dotenv

from posting import Poster, Unknown, approve_and_post, printable
from process_invoices import check_files, start_data
from sap_client import SapClient
from storage import LocalFolder

HERE = Path(__file__).parent
FOLDER = LocalFolder(HERE / "results")
IMAP_SERVER = "imap.gmail.com"
CHECK_EVERY_SECONDS = 60
MAX_EMAILS_PER_CHECK = 5
MAX_PDFS = 5                 # in one email
MAX_EMAIL_SIZE = 15_000_000  # bytes
MAX_ATTEMPTS = 3             # then leave an email alone until the next start


class SettingsError(Exception):
    """Something in .env is missing or wrong, so trying again won't help."""


def log(text):
    print(printable(f"{datetime.now():%H:%M:%S}  {text}"), flush=True)


def settings():
    address = os.environ.get("EMAIL_ADDRESS", "").strip()
    # Google shows the app password in groups of four; the spaces aren't part of it
    password = "".join(os.environ.get("EMAIL_APP_PASSWORD", "").split())
    senders = {s.strip().lower() for s in os.environ.get("EMAIL_ALLOWED_SENDERS", "").split(",") if s.strip()}
    if not address or not password or not senders:
        raise SettingsError("Set EMAIL_ADDRESS, EMAIL_APP_PASSWORD and EMAIL_ALLOWED_SENDERS in .env first.")
    if not all(re.fullmatch(r"[^\s\"\\(){}@]+@[a-z0-9.-]+", sender) for sender in senders):
        raise SettingsError("EMAIL_ALLOWED_SENDERS must be email addresses with commas between them.")
    return address, password, senders


# --- Who sent it? -----------------------------------------------------------------------

def sender_of(message):
    """The sender's address in lower case, or None if it isn't exactly one."""
    headers = [str(h) for h in message.get_all("From", [])]
    addresses = getaddresses(headers)
    if len(headers) != 1 or len(addresses) != 1 or addresses[0][1].count("@") != 1:
        return None
    return addresses[0][1].lower()


def sender_is_genuine(message, sender):
    """Did Gmail confirm that the email really comes from the sender's domain?

    Gmail puts its verdict at the top of each email it receives. Only the first
    Authentication-Results header counts: a faker can put their own further down.
    """
    results = message.get_all("Authentication-Results", [])
    if not results:
        return False
    text = re.sub(r'"[^"]*"', "", str(results[0]))  # quoted text and (comments) can be faked
    while (shorter := re.sub(r"\([^()]*\)", "", text)) != text:
        text = shorter
    server, *checks = [part.strip().lower() for part in text.split(";")]
    dmarc = [check.split() for check in checks if check.startswith("dmarc=")]
    return (server == "mx.google.com" and len(dmarc) == 1 and dmarc[0][0] == "dmarc=pass"
            and f"header.from={sender.split('@')[1]}" in dmarc[0])


# --- The inbox ----------------------------------------------------------------------------

def open_inbox(address, password):
    inbox = imaplib.IMAP4_SSL(IMAP_SERVER, timeout=30)
    try:
        inbox.login(address, password)
    except imaplib.IMAP4.abort:
        raise  # the connection dropped, so it's worth trying again
    except imaplib.IMAP4.error:
        raise SettingsError("Gmail refused the sign-in. Check EMAIL_ADDRESS and EMAIL_APP_PASSWORD "
                            "in .env.") from None
    inbox.select("INBOX")
    return inbox


def close(inbox):
    try:
        inbox.logout()
    except (OSError, imaplib.IMAP4.error):
        pass


def fetch(inbox, uid, what):
    """Part of an email. PEEK means that it stays unread."""
    _, data = inbox.uid("fetch", uid, f"(BODY.PEEK[{what}])")
    for item in data:
        if isinstance(item, tuple):
            return email.message_from_bytes(item[1], policy=email.policy.default)
    return None


def pdfs_in(message):
    """The PDFs attached to an email, as (name, content)."""
    found = []
    for part in message.walk():
        name = part.get_filename() or "invoice.pdf"
        if part.is_multipart() or not (part.get_content_type() == "application/pdf"
                                       or name.lower().endswith(".pdf")):
            continue
        content = part.get_payload(decode=True) or b""
        if b"%PDF-" in content[:1024]:
            found.append((name, content))
    return found


class Watcher:
    def __init__(self, sap, client, poster, ask=input, folder=FOLDER, connect=open_inbox, log=log):
        self.sap, self.client, self.poster, self.ask = sap, client, poster, ask
        self.folder, self.connect, self.log = folder, connect, log
        self.skip = set()   # emails to leave alone, so that each is reported once
        self.attempts = {}

    def download(self):
        """Unread emails with a PDF, from approved and genuine senders, oldest first.

        Everything is downloaded before anyone is asked anything, because Gmail
        hangs up if a question stays open for long.
        """
        address, password, senders = settings()
        inbox = self.connect(address, password)
        emails = []
        try:
            uids = set()
            for sender in senders:  # Gmail finds the ones with a PDF
                status, data = inbox.uid("search", None, "UNSEEN", "X-GM-RAW", f'"filename:pdf from:{sender}"')
                if status != "OK":
                    raise OSError("Gmail couldn't search the inbox")
                uids.update((data[0] or b"").decode().split())
            for uid in sorted(uids - self.skip, key=int):
                headers = fetch(inbox, uid, "HEADER")
                if headers is None:
                    continue
                sender = sender_of(headers)
                _, size = inbox.uid("fetch", uid, "(RFC822.SIZE)")
                size = re.search(rb"RFC822\.SIZE (\d+)", size[0] if size and size[0] else b"")
                reason = None
                if sender not in senders:
                    reason = "the sender isn't on the allowed list"
                elif not sender_is_genuine(headers, sender):
                    reason = "Gmail couldn't confirm that the sender is genuine"
                elif not size or int(size[1]) > MAX_EMAIL_SIZE:
                    reason = "it's too big"
                else:
                    message = fetch(inbox, uid, "")
                    pdfs = pdfs_in(message) if message else []
                    if not pdfs:
                        reason = "it has no readable PDF"
                    elif len(pdfs) > MAX_PDFS:
                        reason = f"it has more than {MAX_PDFS} PDFs"
                if reason:
                    self.skip.add(uid)
                    self.log(f"Left an email unread: {reason}")
                    continue
                emails.append((uid, sender, str(headers.get("Subject", ""))[:100], pdfs))
                if len(emails) == MAX_EMAILS_PER_CHECK:
                    break
        finally:
            close(inbox)
        return emails

    def mark_read(self, uid):
        address, password, _ = settings()
        inbox = self.connect(address, password)
        try:
            inbox.uid("store", uid, "+FLAGS", r"(\Seen)")
        finally:
            close(inbox)

    def save_pdfs(self, uid, pdfs):
        files = []
        for position, (name, content) in enumerate(pdfs, 1):
            # Our own file name: one from an email could point to another folder
            file = self.folder.file(f"email_invoices/email{uid}_{position}.pdf")
            file.write_bytes(content)
            self.log(f"  {name} saved as email{uid}_{position}.pdf")
            files.append(file)
        return files

    def handle(self, uid, sender, subject, pdfs):
        """One email, from PDFs to postings. Returns True if every invoice has a result."""
        self.log(f'Email from {sender}: "{subject}", {len(pdfs)} PDF(s)')
        practice = self.poster.posted()  # fresh, so that it includes the last email's postings
        files = self.save_pdfs(uid, pdfs)
        proposals, failed, cost = check_files(files, self.client, self.sap, start_data(self.sap, practice), practice)
        results = approve_and_post(proposals, self.poster, self.ask)
        review = len(files) - len(proposals) - failed
        print()
        self.log(f"Email finished: {results.count('posted')} posted, {len(results) - results.count('posted')} not posted, "
            f"{review} need review, {failed} couldn't be checked. Cost ${cost:.4f}")
        return not failed and "not sent" not in results

    def check(self):
        """Look at the inbox once. Returns how many emails were handled."""
        done = 0
        for uid, sender, subject, pdfs in self.download():
            try:
                finished = self.handle(uid, sender, subject, pdfs)
            except Unknown:
                self.log("The practice SAP isn't answering, so this email stays unread. "
                    "Start it again: python practice_sap.py --sap")
                return done
            if finished:
                self.mark_read(uid)
                done += 1
                continue
            self.attempts[uid] = self.attempts.get(uid, 0) + 1
            if self.attempts[uid] >= MAX_ATTEMPTS:
                self.skip.add(uid)
                self.log(f"Gave up on this email after {MAX_ATTEMPTS} tries. It's still unread")
            else:
                self.log("This email stays unread and will be tried again")
        return done


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if set(sys.argv[1:]) - {"--once"}:
        sys.exit("The only option is --once.")
    load_dotenv(HERE / ".env")
    once = "--once" in sys.argv[1:]
    try:
        address, _, senders = settings()
        key = os.environ.get("SAP_API_KEY", "").strip()
        if not key:
            raise SettingsError("Set SAP_API_KEY in .env first.")
        poster = Poster()
        try:
            orders = poster.orders_from()
        except Unknown:
            raise SettingsError("The practice SAP isn't running. Start it in another terminal: "
                                "python practice_sap.py --sap") from None
        if orders != "sandbox":
            raise SettingsError("The practice SAP is using other orders. Stop it, and start it with: "
                                "python practice_sap.py --sap")
        watcher = Watcher(SapClient(key), anthropic.Anthropic(), poster)
        log(f"Watching {address} for PDF invoices from {len(senders)} approved sender(s). Ctrl+C stops.")
        while True:
            try:
                done = watcher.check()
                if once:
                    log(f"Finished: {done} email(s) handled.")
            except (OSError, imaplib.IMAP4.error) as error:  # Gmail or the connection; try again later
                log(f"Couldn't check the inbox: {type(error).__name__}: {error}")
                if once:
                    sys.exit(1)
            if once:
                return
            time.sleep(CHECK_EVERY_SECONDS)
    except SettingsError as error:
        sys.exit(str(error))
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
