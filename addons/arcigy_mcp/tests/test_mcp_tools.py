import json

from odoo import fields
from odoo.tests import new_test_user, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.mail.tests.common import MailCommon


@tagged("post_install", "-at_install")
class TestMcpTools(AccountTestInvoicingCommon, MailCommon):
    """What Claude can do through the MCP tools, and what always waits for the owner's yes."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.owner = cls.env.ref("base.user_admin")
        cls.owner.write({"group_ids": [(4, cls.env.ref("arcigy_mcp.group_mcp_user").id),
                                       (4, cls.env.ref("account.group_account_invoice").id)],
                         "company_ids": [(4, cls.env.company.id)], "company_id": cls.env.company.id})
        cls.svc = cls.env["arcigy.mcp.service"].with_user(cls.owner)
        cls.partner = cls.env["res.partner"].create({"name": "Stolárstvo MCP test", "email": "info@stolar.test"})
        cls.client = cls.env["res.partner"].create({
            "name": "DELFI MCP test", "is_company": True, "arcigy_client_key": "client_delfi_mcp_test",
            "arcigy_mrr": 200.0, "email": "ales@delfi.test",
        })

    def call(self, name, **arguments):
        result = self.svc.call_tool(name, arguments)
        return json.loads(result["content"][0]["text"]), result["isError"]

    def confirm(self, code):
        result = self.svc.confirm(code)
        return json.loads(result["content"][0]["text"]), result["isError"]

    # reading
    def test_overview_lists_areas_and_model_fields_with_buttons(self):
        data, error = self.call("odoo_prehlad")
        self.assertFalse(error)
        areas = {area["oblast"]: area for area in data["oblasti"]}
        self.assertIn("Faktúry a účtovníctvo", areas)
        data, error = self.call("odoo_prehlad", model="res.partner")
        self.assertFalse(error)
        self.assertEqual(data["polia"]["name"]["typ"], "char")
        data, _error = self.call("odoo_prehlad", hladaj_model="partner")
        self.assertIn("res.partner", [m["model"] for m in data["modely"]])

    def test_search_count_and_read_with_history(self):
        data, error = self.call("odoo_hladaj", model="res.partner", domena=[["name", "ilike", "MCP test"]],
                                polia=["name", "email"])
        self.assertFalse(error)
        self.assertEqual({r["name"] for r in data["zaznamy"]}, {"Stolárstvo MCP test", "DELFI MCP test"})
        data, _ = self.call("odoo_hladaj", model="res.partner", domena=[["name", "ilike", "MCP test"]], len_pocet=True)
        self.assertEqual(data["pocet"], 2)
        self.partner.message_post(body="Volali sme, chcú demo.", subtype_xmlid="mail.mt_note")
        data, error = self.call("odoo_citaj", model="res.partner", ids=[self.partner.id], historia=5)
        self.assertFalse(error)
        self.assertIn("chcú demo", json.dumps(data["zaznamy"][0]["historia"], ensure_ascii=False))

    def test_group_totals(self):
        data, error = self.call("odoo_hladaj", model="res.partner", domena=[["name", "ilike", "MCP test"]],
                                zoskupit=["is_company"])
        self.assertFalse(error, data)
        self.assertEqual(sum(group["__count"] for group in data["skupiny"]), 2)

    def test_secrets_and_bank_numbers_are_never_returned(self):
        bank = self.env["res.partner.bank"].create({"acc_number": "SK3112000000198742637541", "partner_id": self.partner.id})
        data, error = self.call("odoo_citaj", model="res.partner.bank", ids=[bank.id], polia=["acc_number", "display_name"])
        self.assertFalse(error)
        text = json.dumps(data)
        self.assertNotIn("198742637541", text)
        self.assertNotIn("1200 0000 1987", text)
        data, error = self.call("odoo_hladaj", model="arcigy.mcp.token")
        self.assertTrue(error)
        data, error = self.call("odoo_hladaj", model="res.users.apikeys")
        self.assertTrue(error)
        self.env["ir.config_parameter"].sudo().set_param("arcigy_test.smtp_secret", "do-not-show")
        data, _ = self.call("odoo_hladaj", model="ir.config_parameter", domena=[["key", "=", "arcigy_test.smtp_secret"]],
                            polia=["key", "value"])
        self.assertNotIn("do-not-show", json.dumps(data))

    # ordinary changes
    def test_create_and_update_ordinary_records_directly(self):
        data, error = self.call("odoo_vytvor", model="res.partner", hodnoty={"name": "Nový kontakt MCP"})
        self.assertFalse(error, data)
        new_id = data["vytvorene"]["id"]
        data, error = self.call("odoo_uprav", model="res.partner", ids=[new_id], hodnoty={"phone": "+421900000000"})
        self.assertFalse(error, data)
        self.assertEqual(self.env["res.partner"].browse(new_id).phone, "+421900000000")
        log = self.env["arcigy.mcp.log"].search([("tool", "=", "odoo_uprav")], limit=1)
        self.assertEqual(log.status, "ok")
        self.assertEqual(log.user_id, self.owner)

    def test_internal_note_and_activity(self):
        data, error = self.call("odoo_poznamka", model="res.partner", id=self.partner.id, text="**Dôležité:** zavolať",
                                aktivita={"nazov": "Zavolať", "termin": "2027-01-05"})
        self.assertFalse(error, data)
        message = self.env["mail.message"].browse(data["poznamka_id"])
        self.assertTrue(message.subtype_id.internal)
        self.assertIn("<b>Dôležité:</b>", message.body)
        self.assertEqual(self.env["mail.activity"].browse(data["aktivita_id"]).date_deadline, fields.Date.to_date("2027-01-05"))

    def test_post_to_internal_channel(self):
        channel = self.env["discuss.channel"].create({"name": "financie-mcp", "channel_type": "channel"})
        channel.with_user(self.owner).add_members(partner_ids=self.owner.partner_id.ids)
        data, error = self.call("odoo_kanal", kanal="financie-mcp", text="Ahoj z Claude")
        self.assertFalse(error, data)
        data, _ = self.call("odoo_kanal", kanal="financie-mcp")
        self.assertIn("Ahoj z Claude", data["spravy"][0]["text"])

    # sensitive actions
    def test_archive_waits_for_confirmation_and_confirm_runs_it_once(self):
        data, error = self.call("odoo_uprav", model="res.partner", ids=[self.partner.id], hodnoty={"active": False})
        self.assertFalse(error)
        self.assertTrue(data["potrebne_potvrdenie"])
        self.assertTrue(self.partner.active, "Nothing changes before the owner says yes.")
        data, error = self.confirm(data["kod"])
        self.assertFalse(error, data)
        self.assertFalse(self.partner.active)
        again, error = self.confirm(self.env["arcigy.mcp.pending"].sudo().search([], limit=1).code)
        self.assertTrue(error, "A code works only once.")

    def test_delete_waits_for_confirmation(self):
        doomed = self.env["res.partner"].create({"name": "Na zmazanie MCP"})
        data, _ = self.call("odoo_akcia", model="res.partner", ids=[doomed.id], metoda="unlink")
        self.assertTrue(data["potrebne_potvrdenie"])
        self.assertTrue(doomed.exists())
        self.confirm(data["kod"])
        self.assertFalse(doomed.exists())

    def test_confirmation_code_belongs_to_its_user(self):
        data, _ = self.call("odoo_uprav", model="res.partner", ids=[self.partner.id], hodnoty={"active": False})
        other = new_test_user(self.env, "mcp_other", groups="base.group_user,base.group_partner_manager,arcigy_mcp.group_mcp_user")
        result = self.env["arcigy.mcp.service"].with_user(other).confirm(data["kod"])
        self.assertTrue(result["isError"])
        self.assertTrue(self.partner.active)

    def test_message_to_a_customer_waits_and_settings_wait(self):
        data, _ = self.call("odoo_akcia", model="res.partner", ids=[self.partner.id], metoda="message_post",
                            parametre={"body": "Dobrý deň", "partner_ids": [self.partner.id]})
        self.assertTrue(data["potrebne_potvrdenie"])
        data, _ = self.call("odoo_uprav", model="res.users", ids=[self.owner.id], hodnoty={"signature": "x"})
        self.assertTrue(data["potrebne_potvrdenie"])
        data, error = self.call("odoo_akcia", model="res.partner", ids=[self.partner.id], metoda="write",
                                parametre={"vals": {"name": "x"}})
        self.assertTrue(error)

    def test_any_write_that_would_email_outside_is_rolled_back_into_a_confirmation(self):
        """The guard, not a name list: an unconfirmed call that queues mail to an outsider changes nothing."""
        before = self.env["mail.mail"].search_count([])
        service = self.svc.with_context(arcigy_mcp_hold_mail=True)

        def handler(this, args, confirmed=False):
            this.env["mail.mail"].create({"email_to": "someone@outside.test", "subject": "Ponuka", "body_html": "x"}).send()
            this.env["res.partner"].browse(args["id"]).write({"comment": "zmenené"})
            return {}

        with self.assertRaises(Exception) as caught:
            service._run("test", handler, {"id": self.partner.id}, confirmed=False)
        self.assertEqual(type(caught.exception).__name__, "NeedsConfirmation")
        self.assertIn("someone@outside.test", caught.exception.preview)
        self.assertEqual(self.env["mail.mail"].search_count([]), before)
        self.assertFalse(self.partner.comment)

    # Arcigy invoices
    def test_invoice_flow_draft_then_post_and_send_only_after_yes(self):
        data, error = self.call("arcigy_faktura", akcia="navrh", klient_id=self.client.id, mesiac="2027-01")
        self.assertFalse(error, data)
        invoice = self.env["account.move"].browse(data["navrhy"][0]["faktura_id"])
        self.assertEqual(invoice.state, "draft")
        self.assertEqual(invoice.amount_untaxed, 200.0)

        data, error = self.call("arcigy_faktura", akcia="navrh", klient_id=self.client.id, mesiac="2027-01")
        self.assertTrue(error, "One invoice per client and month, also through MCP.")

        data, _ = self.call("odoo_akcia", model="account.move", ids=[invoice.id], metoda="action_post")
        self.assertTrue(data["potrebne_potvrdenie"])
        data, _ = self.call("arcigy_faktura", akcia="zauctuj", faktura_id=invoice.id)
        self.assertTrue(data["potrebne_potvrdenie"])
        self.assertEqual(invoice.state, "draft")
        self.confirm(data["kod"])
        self.assertEqual(invoice.state, "posted")
        self.assertNotEqual(invoice.name, "/")

        data, _ = self.call("arcigy_faktura", akcia="posli", faktura_id=invoice.id)
        self.assertTrue(data["potrebne_potvrdenie"])
        self.assertIn("ales@delfi.test", data["nahlad"])
        self.assertFalse(invoice.is_move_sent)
        with self.mock_mail_gateway(mail_unlink_sent=False):
            data, error = self.confirm(data["kod"])
        self.assertFalse(error, data)
        sent = [m for m in self._mails if "delfi.test" in " ".join(m["email_to"])]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["subject"], f"Faktúra {invoice.name} – {invoice.company_id.name}")

    def test_client_invoices_cannot_be_created_around_the_wizard(self):
        data, error = self.call("odoo_vytvor", model="account.move",
                                hodnoty={"move_type": "out_invoice", "partner_id": self.client.id})
        self.assertTrue(error)
        self.assertIn("arcigy_faktura", data["chyba"])

    def test_client_overview(self):
        data, error = self.call("arcigy_klient")
        self.assertFalse(error, data)
        self.assertIn("DELFI MCP test", [c["nazov"] for c in data["klienti"]])
        data, error = self.call("arcigy_klient", klient="DELFI MCP")
        self.assertFalse(error, data)
        self.assertEqual(data["arcigy_mrr"], 200.0)
