# Arcigy invoicing setup

`setup_invoicing.py` prepares the Odoo company for issuing invoices to Arcigy clients and links
each client company to the app (`arcigy_client_crm`). It is idempotent: it only fills in what is
missing or different, and `"commit": false` (the default in the example) rolls everything back.

What it sets up:

- company identity printed on invoices (IČO, DIČ, IČ DPH, trade registry, IBAN);
- the Slovak chart of accounts, taxes and fiscal positions (`l10n_sk`), only on a company without
  journal entries;
- customer payments posting to the outstanding receipts account, so partial payments reconcile;
- the legal note printed on invoices with the EU reverse-charge taxes (`"eu_reverse_charge_note"`,
  on the taxes in `"eu_reverse_charge_taxes"`, default `["vy_eu_s"]`), so it appears once;
- the sales journal code and a digits-only payment reference (`"payment_reference_model": "number"`),
  usable as the variabilný symbol;
- invoice numbers (`"invoice_numbering"`, only before the first posted invoice of the sales journal):
  `"plain_numbers": true` gives one unbroken number per invoice (`20260001`, again from `0001` every
  year), `"last_number_before_odoo"` is the last number issued elsewhere (eFaktúra, digits only) so
  the first Odoo invoice of that year takes the next one, and `"credit_notes_in_invoice_series": true`
  numbers credit notes in the same series (otherwise `D20260001`);
- the sales tax and the printed name of the invoice products (`"products"`; the two client-card
  products come from `arcigy_client_crm`: monthly fee `ARC-MESACNE`, one-off fee `ARC-ZAVEDENIE`);
- how the PDF looks (`"presentation"`): paper format, layout, logo, payment QR code, amount in
  words, the Slovak date format (`04.12.2026`, this is the language setting, so Odoo screens
  follow it too), currency words (`Päťsto eur`) and the label `IČO` (l10n_sk prints `ID`).
  The Arcigy layout (`arcigy_client_crm.external_layout_arcigy` with the paper format
  `arcigy_client_crm.paperformat_arcigy`) puts the document number at the top right, supplier and
  customer side by side with IČO, DIČ and IČ DPH, and dates and payment details in one block;
- the currencies offered on invoices (`"currencies"`);
- each client company with its contract fields, payment term and an optional billing contact
  (`"invoice_contact"`, the address invoices go to).

Amounts (`mrr`, `setup_fee`, `setup_fee_invoiced_before`) live in the CRM (contact > tab
"Arcigy klient"). Leave them `null` in the config so a re-run never overwrites what was typed in
Odoo. A `null` value is never written.

The tax treatment (Arcigy registered under § 7a, reverse charge for EU B2B services, the legal
note text) must be confirmed by the accountant before the first real invoice.

## Run

1. Install the modules once: `odoo -d <db> -i l10n_sk,account_qr_code_sepa,arcigy_client_crm --stop-after-init`
   (or `ODOO_INIT=1` with `ODOO_INIT_MODULES`, see `docs/ARCIGY_ODOO_DEPLOYMENT.md`).
2. Copy `config.example.json` outside the repository, fill in real data, keep `"commit": false`.
3. Dry run, then set `"commit": true` and run again:

```sh
docker cp invoicing.json <odoo-container>:/tmp/invoicing.json
docker cp arcigy-logo.png <odoo-container>:/tmp/arcigy-logo.png
docker exec -u root <odoo-container> chmod 644 /tmp/invoicing.json /tmp/arcigy-logo.png
docker exec -i -e ARCIGY_INVOICING_CONFIG=/tmp/invoicing.json <odoo-container> \
  /entrypoint.sh odoo shell -c /tmp/geotherm-odoo.conf -d <db> --no-http < ops/arcigy-invoicing/setup_invoicing.py
docker exec -u root <odoo-container> rm /tmp/invoicing.json /tmp/arcigy-logo.png
```

The script signals the running Odoo server to drop its caches, so no restart is needed.

After the first run, trust the company bank account by hand (Accounting > Configuration > Bank
Accounts > the IBAN > "Send Money"). Odoo only lets a person do that, and an untrusted account is
left off posted invoices.

## Issuing an invoice

Contact > tab "Arcigy klient" > "Vystaviť faktúru". The wizard is prefilled from the card: the
monthly fee (MRR) for the current month and what is left of the one-off fee (agreed fee minus
what was invoiced before Odoo and in Odoo; drafts count, cancelled invoices and credit notes do
not). It creates draft invoices, by default one per fee with its own taxable supply date (end of
the period for the monthly fee, the issue date for the one-off fee). Everything else (dates,
terms, notes, lines) is edited on the invoice; "Potvrdiť" posts it and "Tlač" gives the PDF.

## Automatic monthly invoices

Contact > tab "Arcigy klient" > "Automatická mesačná faktúra" (off by default, accounting users
only, company Arcigy s. r. o. only: `res.company.arcigy_auto_invoicing`, set by the module for
IČ DPH SK2122784257). The cron "Arcigy: automatické mesačné faktúry" runs every hour; from 7:00
(Europe/Bratislava) on the 1st it issues the invoice for that month in advance, made by the same
wizard logic as "Vystaviť faktúru" (MRR, client currency, product taxes and fiscal position,
payment term, taxable supply date = last day of the month, variable symbol = number), posts it
and e-mails it to the billing contact with the approved template. The Storage Box archive stores
the PDF on its own. Results and errors go to the Discuss channel #financie.

- One invoice per client and month: every customer invoice with the monthly fee carries its month
  (`account.move.arcigy_monthly_period`; set by the wizard, otherwise the month of the supply
  date) and a unique index allows one invoice per client and month that is neither cancelled nor
  fully credited. The wizard refuses a month that is already invoiced.
- "Fakturovať automaticky od" is the first month the cron may invoice. Switching on sets it to the
  month after the last invoiced one, at the earliest next month; switching off clears it, so the
  months in between are never caught up. The cron only moves forward (after the last month with
  any invoice), catches up missed months in order, at most 3 at once.
- One client and month is one transaction: invoice, PDF and the queued e-mail, or nothing (no
  draft, no used number). A failed e-mail leaves the posted invoice, is reported and is retried
  every hour; sending it by hand ("Poslať") also counts. The same error is reported once.

The config holds company bank details and client data: never commit it.
