from odoo.tests import tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.mail.tests.common import MailCommon


@tagged("post_install", "-at_install")
class TestInvoiceMail(AccountTestInvoicingCommon, MailCommon):
    """The e-mail a client gets with an invoice ("Odoslať")."""

    def test_invoice_mail_goes_to_the_billing_contact_with_arcigy_text_and_no_portal_link(self):
        client = self.env["res.partner"].create({"name": "DELFI mail test", "is_company": True, "email": "info@client.test"})
        billing = self.env["res.partner"].create({
            "name": "Aleš test", "parent_id": client.id, "type": "invoice", "email": "ales@client.test",
        })
        invoice = self.init_invoice("out_invoice", partner=billing, amounts=[1400.0], post=True)
        wizard = self.env["account.move.send.wizard"].with_context(
            active_model="account.move", active_ids=invoice.ids,
        ).create({"sending_methods": ["email"]})

        with self.mock_mail_gateway(mail_unlink_sent=False):
            wizard.action_send_and_print(allow_fallback_pdf=True)

        to_client = [mail for mail in self._mails if "client.test" in " ".join(mail["email_to"])]
        self.assertEqual(len(to_client), 1, "One e-mail to the client.")
        sent = to_client[0]
        recipients = " ".join(sent["email_to"])
        self.assertIn("ales@client.test", recipients)
        self.assertNotIn("info@client.test", recipients, "Only the billing contact gets the invoice.")
        self.assertEqual(sent["subject"], f"Faktúra {invoice.name} – {invoice.company_id.name}")
        self.assertIn("variabilný symbol", sent["body"])
        self.assertIn(invoice.payment_reference or invoice.name, sent["body"])
        self.assertIn("Branislav Laubert", sent["body"])
        for portal_part in ("access_token", "/mail/view", "/my/invoices", "auth_signup_token"):
            self.assertNotIn(portal_part, sent["body"], "No button or link to the Odoo portal.")
        self.assertTrue(any(attachment[0].endswith(".pdf") for attachment in sent["attachments"]), "The invoice PDF is attached.")
