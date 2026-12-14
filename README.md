# SAP Invoicing custom agent

A learning project: an AI agent that reads supplier invoices, checks them
against purchase orders, and proposes postings for SAP S/4HANA.

**Made-up data and demo systems only.** Every company, invoice, purchase order
and bank account here is invented. Don't use this with real invoices or with a
real company's SAP system.

This project isn't affiliated with or endorsed by SAP.

## Plan

1. Read PO-based invoices (PDF) and check them against demo purchase orders. **(working)**
2. Read suppliers and purchase orders from SAP's free API sandbox. **(working)**
3. Approve invoices and post them to a practice SAP on your own PC. **(working)**
4. Post to an S/4HANA trial system.

Nothing is ever posted without a person approving it first.

## How it works

```
PDF invoice -> Claude copies the details -> Python checks them -> a person approves
```

The AI only reads. Every decision is made by ordinary Python rules, so the same
details always give the same answer, and text on an invoice can't change the rules.

| Check | Like in SAP |
|---|---|
| Line amounts, net, tax and total add up | Balance check |
| Price is no more than 2% over the order | Price tolerance |
| Quantity is received and not yet invoiced (ordered, if no receipt is expected) | Three-way match |
| Supplier, currency, item and material match the order | PO reference |
| Invoice number not handled before for this supplier | Duplicate invoice check |
| Bank account is the one on file | Vendor bank details |
| Invoice date isn't in the future | Document date |

## Run it (Windows PowerShell)

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env         # then put your Claude API key in .env
python process_invoices.py     # read and check the demo invoices
python test_invoices.py        # test the rules (no API key needed)
```

Each PDF is sent to the Claude API, so use made-up invoices only.

## Check against SAP's sandbox

The sandbox is SAP's free, shared S/4HANA Cloud system with sample data. Get a key
at [api.sap.com](https://api.sap.com) with a personal account, put it in `.env` as
`SAP_API_KEY`, then:

```powershell
python make_sandbox_invoices.py     # make invoices for orders in the sandbox
python process_invoices.py --sap    # check them against SAP
```

[sap_client.py](sap_client.py) only reads: it can't post or change anything. It
works out what was received from the goods movements and what was invoiced from the
posted invoices, including reversals. If it meets something it doesn't support,
such as a different price unit of measure, the invoice goes to a person.

## Approve and post (practice SAP)

[practice_sap.py](practice_sap.py) is a small stand-in for SAP's supplier invoice
API that runs only on your PC. It isn't SAP software, and passing its checks
doesn't prove that a real SAP would accept a posting.

```powershell
python practice_sap.py                # terminal 1: leave it running
python process_invoices.py --post     # terminal 2: type yes for each invoice to post
```

- Add `--sap` to both commands to use orders from SAP's sandbox.
- `python practice_sap.py --reset` starts again with nothing posted.
- `python practice_sap.py --fail lost-answer` loses the answer to the next posting,
  to show that the invoice still isn't posted twice.

The program chooses the goods receipt (one that covers the quantity, or else the
oldest first) and the tax code (from a table in [posting.py](posting.py)), and shows
both before you decide. Every decision is logged in `results/postings.jsonl`.
[posting.py](posting.py) refuses to send to any address except this PC.

## Files

| File | What it does |
|---|---|
| [process_invoices.py](process_invoices.py) | The program: reads, checks and reports |
| [invoice_reader.py](invoice_reader.py) | Reads a PDF with Claude. The only AI part |
| [checks.py](checks.py) | The rules. Plain Python |
| [sap_client.py](sap_client.py) | Reads orders, receipts and invoices from SAP |
| [posting.py](posting.py) | Builds the posting, asks you, and sends it |
| [practice_sap.py](practice_sap.py) | A practice SAP on your PC |
| [purchase_orders.json](purchase_orders.json) | Made-up orders, standing in for SAP |
| [make_invoices.py](make_invoices.py) | Makes the PDFs in [demo_invoices/](demo_invoices/) |
| [make_sandbox_invoices.py](make_sandbox_invoices.py) | Makes PDFs for orders in SAP's sandbox |
| [test_invoices.py](test_invoices.py) | Tests for the rules |

## Not covered yet

Credit notes, several tax rates on one invoice, invoices without a purchase
order, and delivery costs.
