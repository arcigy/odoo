# Invoice PDFs on the Storage Box

`arcigy_invoice_archive` stores every posted customer invoice and credit note of Arcigy s. r. o. as a PDF
on the Hetzner Storage Box, within minutes of posting:

```
odoo/faktury/vydane/2026/20260003.pdf
odoo/faktury/vydane/2026/20260003_v2.pdf   # the same invoice reset to draft and posted again
```

- The stored PDF is the invoice's official PDF (`invoice_pdf_report_id`), the file Odoo attaches when the
  invoice is sent, so the archive and the client's e-mail carry identical bytes. If the invoice was not
  sent yet, the cron creates that PDF the way the Send wizard does; sending later reuses it and still
  marks the invoice as sent.
- Files are written once: a new name is used instead of replacing an existing file (SFTP rename refuses
  an existing target; checked against the real Storage Box on 2026-12-04, unlike the `posix-rename`
  that the `sftp` command line tool uses).
- Posting never waits for the Storage Box. The cron `Arcigy: faktúry na Storage Box` runs every 5
  minutes and right after posting. Failures are retried after 5, 15, 60 minutes and then every 6
  hours; the invoice shows a red banner, the record in Accounting > Customers > Faktúry na Storage Boxe
  keeps the error, and after 3 failed attempts the invoice gets a to-do activity that closes itself
  once the upload succeeds.
- Invoices posted before the module was installed are picked up by the same cron (50 per run).
- Only companies with "Ukladať faktúry na Storage Box" on the company form are archived. Installing
  the module switches it on for Arcigy s. r. o. (IČ DPH SK2122784257), or for the only company of
  the database.

## Storage Box access

The Storage Box has one folder for everything Odoo stores, `odoo/` in its root, with a dedicated
sub-account whose home directory is that folder (SSH on, Samba and WebDAV off, key login only):

```
odoo/
├── PRECITAJ.txt        # what each folder is for (Slovak)
├── faktury/
│   ├── vydane/<year>/  # issued invoices and credit notes (one number series), this module
│   └── prijate/<year>/ # vendor bills, later
├── exporty/<year>/     # exports for the accountant, later
└── dokumenty/          # other documents from Odoo (contracts, offers), later
```

Later features reuse the same sub-account and add their own folder next to `faktury/vydane`.

The private key lives in `~/.arcigy-secrets/storagebox-odoo-faktury` on the Mac and in
the CapRover app variables, never in git or in the database.

Install the public key in the sub-account (it asks for the sub-account password once):

```sh
cat ~/.arcigy-secrets/storagebox-odoo-faktury.pub | ssh -p23 uXXXXXX-subN@uXXXXXX.your-storagebox.de install-ssh-key
```

Check from the Mac that key login works and lands in the invoice folder:

```sh
sftp -P 23 -i ~/.arcigy-secrets/storagebox-odoo-faktury uXXXXXX-subN@uXXXXXX.your-storagebox.de
```

## CapRover app variables (`arcigy-odoo`)

| Variable | Value |
|---|---|
| `ARCIGY_INVOICE_ARCHIVE_SFTP_HOST` | `uXXXXXX.your-storagebox.de` |
| `ARCIGY_INVOICE_ARCHIVE_SFTP_PORT` | `23` |
| `ARCIGY_INVOICE_ARCHIVE_SFTP_USER` | `uXXXXXX-subN` |
| `ARCIGY_INVOICE_ARCHIVE_SFTP_KEY_B64` | `base64 < ~/.arcigy-secrets/storagebox-odoo-faktury \| tr -d '\n'` |
| `ARCIGY_INVOICE_ARCHIVE_SFTP_HOSTKEY_SHA256` | fingerprint from `ssh-keyscan -p 23 uXXXXXX.your-storagebox.de \| ssh-keygen -lf -`, without `SHA256:` |
| `ARCIGY_INVOICE_ARCHIVE_ROOT` | `faktury/vydane` (folder inside the sub-account home) |

Without these variables nothing is uploaded and every invoice shows "Storage Box nie je nastavený".

## Deploy

1. Backup (`~/Documents/Codex/CapRover/ops/odoo-backup/backup.sh`) and check it.
2. Set the variables above on the app (this restarts Odoo).
3. Merge to `main` (CI builds the image with `paramiko` and deploys).
4. Right after the deploy run, install once in the running container:
   `~/Documents/Codex/arcigy-agenti/setup/install_module.sh arcigy_invoice_archive` (`odoo -i`, the running
   server picks up the new module itself). Fallback: `ODOO_INIT=1` + `ODOO_INIT_MODULES=arcigy_invoice_archive`
   on the app, restart, then remove both.
5. Within 5 minutes every posted invoice is in `odoo/faktury/vydane/<year>/<number>.pdf`; check the list in Accounting >
   Customers > Faktúry na Storage Boxe (all "Uložené") and the folder on the Storage Box.
