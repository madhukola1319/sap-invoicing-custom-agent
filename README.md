# SAP Invoicing custom agent

A learning project: an AI agent that reads supplier invoices, checks them
against purchase orders, and proposes postings for SAP S/4HANA.

**Made-up data and demo systems only.** Every company, invoice, purchase order
and bank account here is invented. Don't use this with real invoices or with a
real company's SAP system.

This project isn't affiliated with or endorsed by SAP.

## Plan

1. Read PO-based invoices (PDF) and check them against demo purchase orders. **(working)**
2. Read suppliers and purchase orders from SAP's free API sandbox.
3. Post approved invoices to an S/4HANA trial system.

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
| Quantity is received and not yet invoiced | Three-way match (GR-based) |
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

## Files

| File | What it does |
|---|---|
| [process_invoices.py](process_invoices.py) | The program: reads, checks and reports |
| [invoice_reader.py](invoice_reader.py) | Reads a PDF with Claude. The only AI part |
| [checks.py](checks.py) | The rules. Plain Python |
| [purchase_orders.json](purchase_orders.json) | Made-up orders, standing in for SAP |
| [make_invoices.py](make_invoices.py) | Makes the PDFs in [demo_invoices/](demo_invoices/) |
| [test_invoices.py](test_invoices.py) | Tests for the rules |

## Not covered yet

Credit notes, several tax rates on one invoice, invoices without a purchase
order, and delivery costs.
