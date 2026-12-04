from lxml import html as lxml_html

from odoo import Command, fields
from odoo.tests import tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.arcigy_client_crm.models.account_move import PLAIN_NUMBER_REGEX


@tagged("post_install", "-at_install")
class TestInvoiceReport(AccountTestInvoicingCommon):
    """The Arcigy invoice PDF: number at the top, both parties with their tax ids, payment details."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.company_data["company"]
        cls.company.write({"vat": "SK2122784257", "company_registry": "57503028", "email": "fakturacia@arcigy.test"})
        cls.company_data["default_journal_sale"].sequence_override_regex = PLAIN_NUMBER_REGEX
        cls.partner_a.write({"is_company": True, "vat": "CZ46708316", "company_registry": "46708316"})
        cls.invoice = cls._create_invoice(
            partner_id=cls.partner_a.id,
            taxable_supply_date=fields.Date.context_today(cls.env.user),
            invoice_line_ids=[Command.create({"name": "Arcigy", "quantity": 1, "price_unit": 100.0, "tax_ids": []})],
            post=True,
        )

    def _html(self):
        html, _ = self.env["ir.actions.report"]._render_qweb_html("account.report_invoice", self.invoice.ids)
        return html.decode()

    def test_arcigy_layout_shows_number_parties_and_payment(self):
        self.company.external_report_layout_id = self.env.ref("arcigy_client_crm.external_layout_arcigy")

        html = self._html()

        titles = lxml_html.fromstring(html).xpath("//div[contains(@class, 'header')]//div[@class='o_arcigy_title']")
        self.assertEqual(len(titles), 1, "The document number sits in the page header.")
        self.assertRegex(self.invoice.name, r"^\d{8}$")
        self.assertEqual(titles[0].text_content().split()[-1], self.invoice.name, "The number is printed in one piece.")
        for text in ("Dodávateľ", "Odberateľ", "SK2122784257", "57503028", "CZ46708316", "46708316",
                     "Dátum dodania", "Dátum splatnosti", "Variabilný symbol"):
            self.assertIn(text, html)
        self.assertNotIn("fakturacia@arcigy.test", html, "The owner wants no e-mail on the invoice.")

    def test_other_layouts_are_unchanged(self):
        self.company.external_report_layout_id = self.env.ref("web.external_layout_standard")

        html = self._html()

        self.assertNotIn("o_arcigy", html)
        self.assertIn(self.invoice.name, html)
