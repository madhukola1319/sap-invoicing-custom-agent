"""The web page: emailed invoices come in, and you approve or reject them.

On your PC:  python web.py            then open http://127.0.0.1:5001
             python web.py --reset    also forget all practice postings and the page's history
On Render:   gunicorn web:app         (settings are in gunicorn.conf.py)

It starts the practice SAP by itself, with orders from SAP's sandbox, and checks the
inbox every minute.

On your PC only this PC can open the page, so it needs no password. On Render it
refuses to start without APP_PASSWORD, SECRET_KEY and DATABASE_URL, and shows nothing
before you log in. Requests that another website tries to send are always refused:
they don't have the page's secret token.
"""

import argparse
import hashlib
import hmac
import logging
import os
import secrets
import socket
import threading
import time
from datetime import datetime

import anthropic
from dotenv import load_dotenv
from flask import Flask, Response, abort, redirect, render_template, request, session, url_for

import practice_sap
from desk import Changed, Desk, DeskWatcher, view
from email_invoices import CHECK_EVERY_SECONDS, HERE, SettingsError, settings
from posting import PRACTICE_SAP, Poster, Unknown
from sap_client import SapClient
from storage import InUse, StorageError, open_folder

PORT = 5001
NEEDED = ["ANTHROPIC_API_KEY", "SAP_API_KEY", "EMAIL_ADDRESS", "EMAIL_APP_PASSWORD", "EMAIL_ALLOWED_SENDERS"]
NEEDED_ON_RENDER = ["DATABASE_URL", "APP_PASSWORD", "SECRET_KEY"]
GROUPS = [("Waiting for your approval", ["waiting", "posting"]), ("Being checked", ["checking"]),
          ("Unclear: look in SAP", ["unclear"]), ("Couldn't be checked", ["failed"]),
          ("Needs review", ["review"]), ("Posted", ["posted"]), ("Rejected", ["rejected"])]


# --- What runs behind the page ------------------------------------------------------------

class InboxLoop:
    """Checks the inbox every minute, or sooner if someone presses the button."""

    def __init__(self, watcher, folder):
        self.watcher, self.folder = watcher, folder
        self.wake, self.stopped = threading.Event(), False
        self.busy, self.status, self.problem = False, "Not checked yet", ""

    def run_once(self):
        self.busy = True
        try:
            self.folder.check()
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
        while not self.stopped and not self.folder.broken:
            self.wake.clear()
            self.run_once()
            self.wake.wait(CHECK_EVERY_SECONDS)

    def stop(self):
        self.stopped = True
        self.wake.set()


class Running:
    """One running copy of everything: storage, practice SAP, desk and inbox."""

    def __init__(self, reset=False):
        key = os.environ["SAP_API_KEY"].strip()
        self.address, self.server = settings()[0], None
        self.folder = open_folder(HERE / "results")
        try:
            self.start_practice_sap(key, reset)
            if reset:
                self.folder.file("invoices.json").delete()
            self.desk = Desk(SapClient(key), anthropic.Anthropic(),
                             Poster(PRACTICE_SAP, self.folder.file("postings.jsonl")), self.folder)
        except BaseException:
            self.stop()
            raise
        self.inbox = InboxLoop(DeskWatcher(self.desk), self.folder)
        threading.Thread(target=self.inbox.run, daemon=True).start()

    def start_practice_sap(self, key, reset):
        """Run the practice SAP inside this program. Only this machine can reach it."""
        if port_in_use(practice_sap.PORT):
            try:
                orders = Poster().orders_from()
            except Unknown:
                orders = None
            if orders != "sandbox" or reset or os.environ.get("DATABASE_URL"):
                raise InUse("A practice SAP is already running. Stop it first (Ctrl+C in its terminal).")
            print("Using the practice SAP that's already running.")
            return
        sap = practice_sap.PracticeSap(SapClient(key), self.folder.file("practice_sap_sandbox.json"), "sandbox")
        if reset:
            sap.save([])
        self.server = practice_sap.make_server(sap)
        self.server.RequestHandlerClass.log_message = lambda *args: None
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        print(f"Practice SAP started, with {len(sap.invoices)} invoices posted so far.", flush=True)

    @property
    def broken(self):
        return self.folder.broken

    def stop(self):
        if hasattr(self, "inbox"):
            self.inbox.stop()
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        self.folder.close()


class Service:
    """Starts everything at the first visit, and again if the database was lost.

    Not when this file is loaded: Render runs gunicorn with --preload, which loads the
    app and then copies the process. Threads and connections don't survive that.
    """

    def __init__(self, start=Running):
        self.start, self.current, self.lock = start, None, threading.Lock()

    def get(self):
        with self.lock:
            if self.current and self.current.broken:
                self.current.stop()
                self.current = None
            if self.current is None:
                self.current = self.start()
            return self.current


def port_in_use(port):
    with socket.socket() as test:
        test.settimeout(1)
        return test.connect_ex(("127.0.0.1", port)) == 0


# --- The page -------------------------------------------------------------------------------

def create_app(service, env=os.environ, port=PORT):
    on_render = bool(env.get("RENDER"))
    password = env.get("APP_PASSWORD", "")
    secret = env.get("SECRET_KEY", "")
    if on_render:
        missing = [name for name in NEEDED + NEEDED_ON_RENDER if not env.get(name, "").strip()]
        if missing:
            raise RuntimeError(f"Set these environment variables first: {', '.join(missing)}")
        if len(password) < 12 or len(secret) < 20:
            raise RuntimeError("APP_PASSWORD needs at least 12 characters, and SECRET_KEY at least 20.")

    app = Flask(__name__)
    # Signs the login cookie. The password is part of it, so a new password logs everyone out
    app.secret_key = hashlib.sha256(f"{secret or secrets.token_hex(32)}|{password}".encode()).digest()
    app.config.update(MAX_CONTENT_LENGTH=10_000, SESSION_COOKIE_NAME="invoice_session",
                      SESSION_COOKIE_SECURE=on_render, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if env.get("RENDER_EXTERNAL_HOSTNAME"):
        hosts.add(env["RENDER_EXTERNAL_HOSTNAME"])

    @app.before_request
    def check_request():
        if request.host not in hosts:
            abort(403)  # another website's name that points here
        if "token" not in session:
            session["token"] = secrets.token_urlsafe(32)
        if request.method == "POST" and not hmac.compare_digest(
                request.form.get("token", "").encode(), session["token"].encode()):
            abort(403)
        if password and not session.get("logged_in") and request.endpoint not in ("login", "static"):
            if request.endpoint == "home":
                return redirect(url_for("login"))
            abort(401)

    @app.after_request
    def protect(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(401)
    def log_in_first(error):
        return "Please log in again.", 401

    @app.errorhandler(403)
    def refused(error):
        return "Not allowed. Go back, reload the page and try again.", 403

    @app.errorhandler(StorageError)
    def no_storage(error):
        print(f"Storage: {error}", flush=True)
        return (f"{error}. Nothing was lost. Wait a minute and reload the page. "
                "If an invoice was being posted, look at its status first."), 503

    @app.errorhandler(SettingsError)
    def wrong_settings(error):
        return str(error), 503

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if not password or session.get("logged_in"):
            return redirect(url_for("home"))
        error = None
        if request.method == "POST":
            # compare_digest takes equally long for every wrong password, so the time gives nothing away
            if hmac.compare_digest(request.form.get("password", "").encode(), password.encode()):
                session.clear()
                session["logged_in"] = True
                session.permanent = True
                return redirect(url_for("home"))
            time.sleep(1)  # slows down guessing
            error = "That password isn't right."
        return render_template("login.html", error=error, token=session["token"])

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    def context(running):
        records = [view(record) for record in running.desk.listing()]
        groups = [(title, [r for r in records if r["status"] in statuses]) for title, statuses in GROUPS]
        groups[0][1].reverse()  # oldest first, so that a new one never moves an Approve button
        return {"groups": [group for group in groups if group[1]], "inbox": running.inbox,
                "token": session["token"], "messages": list(running.desk.messages)}

    @app.get("/")
    def home():
        running = service.get()
        return render_template("desk.html", address=running.address, notice=request.args.get("changed"),
                               can_log_out=bool(password), where="on Render" if on_render else "on this PC",
                               **context(running))

    @app.get("/list")
    def listing():
        """Only the changing part. The page asks for it every few seconds."""
        return render_template("list.html", **context(service.get()))

    @app.post("/check-inbox")
    def check_inbox():
        inbox = service.get().inbox
        inbox.busy = True
        inbox.wake.set()
        return redirect(url_for("home"))

    @app.post("/invoice/<key>/<action>")
    def act(key, action):
        desk = service.get().desk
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
        desk = service.get().desk
        record = desk.records.get(key)  # only PDFs that are on the page
        content = desk.pdf(record["file"]).read_bytes() if record else None
        if content is None:
            abort(404)
        return Response(content, mimetype="application/pdf")

    return app


load_dotenv(HERE / ".env")
service = Service()
app = create_app(service)  # gunicorn looks for this. Nothing starts until the first visit


def main():
    parser = argparse.ArgumentParser(description="The invoice approval page, on this PC")
    parser.add_argument("--reset", action="store_true", help="forget practice postings and the page's history")
    options = parser.parse_args()
    missing = [name for name in NEEDED if not os.environ.get(name, "").strip()]
    if missing:
        raise SystemExit(f"Set these in .env first: {', '.join(missing)}")
    if port_in_use(PORT):
        raise SystemExit(f"The page is already running: http://127.0.0.1:{PORT}")
    try:
        service.current = Running(options.reset)  # right away, so that emails don't wait for a visit
    except (SettingsError, StorageError) as error:
        raise SystemExit(str(error))
    logging.getLogger("werkzeug").setLevel(logging.ERROR)  # the page asks for updates all the time
    print(f"Open http://127.0.0.1:{PORT} in your browser. Press Ctrl+C to stop.", flush=True)
    app.run(host="127.0.0.1", port=PORT, threaded=True)


if __name__ == "__main__":
    main()
