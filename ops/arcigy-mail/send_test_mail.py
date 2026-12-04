"""Send one test e-mail through the configured server, with the stored PDF of an invoice attached.

Run inside `odoo shell`:

    ARCIGY_MAIL_TEST_TO=owner@example.com [ARCIGY_MAIL_TEST_INVOICE=20260003] [ARCIGY_MAIL_TEST_SEND=1] \
      /entrypoint.sh odoo shell -c <conf> -d <db> --no-http < send_test_mail.py

Without ARCIGY_MAIL_TEST_SEND=1 it only prints what it would send. The invoice is not changed:
no chatter message, not marked as sent. Its official PDF (invoice_pdf_report_id) is attached;
if the invoice has none yet, the PDF is rendered for this mail only and not stored.
"""
import base64
import os

from odoo.tools import email_normalize

to = email_normalize(os.environ["ARCIGY_MAIL_TEST_TO"])
if not to:
    raise SystemExit("ARCIGY_MAIL_TEST_TO is not a valid e-mail address")
send = os.environ.get("ARCIGY_MAIL_TEST_SEND") == "1"
company = env.company

Move = env["account.move"].sudo()
if os.environ.get("ARCIGY_MAIL_TEST_INVOICE"):
    move = Move.search([("name", "=", os.environ["ARCIGY_MAIL_TEST_INVOICE"]), ("move_type", "=", "out_invoice")], limit=1)
else:
    move = Move.search([("move_type", "=", "out_invoice"), ("state", "=", "posted")], order="id desc", limit=1)

attachments = []
if move and move.invoice_pdf_report_id:
    pdf = move.invoice_pdf_report_id
    attachments.append((pdf.name, pdf.raw, "stored PDF of the invoice, checksum " + pdf.checksum))
elif move:
    content, _type = env["ir.actions.report"].sudo()._render_qweb_pdf("account.account_invoices", move.ids)
    attachments.append((f"{(move.name or 'navrh').replace('/', '_')}.pdf", content, "PDF rendered for this test only (the invoice has no stored PDF)"))

server = env["ir.mail_server"].sudo().search([("active", "=", True)], order="sequence", limit=1)
from_email = company.email_formatted
invoice_line = f"V prílohe je PDF faktúry {move.name}." if move else "V Odoo zatiaľ nie je žiadna faktúra, preto je e-mail bez prílohy."
body = f"""<p>Dobrý deň,</p>
<p>toto je testovací e-mail z produkčného Odoo firmy {company.name}. Overuje, že e-maily odchádzajú z našej domény cez Resend a že prejdú kontroly SPF, DKIM a DMARC.</p>
<p>{invoice_line} Klientovi sa nič neposlalo a faktúra sa v Odoo nezmenila.</p>
<p>Keď na tento e-mail odpovieš, odpoveď má prísť na faktury@arcigy.com, teda tam, kam chodí branislav@arcigy.com.</p>
<p>Odoo</p>"""
values = {
    "subject": f"TEST – faktúra z Odoo ({company.name})",
    "email_from": from_email,
    "reply_to": company.catchall_formatted or from_email,
    "email_to": to,
    "body_html": body,
    "auto_delete": False,
}

print("[mail-test] server:", server.name, server.smtp_host, "from filter", server.from_filter)
print("[mail-test] from:", values["email_from"], "| reply-to:", values["reply_to"], "| to:", to)
print("[mail-test] subject:", values["subject"])
for name, _raw, note in attachments:
    print("[mail-test] attachment:", name, "-", note)
if not send:
    print("[mail-test] preview only: set ARCIGY_MAIL_TEST_SEND=1 to send")
    raise SystemExit(0)

mail = env["mail.mail"].sudo().create(values)
for name, raw, _note in attachments:
    attachment = env["ir.attachment"].sudo().create({
        "name": name, "datas": base64.b64encode(raw), "mimetype": "application/pdf",
        "res_model": "mail.message", "res_id": mail.mail_message_id.id,
    })
    mail.attachment_ids = [(4, attachment.id)]
mail.send(raise_exception=True)
env.cr.commit()
print("[mail-test] state:", mail.state, mail.failure_reason or "", "| message id:", mail.message_id)
