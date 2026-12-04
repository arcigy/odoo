from datetime import timedelta

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon


@tagged("post_install", "-at_install")
class TestClientInvoice(AccountTestInvoicingCommon):
    """One-off invoices made from the amounts on the client card ("Vystaviť faktúru")."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.today = fields.Date.context_today(cls.env.user)
        cls.client = cls.env["res.partner"].create({
            "name": "DELFI test",
            "is_company": True,
            "arcigy_client_key": "client_delfi_invoice_test",
            "arcigy_mrr": 100.0,
            "arcigy_setup_fee": 1000.0,
            "arcigy_setup_fee_invoiced_before": 600.0,
        })
        cls.billing_contact = cls.env["res.partner"].create(
            {"name": "DELFI účtáreň", "parent_id": cls.client.id, "type": "invoice"}
        )
        cls.setup_product = cls.env.ref("arcigy_client_crm.product_arcigy_setup_fee")
        cls.monthly_product = cls.env.ref("arcigy_client_crm.product_arcigy_monthly_fee")

    def _wizard(self, **values):
        action = self.client.action_arcigy_create_invoice()
        return self.env[action["res_model"]].with_context(action["context"]).create(values)

    def _create(self, **values):
        action = self._wizard(**values).action_create_invoice()
        domain = action.get("domain") or [("id", "=", action["res_id"])]
        return self.env["account.move"].search(domain, order="id")

    def _line(self, invoice):
        self.assertEqual(len(invoice.invoice_line_ids), 1)
        return invoice.invoice_line_ids

    def test_wizard_is_prefilled_from_the_client_card(self):
        wizard = self._wizard()
        self.assertTrue(wizard.include_monthly)
        self.assertEqual(wizard.monthly_amount, 100.0)
        self.assertEqual(wizard.period_start, fields.Date.start_of(self.today, "month"))
        self.assertEqual(wizard.period_end, fields.Date.end_of(self.today, "month"))
        self.assertEqual(wizard.monthly_supply_date, wizard.period_end)
        self.assertTrue(wizard.include_setup)
        self.assertEqual(wizard.setup_amount, 400.0, "Agreed 1000 minus 600 invoiced before Odoo.")
        self.assertEqual(wizard.setup_supply_date, self.today)

    def test_separate_invoices_for_setup_balance_and_month(self):
        setup_invoice, monthly_invoice = self._create(separate_invoices=True)

        for invoice in setup_invoice | monthly_invoice:
            self.assertEqual(invoice.state, "draft")
            self.assertEqual(invoice.move_type, "out_invoice")
            self.assertEqual(invoice.partner_id, self.billing_contact, "Invoices go to the billing contact.")
            self.assertEqual(invoice.invoice_date, self.today)

        setup_line = self._line(setup_invoice)
        self.assertEqual(setup_line.product_id, self.setup_product)
        self.assertEqual(setup_line.price_unit, 400.0)
        self.assertIn("Doplatok", setup_line.name)
        self.assertEqual(setup_invoice.taxable_supply_date, self.today)

        monthly_line = self._line(monthly_invoice)
        self.assertEqual(monthly_line.product_id, self.monthly_product)
        self.assertEqual(monthly_line.price_unit, 100.0)
        self.assertIn("Obdobie", monthly_line.name)
        self.assertEqual(monthly_invoice.taxable_supply_date, fields.Date.end_of(self.today, "month"))

        self.assertFalse(self._wizard().include_setup, "A second wizard must not invoice the fee again.")
        self.env.invalidate_all()  # the card is read in a new request
        self.assertEqual(self.client.arcigy_setup_fee_invoiced, 1000.0)
        self.assertEqual(self.client.arcigy_setup_fee_remaining, 0.0, "A draft already counts as invoiced.")

    def test_one_invoice_with_both_fees_uses_the_month_end_as_supply_date(self):
        invoice = self._create(separate_invoices=False)
        self.assertEqual(len(invoice), 1)
        self.assertEqual(invoice.invoice_line_ids.product_id, self.setup_product | self.monthly_product)
        self.assertEqual(invoice.amount_untaxed, 500.0)
        self.assertEqual(invoice.taxable_supply_date, fields.Date.end_of(self.today, "month"))

    def test_full_setup_fee_has_no_balance_note(self):
        self.client.arcigy_setup_fee_invoiced_before = 0.0
        invoice = self._create(include_monthly=False)
        line = self._line(invoice)
        self.assertEqual(line.price_unit, 1000.0)
        self.assertNotIn("Doplatok", line.name)

    def test_balance_note_writes_amounts_in_the_client_language(self):
        self.env["res.lang"]._activate_lang("sk_SK")
        (self.client | self.billing_contact).lang = "sk_SK"
        line = self._line(self._create(include_monthly=False))
        self.assertRegex(line.name, r"dohodnutá cena \D*1\s000,00\D*, predtým vyfakturované \D*600,00")

    def test_refund_and_cancel_return_the_setup_fee_to_be_invoiced(self):
        invoice = self._create(include_monthly=False)
        invoice.action_post()
        self.env.invalidate_all()
        self.assertEqual(self.client.arcigy_setup_fee_remaining, 0.0)

        refund = invoice._reverse_moves([{"invoice_date": self.today}])
        refund.action_post()
        self.env.invalidate_all()
        self.assertEqual(self.client.arcigy_setup_fee_invoiced, 600.0, "The credit note takes the 400 back.")
        self.assertEqual(self.client.arcigy_setup_fee_remaining, 400.0)

        draft = self._create(include_monthly=False)
        self.assertEqual(self._line(draft).price_unit, 400.0)
        self.env.invalidate_all()
        self.assertEqual(self.client.arcigy_setup_fee_remaining, 0.0)
        draft.button_cancel()
        self.env.invalidate_all()
        self.assertEqual(self.client.arcigy_setup_fee_remaining, 400.0, "A cancelled invoice does not count.")

    def test_wrong_input_is_refused(self):
        with self.assertRaises(UserError):
            self._create(include_monthly=False, include_setup=False)
        with self.assertRaises(UserError):
            self._create(include_setup=False, monthly_amount=0.0)
        with self.assertRaises(UserError):
            self._create(include_setup=False, period_end=fields.Date.start_of(self.today, "month") - timedelta(days=1))
        person = self.env["res.partner"].create({"name": "Bez kľúča"})
        with self.assertRaises(UserError):
            person.action_arcigy_create_invoice()
        self.assertFalse(
            self.env["account.move"].search([("partner_id", "child_of", self.client.id)]),
            "A refused wizard must not leave invoices behind.",
        )
