# SAP Invoicing custom agent

A learning project: an AI agent that reads supplier invoices, checks them
against purchase orders, and proposes postings for SAP S/4HANA.

**Made-up data and demo systems only.** Every company, invoice, purchase order
and bank account here is invented. Don't use this with real invoices or with a
real company's SAP system.

This project isn't affiliated with or endorsed by SAP.

## Plan

1. Read PO-based invoices (PDF) and check them against demo purchase orders.
2. Read suppliers and purchase orders from SAP's free API sandbox.
3. Post approved invoices to an S/4HANA trial system.

Nothing is ever posted without a person approving it first.
