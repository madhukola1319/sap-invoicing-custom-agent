# Settings for gunicorn, the web server that Render uses (start command: gunicorn web:app).
# gunicorn reads this file by itself. It only runs on Linux; on Windows use python web.py.

# One process, because it keeps the invoices in memory and holds the lock on the data
workers = 1

# Threads, so that the page stays responsive while an invoice is being posted
threads = 4

# Posting reads the order from SAP's sandbox again, which can take a while
timeout = 200
