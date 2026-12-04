"""Send one test e-mail through the configured server, with the stored PDF of an invoice attached.

Run inside `odoo shell`:

    ARCIGY_MAIL_TEST_TO=owner@example.com [ARCIGY_MAIL_TEST_INVOICE=20260003] [ARCIGY_MAIL_TEST_SEND=1] \
      /entrypoint.sh odoo shell -c <conf> -d <db> --no-http < send_test_mail.py

Without ARCIGY_MAIL_TEST_SEND=1 it only prints what it would send. The invoice is not changed:
no chatter message, not marked as sent. Its official PDF (invoice_pdf_report_id) is attached;
if the invoice has none yet, the PDF is rendered for this mail only and not stored.

ARCIGY_MAIL_TEST_SAMPLE=1 attaches instead the PDF of a sample draft invoice (no number, made-up
customer), created and rolled back inside a savepoint: nothing of it stays in the database.
ARCIGY_MAIL_TEST_PDF_OUT=<path> also writes the attachment there, to look at it before sending.
"""
import base64
import os

from odoo.tools import email_normalize

to = email_normalize(os.environ["ARCIGY_MAIL_TEST_TO"])
if not to:
    raise SystemExit("ARCIGY_MAIL_TEST_TO is not a valid e-mail address")
send = os.environ.get("ARCIGY_MAIL_TEST_SEND") == "1"
sample = os.environ.get("ARCIGY_MAIL_TEST_SAMPLE") == "1"
company = env.company

Move = env["account.move"].sudo()
if sample:
    move = Move
elif os.environ.get("ARCIGY_MAIL_TEST_INVOICE"):
    move = Move.search([("name", "=", os.environ["ARCIGY_MAIL_TEST_INVOICE"]), ("move_type", "=", "out_invoice")], limit=1)
else:
    move = Move.search([("move_type", "=", "out_invoice"), ("state", "=", "posted")], order="id desc", limit=1)


class _RollBack(Exception):
    pass


def render_sample_pdf():
    """PDF of a draft invoice that never reaches the database (no number is used up)."""
    moves_before = Move.search_count([])
    try:
        with env.cr.savepoint():
            lang = "sk_SK" if env["res.lang"].sudo().search_count([("code", "=", "sk_SK")]) else False
            partner = env["res.partner"].sudo().create({
                "name": "Ukážkový odberateľ s. r. o.", "street": "Ukážková 1", "zip": "811 01",
                "city": "Bratislava", "country_id": company.country_id.id, "is_company": True, "lang": lang,
            })
            # The monthly fee product of the CRM invoices, so taxes and texts are those of a real invoice.
            product = env["product.product"].sudo().search([("default_code", "=", "ARC-MESACNE")], limit=1)
            line = {"quantity": 1, "price_unit": 100.0}
            line.update({"product_id": product.id} if product else {"name": "Ukážková položka – test e-mailu"})
            draft = Move.create({"move_type": "out_invoice", "partner_id": partner.id, "invoice_line_ids": [(0, 0, line)]})
            draft.invoice_line_ids.price_unit = 100.0
            content, _type = env["ir.actions.report"].sudo()._render_qweb_pdf("account.account_invoices", draft.ids)
            raise _RollBack(content)
    except _RollBack as done:
        env.invalidate_all()
        if Move.search_count([]) != moves_before:
            raise SystemExit("the sample invoice was not rolled back")
        return done.args[0]


attachments = []
if sample:
    attachments.append(("Ukazka_faktury.pdf", render_sample_pdf(), "sample draft invoice PDF, nothing stored"))
elif move and move.invoice_pdf_report_id:
    pdf = move.invoice_pdf_report_id
    attachments.append((pdf.name, pdf.raw, "stored PDF of the invoice, checksum " + pdf.checksum))
elif move:
    content, _type = env["ir.actions.report"].sudo()._render_qweb_pdf("account.account_invoices", move.ids)
    attachments.append((f"{(move.name or 'navrh').replace('/', '_')}.pdf", content, "PDF rendered for this test only (the invoice has no stored PDF)"))

server = env["ir.mail_server"].sudo().search([("active", "=", True)], order="sequence", limit=1)
from_email = company.email_formatted
if sample:
    invoice_line = ("V produkčnom Odoo zatiaľ nie je žiadna vystavená faktúra, preto je v prílohe ukážkové PDF návrhu "
                    "faktúry bez čísla pre vymysleného odberateľa. V Odoo sa neuložilo a klientovi sa nič neposlalo.")
elif move:
    invoice_line = f"V prílohe je PDF faktúry {move.name}. Klientovi sa nič neposlalo a faktúra sa v Odoo nezmenila."
else:
    invoice_line = "V Odoo zatiaľ nie je žiadna faktúra, preto je e-mail bez prílohy. Klientovi sa nič neposlalo."
body = f"""<p>Dobrý deň,</p>
<p>toto je testovací e-mail z produkčného Odoo firmy {company.name.rstrip(".")}. Overuje, že e-maily odchádzajú z našej domény cez Resend a že prejdú kontroly SPF, DKIM a DMARC.</p>
<p>{invoice_line}</p>
<p>Keď na tento e-mail odpovieš, odpoveď má prísť na {company.catchall_email}, teda tam, kam chodí branislav@arcigy.com.</p>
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
shown_from = values["email_from"]
if server.from_filter and not server._match_from_filter(company.email, server.from_filter):
    # Odoo keeps the display name and puts the alias domain's default from in its place.
    shown_from += f' (goes out as "{company.name}" <{company.default_from_email}>)'
print("[mail-test] from:", shown_from, "| reply-to:", values["reply_to"], "| to:", to)
print("[mail-test] subject:", values["subject"])
for name, raw, note in attachments:
    print("[mail-test] attachment:", name, "-", note, f"({len(raw)} bytes)")
    if os.environ.get("ARCIGY_MAIL_TEST_PDF_OUT"):
        with open(os.environ["ARCIGY_MAIL_TEST_PDF_OUT"], "wb") as handle:
            handle.write(raw)
print("[mail-test] text:", " ".join(body.replace("<p>", "").replace("</p>", "").split()))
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
