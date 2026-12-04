from unittest.mock import patch

from freezegun import freeze_time
from psycopg2 import IntegrityError

from odoo import Command, fields
from odoo.exceptions import UserError, ValidationError
from odoo.tests import new_test_user, tagged
from odoo.tools import mute_logger

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.arcigy_client_crm.models.account_move import PLAIN_NUMBER_REGEX
from odoo.addons.base.models.ir_mail_server import IrMail_Server
from odoo.addons.mail.tests.common import MailCommon

# 7:00 in Bratislava is 6:00 UTC in winter.
DEC_4 = "2026-12-04 10:00:00"
JAN_1_BEFORE_7 = "2027-01-01 05:30:00"
JAN_1_AFTER_7 = "2027-01-01 06:10:00"


@tagged("post_install", "-at_install")
class TestMonthlyInvoices(AccountTestInvoicingCommon, MailCommon):
    """Automatic monthly invoices: one per client and month, the same as from the wizard, nothing half-done."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        company = cls.env.company
        # A fresh database switches its first company on (hooks.py); here the test company is Arcigy.
        cls.env["res.company"].search([("id", "!=", company.id)]).arcigy_auto_invoicing = False
        # As in production, the company e-mail is the catchall (billing@arcigy.com), so no partner is the author.
        company.write({"arcigy_auto_invoicing": True, "email": company.catchall_email})
        company.partner_id.tz = "Europe/Bratislava"
        cls.journal = cls.company_data["default_journal_sale"]
        cls.journal.write({
            "sequence_override_regex": PLAIN_NUMBER_REGEX,
            "refund_sequence": False,
            "invoice_reference_model": "number",
            "arcigy_number_before_odoo": "20260002",
        })
        cls.env["res.partner.bank"].create({
            "acc_number": "SK3112000000198742637541", "partner_id": company.partner_id.id, "allow_out_payment": True,
        })
        cls.term = cls.env["account.payment.term"].create({
            "name": "14 dní", "line_ids": [Command.create({"value": "percent", "value_amount": 100, "nb_days": 14})],
        })
        cls.channel = cls.env["discuss.channel"].create({"name": "financie", "channel_type": "channel"})
        # As in production: the owner is the clients' salesperson and has no e-mail of his own.
        cls.owner = new_test_user(
            cls.env, login="arcigy_owner", name="Majiteľ Arcigy", email=False,
            groups="base.group_user,base.group_partner_manager,account.group_account_invoice",
            company_id=company.id, company_ids=[Command.set(company.ids)])
        cls.client = cls._make_client("Delfi test", "client_delfi_monthly_test", "ales@delfi.test")
        cls.monthly_product = cls.env.ref("arcigy_client_crm.product_arcigy_monthly_fee")

    @classmethod
    def _make_client(cls, name, key, email, mrr=200.0, currency=None):
        client = cls.env["res.partner"].create({
            "name": name,
            "is_company": True,
            "arcigy_client_key": key,
            "arcigy_mrr": mrr,
            "arcigy_mrr_currency_id": (currency or cls.env.company.currency_id).id,
            "property_payment_term_id": cls.term.id,
            "user_id": cls.owner.id,
        })
        cls.env["res.partner"].create(
            {"name": "%s účtáreň" % name, "parent_id": client.id, "type": "invoice", "email": email})
        return client

    # -- helpers ---------------------------------------------------------------------------------------------

    def _run(self, when):
        """One run of the scheduled action, as the scheduler runs it: as OdooBot."""
        with freeze_time(when), self.mock_mail_gateway(mail_unlink_sent=True):
            self.env["res.partner"].with_user(self.env.ref("base.user_root"))._cron_arcigy_monthly_invoices()
        self.env.invalidate_all()
        return list(self._mails)

    def _invoices(self, client=None):
        return self.env["account.move"].search([
            ("commercial_partner_id", "=", (client or self.client).id),
            ("move_type", "=", "out_invoice"),
        ], order="id")

    def _december_by_hand(self):
        """The owner's manual December invoice (as 20260004 in production)."""
        with freeze_time(DEC_4):
            action = self.client.with_user(self.owner).action_arcigy_create_invoice()
            wizard = self.env[action["res_model"]].with_user(self.owner).with_context(action["context"]).create(
                {"include_setup": False})
            invoice = self.env["account.move"].browse(wizard.action_create_invoice()["res_id"])
            invoice.action_post()
        return invoice

    def _switch_on(self, when=DEC_4, **values):
        with freeze_time(when):
            self.client.write({"arcigy_auto_invoice": True, **values})

    def _channel_texts(self):
        return [message.body for message in self.channel.message_ids]

    # -- tests -----------------------------------------------------------------------------------------------

    def test_december_by_hand_then_january_automatic_with_the_next_number(self):
        december = self._december_by_hand()
        self.assertEqual(december.name, "20260003")
        self._switch_on()
        self.assertEqual(self.client.arcigy_auto_invoice_from, fields.Date.to_date("2027-01-01"),
                         "December is invoiced, so the automat starts with January.")

        self.assertFalse(self._run(DEC_4), "December already has its invoice.")
        self.assertFalse(self._run(JAN_1_BEFORE_7), "Not before 7:00.")
        self.assertEqual(self._invoices(), december)

        mails = self._run(JAN_1_AFTER_7)
        january = self._invoices() - december
        self.assertEqual(len(january), 1)
        self.assertEqual(january.name, "20270001", "A new year starts again at 0001.")
        self.assertEqual(january.payment_reference, "20270001", "Variable symbol = number.")
        self.assertEqual(january.state, "posted")
        self.assertEqual(january.invoice_date, fields.Date.to_date("2027-01-01"))
        self.assertEqual(january.taxable_supply_date, fields.Date.to_date("2027-01-31"))
        self.assertEqual(january.invoice_date_due, fields.Date.to_date("2027-01-15"))
        self.assertEqual(january.amount_untaxed, 200.0)
        self.assertEqual(january.arcigy_monthly_period, fields.Date.to_date("2027-01-01"))
        self.assertIn("01.01.2027", january.invoice_line_ids.name.replace("/", "."))
        # The same invoice as the wizard makes.
        for field in ("partner_id", "currency_id", "fiscal_position_id", "invoice_payment_term_id", "partner_bank_id",
                      "invoice_user_id", "journal_id"):
            self.assertEqual(january[field], december[field], field)
        self.assertEqual(january.invoice_line_ids.product_id, self.monthly_product)
        self.assertEqual(january.invoice_line_ids.tax_ids, december.invoice_line_ids.tax_ids)

        to_client = [mail for mail in mails if "ales@delfi.test" in " ".join(mail["email_to"])]
        self.assertEqual(len(to_client), 1, "One e-mail to the billing contact.")
        self.assertEqual(to_client[0]["subject"], "Faktúra 20270001 – %s" % self.env.company.name)
        self.assertIn("variabilný symbol", to_client[0]["body"])
        self.assertTrue(any(name.endswith(".pdf") for name, *_rest in to_client[0]["attachments"]))
        self.assertIn(self.env.company.catchall_email, to_client[0]["email_from"], "The owner has no e-mail: from the company.")
        self.assertIn("Majiteľ Arcigy", to_client[0]["reply_to"], "Sent in the salesperson's name, as by hand.")
        self.assertNotIn("OdooBot", to_client[0]["reply_to"])
        self.assertIn("20270001", self.client.message_ids[0].body, "The client card notes the posted number.")
        self.assertIn("01/2027", self.client.message_ids[0].body)
        self.assertEqual(january.arcigy_auto_send_state, "sent")
        self.assertTrue(january.is_move_sent)
        self.assertTrue(january.invoice_pdf_report_id, "The PDF the archive stores is the one that was sent.")
        self.assertTrue(any("20270001" in text and "odoslaná" in text for text in self._channel_texts()))

        self.assertFalse(self._run("2027-01-01 08:10:00"), "Running again sends nothing.")
        self.assertFalse(self._run("2027-01-20 08:10:00"))
        self.assertEqual(self._invoices(), december | january)

    def test_missed_runs_are_caught_up_in_month_order(self):
        self._december_by_hand()
        self._switch_on()

        self._run("2027-03-02 09:00:00")

        invoices = self._invoices().filtered("arcigy_auto_invoice")
        self.assertEqual(invoices.mapped("name"), ["20270001", "20270002", "20270003"])
        self.assertEqual([month.month for month in invoices.mapped("arcigy_monthly_period")], [1, 2, 3])
        self.assertEqual(set(invoices.mapped("arcigy_auto_send_state")), {"sent"})
        self.assertFalse(self._run("2027-03-02 10:00:00"))

    def test_too_many_months_at_once_are_refused(self):
        self._switch_on(arcigy_auto_invoice_from="2026-06-01")

        self._run("2027-01-01 06:10:00")

        self.assertFalse(self._invoices(), "A wrong start month must not make eight invoices at once.")
        self.assertIn("naraz by vzniklo", self.client.arcigy_auto_invoice_error)

    def test_one_invoice_per_month_against_the_wizard_and_by_hand(self):
        self._december_by_hand()
        self._switch_on()
        self._run(JAN_1_AFTER_7)
        january = self._invoices().filtered("arcigy_auto_invoice")

        with freeze_time("2027-01-10 10:00:00"):
            action = self.client.action_arcigy_create_invoice()
            wizard = self.env[action["res_model"]].with_context(action["context"]).create({})
            self.assertFalse(wizard.include_monthly, "January is invoiced, the wizard does not offer it.")
            wizard.include_monthly = True
            with self.assertRaisesRegex(UserError, "01/2027 už je vyfakturovaný"):
                wizard.action_create_invoice()

            # Typed by hand with the monthly fee and a January supply date: the database refuses it.
            with self.assertRaises(IntegrityError), mute_logger("odoo.sql_db"), self.env.cr.savepoint():
                self.env["account.move"].create({
                    "move_type": "out_invoice",
                    "partner_id": self.client.id,
                    "invoice_date": "2027-01-10",
                    "taxable_supply_date": "2027-01-31",
                    "invoice_line_ids": [Command.create({"product_id": self.monthly_product.id, "price_unit": 200.0})],
                }).flush_recordset()

        # February invoiced by hand in advance: the automat skips it.
        with freeze_time("2027-01-20 10:00:00"):
            wizard = self.env["arcigy.client.invoice.wizard"].create({
                "partner_id": self.client.id, "include_setup": False, "include_monthly": True,
                "period_start": "2027-02-01", "period_end": "2027-02-28",
            })
            february = wizard._create_invoices()
            february.action_post()
        self._run("2027-02-01 06:10:00")
        self.assertEqual(self._invoices().filtered(lambda m: m.arcigy_monthly_period.month == 2), february)

        # A month credited in full is never invoiced again by the automat, but may be corrected by hand.
        with freeze_time("2027-02-05 10:00:00"):
            credit_note = january._reverse_moves([{"invoice_date": "2027-02-05"}], cancel=True)
        self.assertEqual(january.payment_state, "reversed")
        self.assertEqual(credit_note.state, "posted")
        self._run("2027-02-05 11:10:00")
        self.assertEqual(len(self._invoices().filtered(lambda m: m.arcigy_monthly_period.month == 1)), 1)
        with freeze_time("2027-02-05 12:00:00"):
            fixed = self.env["arcigy.client.invoice.wizard"].create({
                "partner_id": self.client.id, "include_setup": False, "include_monthly": True,
                "period_start": "2027-01-01", "period_end": "2027-01-31", "monthly_amount": 150.0,
            })._create_invoices()
        self.assertEqual(fixed.arcigy_monthly_period, fields.Date.to_date("2027-01-01"))

    def test_client_currency(self):
        czk = self.env.ref("base.CZK")
        czk.active = True
        self.env["res.currency.rate"].create({"currency_id": czk.id, "rate": 25.0, "name": "2026-01-01"})
        client = self._make_client("CZK klient", "client_czk_test", "uctarna@czk.test", mrr=5000.0, currency=czk)
        client.write({"arcigy_auto_invoice": True, "arcigy_auto_invoice_from": "2027-01-01"})

        self._run(JAN_1_AFTER_7)

        invoice = self._invoices(client)
        self.assertEqual(invoice.currency_id, czk)
        self.assertEqual(invoice.amount_untaxed, 5000.0)
        self.assertEqual(invoice.arcigy_auto_send_state, "sent")

    def test_client_without_email_gets_nothing_and_the_owner_hears_it_once(self):
        contact = self.client.child_ids.filtered(lambda child: child.type == "invoice")
        contact.email = False
        self._switch_on()

        self._run(JAN_1_AFTER_7)
        self._run("2027-01-01 07:10:00")

        self.assertFalse(self._invoices(), "No invoice and no draft without an e-mail address.")
        self.assertIn("nemá platný e-mail", self.client.arcigy_auto_invoice_error)
        errors = [text for text in self._channel_texts() if "sa nevystavila" in text]
        self.assertEqual(len(errors), 1, "The same problem is reported once, not every hour.")

        contact.email = "ales@delfi.test"
        self._run("2027-01-01 08:10:00")
        invoice = self._invoices()
        self.assertEqual(invoice.name, "20270001")
        self.assertEqual(invoice.arcigy_auto_send_state, "sent")
        self.assertFalse(self.client.arcigy_auto_invoice_error)

    def test_failure_in_the_middle_leaves_no_trace_and_uses_no_number(self):
        first = self._make_client("A klient", "client_a_test", "a@client.test")
        second = self._make_client("B klient", "client_b_test", "b@client.test")
        (first | second).write({"arcigy_auto_invoice": True, "arcigy_auto_invoice_from": "2027-01-01"})
        send_origin = type(self.env["account.move.send"])._generate_and_send_invoices

        def fail_for_first(model, moves, **kwargs):
            if moves.commercial_partner_id == first:
                raise UserError("PDF sa nepodarilo vytvoriť")
            return send_origin(model, moves, **kwargs)

        with patch.object(type(self.env["account.move.send"]), "_generate_and_send_invoices", autospec=True,
                          side_effect=fail_for_first):
            self._run(JAN_1_AFTER_7)

        self.assertFalse(self._invoices(first), "The posted invoice of the failed client is rolled back.")
        self.assertEqual(self._invoices(second).name, "20270001", "The failed client used no number.")
        self.assertIn("PDF sa nepodarilo vytvoriť", first.arcigy_auto_invoice_error)

        self._run("2027-01-01 07:10:00")
        self.assertEqual(self._invoices(first).name, "20270002", "The next run tries again.")
        self.assertEqual(len(self._invoices(second)), 1)

    def test_failed_e_mail_is_sent_by_the_next_run(self):
        self._december_by_hand()
        self._switch_on()

        with patch.object(IrMail_Server, "_connect__", side_effect=ConnectionRefusedError("Resend nedostupný")):
            self._run(JAN_1_AFTER_7)

        invoice = self._invoices().filtered("arcigy_auto_invoice")
        self.assertEqual(invoice.state, "posted", "The invoice stays; only the e-mail is missing.")
        self.assertEqual(invoice.arcigy_auto_send_state, "error")
        self.assertIn("Resend nedostupný", invoice.arcigy_auto_send_error)
        self.assertTrue(any("e-mail sa neodoslal" in text for text in self._channel_texts()))

        mails = self._run("2027-01-01 07:10:00")

        self.assertEqual(len(self._invoices().filtered("arcigy_auto_invoice")), 1, "No second invoice.")
        self.assertEqual(len([mail for mail in mails if "ales@delfi.test" in " ".join(mail["email_to"])]), 1)
        self.assertEqual(invoice.arcigy_auto_send_state, "sent")
        self.assertFalse(self._run("2027-01-01 08:10:00"), "Sent once, not again.")

    def test_switch_off_and_other_companies(self):
        self._switch_on()
        self.client.arcigy_auto_invoice = False
        self.assertFalse(self.client.arcigy_auto_invoice_from, "Off forgets the start month.")
        self._run(JAN_1_AFTER_7)
        self.assertFalse(self._invoices())

        self._switch_on(when="2027-01-01 08:00:00", arcigy_auto_invoice_from="2027-01-01")
        self.env.company.arcigy_auto_invoicing = False
        self._run("2027-01-01 08:10:00")
        self.assertFalse(self._invoices(), "Only Arcigy s. r. o. issues automatic invoices.")

        person = self.env["res.partner"].create({"name": "Osoba"})
        with self.assertRaises(ValidationError):
            person.arcigy_auto_invoice = True
