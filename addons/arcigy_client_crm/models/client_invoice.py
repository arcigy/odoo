"""One-off invoices for an Arcigy client from the amounts kept on the client card.

The client card ("Arcigy klient" tab) holds the monthly fee (MRR) and the agreed one-off fee.
"Vystaviť faktúru" opens a wizard that turns them into a draft customer invoice; everything
else (dates, terms, taxes, bank account, notes, PDF) is the standard Odoo invoice form.
"""
from collections import defaultdict

from odoo import Command, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import format_date, formatLang

ACCOUNTING_GROUPS = "account.group_account_invoice,account.group_account_readonly"


class ResPartner(models.Model):
    _inherit = "res.partner"

    arcigy_setup_fee = fields.Monetary(
        string="Jednorazový poplatok",
        currency_field="arcigy_mrr_currency_id",
        tracking=True,
        help="Dohodnutá cena za zavedenie aplikácie (implementácia). Fakturuje sa tlačidlom „Vystaviť faktúru“.",
    )
    arcigy_setup_fee_invoiced_before = fields.Monetary(
        string="Vyfakturované mimo Odoo",
        currency_field="arcigy_mrr_currency_id",
        tracking=True,
        help="Časť jednorazového poplatku vyfakturovaná pred Odoo (napr. záloha vystavená inde). "
        "Odpočíta sa od zostatku na fakturáciu.",
    )
    arcigy_setup_fee_invoiced = fields.Monetary(
        string="Jednorazový poplatok vyfakturovaný",
        currency_field="arcigy_mrr_currency_id",
        compute="_compute_arcigy_setup_fee_invoiced",
        groups=ACCOUNTING_GROUPS,
        help="Mimo Odoo + faktúry v Odoo (aj návrhy) mínus dobropisy, bez zrušených.",
    )
    arcigy_setup_fee_remaining = fields.Monetary(
        string="Jednorazový poplatok na fakturáciu",
        currency_field="arcigy_mrr_currency_id",
        compute="_compute_arcigy_setup_fee_invoiced",
        groups=ACCOUNTING_GROUPS,
    )

    @api.depends_context("company")
    @api.depends("arcigy_setup_fee", "arcigy_setup_fee_invoiced_before", "arcigy_mrr_currency_id")
    def _compute_arcigy_setup_fee_invoiced(self):
        product = self.env.ref("arcigy_client_crm.product_arcigy_setup_fee", raise_if_not_found=False)
        invoiced = defaultdict(float)
        commercial_ids = self.commercial_partner_id.ids
        if product and commercial_ids:
            lines = self.env["account.move.line"].search(
                [
                    ("product_id", "=", product.id),
                    ("move_id.commercial_partner_id", "in", commercial_ids),
                    ("move_id.company_id", "=", self.env.company.id),
                    ("move_id.move_type", "in", ("out_invoice", "out_refund")),
                    ("move_id.state", "!=", "cancel"),
                    ("display_type", "=", "product"),
                ]
            )
            for line in lines:
                partner = line.move_id.commercial_partner_id
                amount = line.currency_id._convert(
                    line.price_subtotal,
                    partner.arcigy_mrr_currency_id or line.company_currency_id,
                    line.company_id,
                    line.move_id.invoice_date or fields.Date.context_today(self),
                )
                invoiced[partner.id] += -amount if line.move_id.move_type == "out_refund" else amount
        for partner in self:
            done = partner.arcigy_setup_fee_invoiced_before + invoiced[partner.commercial_partner_id.id]
            partner.arcigy_setup_fee_invoiced = done
            partner.arcigy_setup_fee_remaining = max(partner.arcigy_setup_fee - done, 0.0)

    def action_arcigy_create_invoice(self):
        self.ensure_one()
        if not self.is_company or not self.arcigy_client_key:
            raise UserError("Faktúru z CRM vystavíte iba firme s kľúčom klienta (karta „Arcigy klient“).")
        return {
            "type": "ir.actions.act_window",
            "name": "Vystaviť faktúru",
            "res_model": "arcigy.client.invoice.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_partner_id": self.id},
        }


class ArcigyClientInvoiceWizard(models.TransientModel):
    _name = "arcigy.client.invoice.wizard"
    _description = "Vystavenie faktúry klientovi Arcigy"

    partner_id = fields.Many2one("res.partner", string="Klient", required=True, readonly=True)
    currency_id = fields.Many2one(
        "res.currency", string="Mena", required=True,
        compute="_compute_defaults", store=True, readonly=False, precompute=True,
    )
    invoice_date = fields.Date(string="Dátum vystavenia", required=True, default=fields.Date.context_today)
    separate_invoices = fields.Boolean(
        string="Každý poplatok na samostatnú faktúru", default=True,
        help="Mesačný a jednorazový poplatok dostanú vlastnú faktúru, každú so svojím dátumom dodania. "
        "Pri jednej spoločnej faktúre platí dátum dodania mesačného poplatku.",
    )

    include_monthly = fields.Boolean(
        string="Mesačný poplatok", compute="_compute_defaults", store=True, readonly=False, precompute=True
    )
    period_start = fields.Date(
        string="Obdobie od", compute="_compute_defaults", store=True, readonly=False, precompute=True
    )
    period_end = fields.Date(
        string="Obdobie do", compute="_compute_defaults", store=True, readonly=False, precompute=True
    )
    monthly_amount = fields.Monetary(
        string="Suma za obdobie", compute="_compute_defaults", store=True, readonly=False, precompute=True,
        help="Predvyplnené z MRR na karte klienta.",
    )
    monthly_supply_date = fields.Date(
        string="Dátum dodania mesačného poplatku", compute="_compute_monthly_supply_date", store=True, readonly=False,
        precompute=True, help="Predvolene posledný deň obdobia.",
    )

    include_setup = fields.Boolean(
        string="Jednorazový poplatok", compute="_compute_defaults", store=True, readonly=False, precompute=True
    )
    setup_amount = fields.Monetary(
        string="Suma jednorazového poplatku", compute="_compute_defaults", store=True, readonly=False,
        precompute=True, help="Predvyplnený zostatok: dohodnutý poplatok mínus to, čo už bolo vyfakturované.",
    )
    setup_supply_date = fields.Date(
        string="Dátum dodania jednorazového poplatku", compute="_compute_setup_supply_date", store=True, readonly=False,
        precompute=True, help="Predvolene dátum vystavenia.",
    )
    setup_fee = fields.Monetary(related="partner_id.arcigy_setup_fee", string="Dohodnutý jednorazový poplatok")
    setup_fee_invoiced = fields.Monetary(
        related="partner_id.arcigy_setup_fee_invoiced", string="Už vyfakturované"
    )

    @api.depends("partner_id")
    def _compute_defaults(self):
        today = fields.Date.context_today(self)
        for wizard in self:
            partner = wizard.partner_id
            wizard.currency_id = partner.arcigy_mrr_currency_id or self.env.company.currency_id
            wizard.period_start = fields.Date.start_of(today, "month")
            wizard.period_end = fields.Date.end_of(today, "month")
            wizard.monthly_amount = partner.arcigy_mrr
            # A month that already has its invoice (by hand or automatic) is not offered again.
            wizard.include_monthly = bool(partner.arcigy_mrr) and not (
                partner and partner._arcigy_month_invoice(wizard.period_start)
            )
            # Not stored and not tied to invoice lines: re-read it, an invoice may have been made
            # earlier in this transaction (several wizards in a row must not invoice the fee twice).
            partner.invalidate_recordset(["arcigy_setup_fee_invoiced", "arcigy_setup_fee_remaining"])
            remaining = partner.arcigy_setup_fee_remaining if partner else 0.0
            wizard.setup_amount = remaining
            wizard.include_setup = bool(remaining)

    @api.depends("period_end")
    def _compute_monthly_supply_date(self):
        for wizard in self:
            wizard.monthly_supply_date = wizard.period_end

    @api.depends("invoice_date")
    def _compute_setup_supply_date(self):
        for wizard in self:
            wizard.setup_supply_date = wizard.invoice_date

    def _date_text(self, value):
        return format_date(self.env, value, lang_code=self.partner_id.lang or self.env.lang)

    def _monthly_line_name(self, product):
        lang = self.partner_id.lang or self.env.lang
        period = "%s – %s" % (self._date_text(self.period_start), self._date_text(self.period_end))
        return "%s\nObdobie: %s" % (product.with_context(lang=lang).name, period)

    def _setup_line_name(self, product):
        lang = self.partner_id.lang or self.env.lang
        name = product.with_context(lang=lang).name
        fee = self.setup_fee
        if fee and self.currency_id.compare_amounts(self.setup_amount, fee) < 0:
            done = self.setup_fee_invoiced
            lang_env = self.with_context(lang=lang).env  # amounts written as the client reads them
            name += "\nDoplatok: dohodnutá cena %s, predtým vyfakturované %s" % (
                formatLang(lang_env, fee, currency_obj=self.currency_id),
                formatLang(lang_env, done, currency_obj=self.currency_id),
            )
        return name

    def _check_values(self):
        if not (self.include_monthly or self.include_setup):
            raise UserError("Vyberte aspoň jednu položku: mesačný poplatok alebo jednorazový poplatok.")
        if self.include_monthly:
            if not (self.period_start and self.period_end) or self.period_end < self.period_start:
                raise UserError("Obdobie mesačného poplatku musí mať začiatok aj koniec a koniec nesmie byť pred začiatkom.")
            if self.monthly_amount <= 0:
                raise UserError("Suma mesačného poplatku musí byť kladná. Doplňte MRR na karte klienta alebo sumu tu.")
            done = self.partner_id._arcigy_month_invoice(self.period_start)
            if done:
                raise UserError(
                    "Mesačný poplatok za %s už je vyfakturovaný (%s). Klient dostane za jeden mesiac len jednu faktúru; "
                    "opravu urobte dobropisom k tejto faktúre."
                    % (fields.Date.start_of(self.period_start, "month").strftime("%m/%Y"), done[0].display_name)
                )
        if self.include_setup and self.setup_amount <= 0:
            raise UserError("Suma jednorazového poplatku musí byť kladná.")

    def _setup_line(self):
        product = self.env.ref("arcigy_client_crm.product_arcigy_setup_fee")
        return Command.create({
            "product_id": product.id,
            "name": self._setup_line_name(product),
            "quantity": 1,
            "price_unit": self.setup_amount,
        })

    def _monthly_line(self):
        product = self.env.ref("arcigy_client_crm.product_arcigy_monthly_fee")
        return Command.create({
            "product_id": product.id,
            "name": self._monthly_line_name(product),
            "quantity": 1,
            "price_unit": self.monthly_amount,
            # The invoiced month: one invoice per client and month (models/monthly_invoice.py).
            "arcigy_period_start": fields.Date.start_of(self.period_start, "month"),
        })

    def _prepare_invoices(self):
        """One (lines, taxable supply date) pair per invoice to create."""
        setup = [(self._setup_line(), self.setup_supply_date)] if self.include_setup else []
        monthly = [(self._monthly_line(), self.monthly_supply_date)] if self.include_monthly else []
        if self.separate_invoices:
            return [([line], supply_date) for line, supply_date in setup + monthly]
        # One invoice: the monthly fee's supply date wins, it is the later and recurring one.
        items = setup + monthly
        return [([line for line, _date in items], items[-1][1])]

    def _create_invoices(self, extra_values=None, automatic=False):
        """Draft invoices from the wizard values; the automatic monthly invoice uses this too."""
        self.ensure_one()
        self._check_values()
        partner = self.partner_id
        invoice_partner = self.env["res.partner"].browse(partner.address_get(["invoice"])["invoice"])
        invoices = self.env["account.move"].create([
            {
                "move_type": "out_invoice",
                "partner_id": invoice_partner.id,
                "invoice_date": self.invoice_date,
                "taxable_supply_date": supply_date or self.invoice_date,
                "currency_id": self.currency_id.id,
                "invoice_line_ids": lines,
                **(extra_values or {}),
            }
            for lines, supply_date in self._prepare_invoices()
        ])
        if not automatic:  # the automatic invoice logs itself once it is posted and has its number
            summary = ", ".join(
                "%s (%s)" % (invoice.display_name, formatLang(self.env, invoice.amount_total, currency_obj=invoice.currency_id))
                for invoice in invoices
            )
            partner.message_post(body="Vytvorené návrhy faktúr: %s." % summary, subtype_xmlid="mail.mt_note")
        return invoices

    def action_create_invoice(self):
        self.ensure_one()
        invoices = self._create_invoices()
        form_view = self.env.ref("account.view_move_form").id
        if len(invoices) == 1:
            return {
                "type": "ir.actions.act_window",
                "res_model": "account.move",
                "res_id": invoices.id,
                "view_mode": "form",
                "views": [(form_view, "form")],
                "target": "current",
            }
        return {
            "type": "ir.actions.act_window",
            "name": "Návrhy faktúr",
            "res_model": "account.move",
            "domain": [("id", "in", invoices.ids)],
            "view_mode": "list,form",
            "views": [(self.env.ref("account.view_out_invoice_tree").id, "list"), (form_view, "form")],
            "context": {"default_move_type": "out_invoice"},
            "target": "current",
        }
