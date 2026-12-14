"""Where the history, the PDFs and the practice postings are kept.

On your PC they're files in results/. On Render files disappear at every restart, so
with DATABASE_URL set they're rows in a Postgres table instead: sap_invoices.files.
"sap_invoices" is a schema of its own, apart from other apps in the same database.

Both kinds work the same for the rest of the program:

    folder.file("invoices.json").read_text()      None if it doesn't exist
"""

import os
import threading
from pathlib import Path

LOCK = 5001994  # any number, as long as no other app in this database uses it

CREATE = """
CREATE SCHEMA IF NOT EXISTS sap_invoices;
CREATE TABLE IF NOT EXISTS sap_invoices.files (
    name       text PRIMARY KEY,
    content    bytea NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT now()
);
"""


class StorageError(Exception):
    """The data can't be read or saved. Nothing may be posted until it can."""


class InUse(StorageError):
    """Another copy of the program is using the data."""


class Text:
    def read_text(self):
        content = self.read_bytes()
        return None if content is None else content.decode("utf-8")

    def write_text(self, text):
        self.write_bytes(text.encode("utf-8"))


# --- Files on this PC ----------------------------------------------------------------

class LocalFile(Text):
    def __init__(self, path):
        self.path = Path(path)
        self.name = self.path.name

    def read_bytes(self):
        return self.path.read_bytes() if self.path.exists() else None

    def write_bytes(self, content):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = self.path.with_name(self.path.name + ".new")
        new.write_bytes(content)  # a crash while writing can't damage the old file
        os.replace(new, self.path)

    def append_text(self, text):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "ab") as file:
            file.write(text.encode("utf-8"))

    def delete(self):
        self.path.unlink(missing_ok=True)


class LocalFolder:
    broken = False

    def __init__(self, path):
        self.path = Path(path)

    def file(self, name):
        return LocalFile(self.path / name)

    def check(self):
        pass

    def close(self):
        pass


# --- Postgres ----------------------------------------------------------------------------

class DatabaseFolder:
    """All reads and writes use one connection, which also holds a lock.

    The lock means that only one copy of the program uses the data, for example while
    Render replaces an old version with a new one. Postgres drops the lock if the
    connection is lost, so after that this object refuses to do anything: another copy
    may have taken over. The program must then start again with a new one.
    """

    def __init__(self, url):
        import psycopg  # only needed with a database
        self.psycopg, self.broken, self.lock = psycopg, False, threading.Lock()
        try:
            self.connection = psycopg.connect(url, autocommit=True, connect_timeout=10)
        except psycopg.Error as error:  # its text can contain the address, so don't show it
            self.broken = True
            raise StorageError(f"The database can't be reached ({type(error).__name__})") from None
        try:
            if not self.run("SELECT pg_try_advisory_lock(%s)", LOCK)[0][0]:
                raise InUse("Another copy of this program is using the data")
            self.run(CREATE)
        except StorageError:
            self.close()
            raise

    def run(self, sql, *values):
        with self.lock:
            if self.broken:
                raise StorageError("The database connection was lost")
            try:
                cursor = self.connection.execute(sql, values or None)
                return cursor.fetchall() if cursor.description else []
            except self.psycopg.Error as error:
                self.broken = True
                raise StorageError(f"The database can't be used ({type(error).__name__})") from None

    def file(self, name):
        return DatabaseFile(self, name)

    def check(self):
        self.run("SELECT 1")

    def close(self):
        self.broken = True
        self.connection.close()


class DatabaseFile(Text):
    def __init__(self, folder, name):
        self.folder, self.name = folder, name

    def read_bytes(self):
        rows = self.folder.run("SELECT content FROM sap_invoices.files WHERE name = %s", self.name)
        return bytes(rows[0][0]) if rows else None

    def write_bytes(self, content):
        self.folder.run("""INSERT INTO sap_invoices.files (name, content) VALUES (%s, %s)
                           ON CONFLICT (name) DO UPDATE SET content = excluded.content, changed_at = now()""",
                        self.name, content)

    def append_text(self, text):
        self.folder.run("""INSERT INTO sap_invoices.files AS f (name, content) VALUES (%s, %s)
                           ON CONFLICT (name) DO UPDATE SET content = f.content || excluded.content,
                                                            changed_at = now()""",
                        self.name, text.encode("utf-8"))

    def delete(self):
        self.folder.run("DELETE FROM sap_invoices.files WHERE name = %s", self.name)


def open_folder(local):
    """The database if DATABASE_URL is set, or else this folder on the PC."""
    url = os.environ.get("DATABASE_URL", "").strip()
    return DatabaseFolder(url) if url else LocalFolder(local)
