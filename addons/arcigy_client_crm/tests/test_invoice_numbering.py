from odoo import Command, fields
from odoo.tests import tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.arcigy_client_crm.models.account_move import PLAIN_NUMBER_REGEX


@tagged("post_install", "-at_install")
class TestInvoiceNumbering(AccountTestInvoicingCommon):
    """Arcigy invoice numbers: one unbroken number per invoice that continues the eFaktúra series."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.year = fields.Date.context_today(cls.env.user).year
        cls.journal = cls.company_data["default_journal_sale"]
        cls.journal.write({
            "sequence_override_regex": PLAIN_NUMBER_REGEX,
            "refund_sequence": False,
            "invoice_reference_model": "number",
        })

    def _invoice(self, invoice_date=None, journal=None):
        return self._create_invoice(
            invoice_date=invoice_date or fields.Date.context_today(self.env.user),
            partner_id=self.partner_a.id,
            journal_id=(journal or self.journal).id,
            invoice_line_ids=[Command.create({"name": "Arcigy", "quantity": 1, "price_unit": 100.0, "tax_ids": []})],
            post=True,
        )

    def test_first_invoice_continues_after_the_last_efaktura_number(self):
        self.journal.arcigy_number_before_odoo = "%d0007" % self.year

        first, second = self._invoice(), self._invoice()

        self.assertEqual(first.name, "%d0008" % self.year)
        self.assertEqual(second.name, "%d0009" % self.year)
        self.assertEqual(first.payment_reference, first.name, "The variable symbol is the invoice number.")

    def test_without_an_old_number_the_series_starts_at_one(self):
        self.assertEqual(self._invoice().name, "%d0001" % self.year)

    def test_a_new_year_starts_again_at_one(self):
        self.journal.arcigy_number_before_odoo = "%d0042" % (self.year - 1)

        this_year = self._invoice()
        last_year = self._invoice(invoice_date=fields.Date.from_string("%d-12-31" % (self.year - 1)))

        self.assertEqual(this_year.name, "%d0001" % self.year)
        self.assertEqual(last_year.name, "%d0043" % (self.year - 1), "Late invoices of the old year continue its series.")

    def test_credit_note_takes_the_next_invoice_number(self):
        self.journal.arcigy_number_before_odoo = "%d0007" % self.year
        invoice = self._invoice()

        credit_note = invoice._reverse_moves()
        credit_note.action_post()

        self.assertEqual(credit_note.move_type, "out_refund")
        self.assertEqual(credit_note.name, "%d0009" % self.year)

    def test_credit_notes_with_their_own_series(self):
        self.journal.write({"refund_sequence": True, "arcigy_number_before_odoo": "%d0007" % self.year})
        invoice = self._invoice()

        credit_note = invoice._reverse_moves()
        credit_note.action_post()

        self.assertEqual(credit_note.name, "D%d0001" % self.year)
        self.assertEqual(self._invoice().name, "%d0009" % self.year, "Credit notes do not use invoice numbers.")

    def test_other_journals_keep_odoo_numbers(self):
        self.journal.arcigy_number_before_odoo = "%d0007" % self.year
        other = self.env["account.journal"].create({"name": "Iný predaj", "code": "OTH", "type": "sale"})

        self.assertEqual(self._invoice(journal=other).name, "OTH/%d/00001" % self.year)
