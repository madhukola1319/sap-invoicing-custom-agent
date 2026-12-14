"""The web page: emailed invoices come in, and you approve or reject them.

Run with:  python web.py            then open http://127.0.0.1:5001
           python web.py --reset    also forget all practice postings and the page's history

It starts the practice SAP by itself, with orders from SAP's sandbox, and checks the
inbox every minute. Press Ctrl+C to stop.

The page has no login, so only this PC can open it. Requests that another website
tries to send to it are refused: they don't have the page's secret token.
"""

import argparse
import logging
import os
import secrets
import socket
import threading
from datetime import datetime

import anthropic
from dotenv import load_dotenv
from flask import Flask, abort, redirect, render_template, request, send_from_directory, url_for

import practice_sap
from desk import FILE, Changed, Desk, DeskWatcher, view
from email_invoices import CHECK_EVERY_SECONDS, HERE, SettingsError, settings
from posting import PRACTICE_SAP, Poster, Unknown
from sap_client import SapClient

PORT = 5001
GROUPS = [("Waiting for your approval", ["waiting", "posting"]), ("Being checked", ["checking"]),
          ("Unclear: look in SAP", ["unclear"]), ("Couldn't be checked", ["failed"]),
          ("Needs review", ["review"]), ("Posted", ["posted"]), ("Rejected", ["rejected"])]


class InboxLoop:
    """Checks the inbox every minute, or sooner if someone presses the button."""

    def __init__(self, watcher):
        self.watcher, self.wake = watcher, threading.Event()
        self.busy, self.status, self.problem = False, "Not checked yet", ""

    def run_once(self):
        self.busy = True
        try:
            self.watcher.check()
            self.status, self.problem = f"Inbox checked at {datetime.now():%H:%M:%S}", ""
        except SettingsError as error:
            self.problem = str(error)
        except Exception as error:  # Gmail or the connection: the next check tries again
            self.problem = f"The inbox couldn't be checked ({type(error).__name__})"
            self.watcher.log(f"Couldn't check the inbox: {type(error).__name__}: {error}")
        finally:
            self.busy = False

    def run(self):
        while True:
            self.wake.clear()
            self.run_once()
            self.wake.wait(CHECK_EVERY_SECONDS)


def create_app(desk, inbox, address="", port=PORT):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 10_000
    token = secrets.token_urlsafe(32)
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    @app.before_request
    def only_this_page():
        if request.host not in hosts:
            abort(403)  # another website's name that points to this PC
        if request.method == "POST" and not secrets.compare_digest(
                request.form.get("token", "").encode(), token.encode()):
            abort(403)

    @app.after_request
    def protect(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(403)
    def refused(error):
        return "Not allowed. If you restarted the program, go back and reload the page.", 403

    def context():
        records = [view(record) for record in desk.listing()]
        groups = [(title, [r for r in records if r["status"] in statuses]) for title, statuses in GROUPS]
        groups[0][1].reverse()  # oldest first, so that a new one never moves an Approve button
        return {"groups": [group for group in groups if group[1]], "inbox": inbox, "token": token,
                "messages": list(desk.messages)}

    @app.get("/")
    def home():
        return render_template("desk.html", address=address, notice=request.args.get("changed"), **context())

    @app.get("/list")
    def listing():
        """Only the changing part. The page asks for it every few seconds."""
        return render_template("list.html", **context())

    @app.post("/check-inbox")
    def check_inbox():
        inbox.busy = True
        inbox.wake.set()
        return redirect(url_for("home"))

    @app.post("/invoice/<key>/<action>")
    def act(key, action):
        actions = {"approve": desk.approve, "reject": desk.reject, "check-again": desk.check_again,
                   "look": desk.look_in_sap}
        if action not in actions:
            abort(404)
        try:
            actions[action](key, request.form.get("version", ""))
        except Changed:
            return redirect(url_for("home", changed=1))
        return redirect(url_for("home"))

    @app.get("/pdf/<key>")
    def pdf(key):
        record = desk.records.get(key)
        if record is None:
            abort(404)
        return send_from_directory(desk.saved, record["file"], mimetype="application/pdf")

    return app


def port_in_use(port):
    with socket.socket() as test:
        test.settimeout(1)
        return test.connect_ex(("127.0.0.1", port)) == 0


def start_practice_sap(key, reset):
    """Run the practice SAP inside this program, unless one is already running."""
    if port_in_use(practice_sap.PORT):
        try:
            orders = Poster().orders_from()
        except Unknown:
            orders = None
        if orders != "sandbox" or reset:
            raise SystemExit("A practice SAP is already running in another terminal. Stop it there first (Ctrl+C).")
        print("Using the practice SAP that's already running.")
        return
    sap = practice_sap.PracticeSap(SapClient(key), HERE / "results" / "practice_sap_sandbox.json", "sandbox")
    if reset:
        sap.save([])
    server = practice_sap.make_server(sap)
    server.RequestHandlerClass.log_message = lambda *args: None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Practice SAP started, with {len(sap.invoices)} invoices posted so far.")


def main():
    parser = argparse.ArgumentParser(description="The invoice approval page, on this PC")
    parser.add_argument("--reset", action="store_true", help="forget practice postings and the page's history")
    options = parser.parse_args()
    load_dotenv(HERE / ".env")
    key = os.environ.get("SAP_API_KEY", "").strip()
    if not key or not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        raise SystemExit("Set ANTHROPIC_API_KEY and SAP_API_KEY in .env first.")
    if port_in_use(PORT):
        raise SystemExit(f"The page is already running: http://127.0.0.1:{PORT}")
    try:
        address = settings()[0]
    except SettingsError as error:
        raise SystemExit(str(error))
    start_practice_sap(key, options.reset)
    if options.reset:
        FILE.unlink(missing_ok=True)

    desk = Desk(SapClient(key), anthropic.Anthropic(), Poster(PRACTICE_SAP))
    inbox = InboxLoop(DeskWatcher(desk))
    threading.Thread(target=inbox.run, daemon=True).start()
    app = create_app(desk, inbox, address)
    logging.getLogger("werkzeug").setLevel(logging.ERROR)  # the page asks for updates all the time
    print(f"Open http://127.0.0.1:{PORT} in your browser. Press Ctrl+C to stop.", flush=True)
    app.run(host="127.0.0.1", port=PORT, threaded=True)


if __name__ == "__main__":
    main()
