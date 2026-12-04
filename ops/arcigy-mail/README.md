# Arcigy outgoing mail

Odoo sends e-mail (first of all invoices to clients) as `"Arcigy s. r. o." <faktury@invoice.arcigy.com>`
through [Resend](https://resend.com) over SMTP. Replies go to `faktury@arcigy.com`. DNS stays on
Cloudflare.

Resend has the subdomain `invoice.arcigy.com` verified (not `arcigy.com`), and Resend only sends
From addresses of a verified domain. `invoice.arcigy.com` has no MX record, so replies must go to
an address of `arcigy.com`, which Cloudflare Email Routing receives.

| Part | Where | Value |
|---|---|---|
| SMTP server | Odoo, Settings > Technical > Outgoing Mail Servers | `smtp.resend.com:2465`, SSL/TLS, user `resend` (Hetzner blocks outgoing port 465; 2465 is Resend's alternative SSL port) |
| SMTP password | same record (`smtp_pass`) | Resend API key with **Sending access** for `invoice.arcigy.com` only |
| Sender check | `from_filter` of the server | `invoice.arcigy.com`: Odoo sends only From addresses of this domain through it |
| Company e-mail | Arcigy s. r. o. | `faktury@arcigy.com`, the From of invoice mails before the rewrite below |
| Alias domain | Settings > Technical > Alias Domains, set on the company | `arcigy.com`: default from `faktury@invoice.arcigy.com` (replaces every From the filter refuses, the display name stays), catchall `faktury` (Reply-To `faktury@arcigy.com`), bounce `bounce` |
| Domain authentication | Cloudflare DNS (added 17. 10. 2026 for Resend) | DKIM `resend._domainkey.invoice`, return path `send.invoice` and `rsend.invoice` (CNAME to Resend), DMARC from `_dmarc.arcigy.com` |
| Replies | Cloudflare Email Routing | rule `faktury@arcigy.com` forwards to the owner's mailbox |

The Arcigy invoice PDF layout prints no e-mail address, so the company e-mail changes nothing
on the PDF. Reply-To shows the name of the message author (the Odoo user who sends).

## What changes when the server works

- Every e-mail Odoo creates is really sent: invoices sent with "Odoslať", chatter messages
  ("Send message") to followers who have an e-mail address (posting an invoice makes the
  customer a follower), password reset and invitation mails.
- Log notes, and messages to users or contacts without an e-mail address, send nothing.
- Old failed mails (state "exception") are never retried. The script refuses to run while mails
  wait in the outgoing queue, so nothing old leaves unseen.
- `"digest_active": false` switches off the periodic Odoo digest; its recipients are internal
  bot users without real mailboxes.

## Run

1. Copy `config.example.json` outside the repository, keep `"commit": false`.
2. Put the Resend API key into a file readable only by you (it is never printed):
   `(umask 077; pbpaste > ~/.ssh/arcigy-resend-odoo.key) && pbcopy < /dev/null`
3. Dry run, then `"commit": true`:

```sh
docker cp mail.json <odoo-container>:/tmp/mail.json
docker cp ~/.ssh/arcigy-resend-odoo.key <odoo-container>:/tmp/smtp.key
docker exec -u root <odoo-container> sh -c 'chown odoo /tmp/mail.json /tmp/smtp.key && chmod 600 /tmp/mail.json /tmp/smtp.key'
docker exec -i -e ARCIGY_MAIL_CONFIG=/tmp/mail.json -e ARCIGY_MAIL_SMTP_PASSWORD_FILE=/tmp/smtp.key <odoo-container> \
  /entrypoint.sh odoo shell -c /tmp/geotherm-odoo.conf -d <db> --no-http < ops/arcigy-mail/setup_mail.py
docker exec -u root <odoo-container> rm -f /tmp/mail.json /tmp/smtp.key
```

The script logs in to the SMTP server and checks that it accepts the sender, without sending an
e-mail (`test_connection`). Without `ARCIGY_MAIL_SMTP_PASSWORD_FILE` an existing server keeps its
password, so later runs need no key.

## Test e-mail

`send_test_mail.py` sends one e-mail to `ARCIGY_MAIL_TEST_TO` through the configured server,
with the stored PDF of the newest posted invoice (or `ARCIGY_MAIL_TEST_INVOICE`) attached. The
invoice does not change: no chatter message, not marked as sent. Without
`ARCIGY_MAIL_TEST_SEND=1` it only prints what it would send.

While there is no invoice yet, `ARCIGY_MAIL_TEST_SAMPLE=1` attaches the PDF of a sample draft
invoice (no number, made-up customer, monthly fee product) that is created and rolled back in a
savepoint, so nothing stays in the database. `ARCIGY_MAIL_TEST_PDF_OUT=/tmp/x.pdf` writes the
attachment into the container to look at it before sending.

```sh
docker exec -i -e ARCIGY_MAIL_TEST_TO=<owner address> <odoo-container> \
  /entrypoint.sh odoo shell -c /tmp/geotherm-odoo.conf -d <db> --no-http < ops/arcigy-mail/send_test_mail.py
```

## Check a sent e-mail

In the received message: `spf=pass`, `dkim=pass header.d=invoice.arcigy.com`, `dmarc=pass` in
`Authentication-Results`. In Gmail: the three dots > "Show original".

## Restored copies

`odoo neutralize` deactivates every mail server, so a restored copy sends nothing. To test on a
copy without real sending, point a test server at a local SMTP sink instead of Resend.
