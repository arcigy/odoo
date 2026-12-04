# Arcigy outgoing mail

Odoo sends e-mail (first of all invoices to clients) from `faktury@arcigy.com` through
[Resend](https://resend.com) over SMTP. DNS for `arcigy.com` stays on Cloudflare.

| Part | Where | Value |
|---|---|---|
| SMTP server | Odoo, Settings > Technical > Outgoing Mail Servers | `smtp.resend.com:465`, SSL/TLS, user `resend` |
| SMTP password | same record (`smtp_pass`) | Resend API key with **Sending access** for `arcigy.com` only |
| Sender | company e-mail of Arcigy s. r. o. | `faktury@arcigy.com` (From and Reply-To of invoice mails) |
| Sender check | `from_filter` of the server | `arcigy.com`: Odoo sends only From addresses of this domain through it |
| Domain authentication | Cloudflare DNS of `arcigy.com` | Resend DKIM (`resend._domainkey`) and the return path subdomain (`send`), DMARC `_dmarc` |
| Replies | Cloudflare Email Routing | `faktury@arcigy.com` is forwarded to the owner's mailbox |

The Arcigy invoice PDF layout prints no e-mail address, so the company e-mail changes nothing
on the PDF.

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

## Check a sent e-mail

In the received message: `spf=pass`, `dkim=pass header.d=arcigy.com`, `dmarc=pass` in
`Authentication-Results`. In Gmail: the three dots > "Show original".

## Restored copies

`odoo neutralize` deactivates every mail server, so a restored copy sends nothing. To test on a
copy without real sending, point a test server at a local SMTP sink instead of Resend.
