"""Automatic monthly invoices for Arcigy clients, issued by Arcigy s. r. o. without anybody checking them.

The switch "Automatická mesačná faktúra" on the client card ("Arcigy klient" tab) makes Odoo issue the monthly fee
(MRR) by itself: on the 1st of every month from 7:00 (Europe/Bratislava) it makes the invoice for that month in
advance, exactly like the "Vystaviť faktúru" wizard does (product, taxes and fiscal position, client currency,
payment term, supply date = last day of the month, variable symbol = number), posts it and e-mails it to the billing
contact with the approved template. The Storage Box archive then stores the PDF on its own.

One invoice per client and month, whoever makes it (this cron, the wizard, by hand):
- every customer invoice with the monthly fee carries its month (``arcigy_monthly_period``); a unique index in the
  database allows one invoice per client and month that is neither cancelled nor fully credited;
- the cron only moves forward: it invoices the months after the last month that has any invoice (draft, posted or
  credited) and not before "Fakturovať automaticky od", so a credited month is never invoiced again; months missed
  while the cron did not run are caught up (at most MAX_CATCH_UP_MONTHS at once).

Each client and month is one transaction: the invoice, its PDF and the queued e-mail are made together or not at all,
so a failure leaves no draft and uses no number. The e-mail goes out right after the commit; when delivery fails the
invoice stays posted, the failure is reported and every following run (hourly) tries to deliver it again. Results and
errors go to the Discuss channel #financie; an error that does not change is reported once.

Only companies with ``arcigy_auto_invoicing`` take part: Arcigy s. r. o. (hooks.py switches it on).
"""
import logging

from dateutil.relativedelta import relativedelta
from markupsafe import Markup, escape

from odoo import api, fields, models, modules
from odoo.exceptions import UserError, ValidationError
from odoo.tools import email_normalize, format_date, formatLang

_logger = logging.getLogger(__name__)

ACCOUNTING_GROUPS = "account.group_account_invoice,account.group_account_readonly"
ISSUE_HOUR = 7
DEFAULT_TZ = "Europe/Bratislava"
REPORT_CHANNEL = "financie"
# More due months than this at once means a wrong "Fakturovať automaticky od", not a few missed runs.
MAX_CATCH_UP_MONTHS = 3
PENDING_STATES = ("ready", "process", "pending")


def month_text(date):
    return date.strftime("%m/%Y")


class ResCompany(models.Model):
    _inherit = "res.company"

    arcigy_auto_invoicing = fields.Boolean(
        string="Automatické mesačné faktúry klientom Arcigy",
        help="Klientom so zapnutou „Automatickou mesačnou faktúrou“ táto firma každý mesiac sama vystaví a pošle "
        "faktúru. Zapnuté len pre Arcigy s. r. o.",
    )

    @api.constrains("arcigy_auto_invoicing")
    def _check_arcigy_auto_invoicing(self):
        # The switch on the client card is not per company: two companies would both invoice the client.
        if self.search_count([("arcigy_auto_invoicing", "=", True)]) > 1:
            raise ValidationError("Automatické mesačné faktúry môže vystavovať len jedna firma (Arcigy s. r. o.).")


class AccountMoveLine(models.Model):
    _inherit = "account.move.line"

    arcigy_period_start = fields.Date(
        string="Fakturovaný mesiac",
        copy=False,
        help="Prvý deň mesiaca, za ktorý je tento mesačný poplatok Arcigy (vypĺňa sprievodca a automat).",
    )


class AccountMove(models.Model):
    _inherit = "account.move"

    arcigy_monthly_period = fields.Date(
        string="Mesačný poplatok za mesiac",
        compute="_compute_arcigy_monthly_period",
        store=True,
        index=True,
        help="Prvý deň mesiaca, za ktorý faktúra účtuje mesačný poplatok Arcigy. Klient má za mesiac len jednu faktúru.",
    )
    arcigy_auto_invoice = fields.Boolean(string="Automatická mesačná faktúra", readonly=True, copy=False)
    arcigy_auto_message_id = fields.Many2one("mail.message", string="E-mail automatickej faktúry", readonly=True, copy=False,
                                             ondelete="set null")
    arcigy_auto_send_state = fields.Selection(
        [("queued", "Čaká na odoslanie"), ("sent", "Odoslaná"), ("error", "E-mail sa neodoslal")],
        string="Odoslanie automatickej faktúry",
        readonly=True,
        copy=False,
        index="btree_not_null",
    )
    arcigy_auto_send_error = fields.Char(string="Chyba odoslania", readonly=True, copy=False)

    _arcigy_one_invoice_per_month = models.UniqueIndex(
        "(commercial_partner_id, company_id, arcigy_monthly_period) WHERE arcigy_monthly_period IS NOT NULL "
        "AND state != 'cancel' AND payment_state != 'reversed'",
        "Klient už má faktúru za tento mesiac. Za jeden mesiac dostane len jednu faktúru; opravu urobte dobropisom.",
    )

    @api.depends("move_type", "invoice_line_ids.product_id", "invoice_line_ids.arcigy_period_start",
                 "taxable_supply_date", "invoice_date", "date")
    def _compute_arcigy_monthly_period(self):
        product = self.env.ref("arcigy_client_crm.product_arcigy_monthly_fee", raise_if_not_found=False)
        for move in self:
            lines = move.invoice_line_ids.filtered(lambda line: product and line.product_id == product)
            if move.move_type != "out_invoice" or not lines:
                move.arcigy_monthly_period = False
                continue
            # Lines from the wizard know their month; an invoice typed by hand counts for its supply date's month.
            months = lines.mapped("arcigy_period_start")
            if all(months):
                day = min(months)
            else:
                day = move.taxable_supply_date or move.invoice_date or move.date
            move.arcigy_monthly_period = fields.Date.start_of(day, "month") if day else False

    # -- e-mail of an automatic invoice ----------------------------------------------------------------------

    def _arcigy_invoice_email_message(self):
        """The newest message that e-mails this invoice to its customer."""
        self.ensure_one()
        self.invalidate_recordset(["message_ids"])
        return self.message_ids.filtered(
            lambda message: message.message_type == "comment" and message.notification_ids.filtered(
                lambda n: n.notification_type == "email" and n.res_partner_id == self.partner_id)
        )[:1]

    def _arcigy_customer_notifications(self, messages):
        return messages.notification_ids.filtered(
            lambda n: n.notification_type == "email" and n.res_partner_id == self.partner_id)

    def _arcigy_auto_send_status(self):
        """("sent" | "queued" | "error", reason) of the e-mail to the customer."""
        self.ensure_one()
        # Sent by hand ("Poslať") after an automatic attempt failed: that counts too.
        if self._arcigy_customer_notifications(self.message_ids).filtered(lambda n: n.notification_status == "sent"):
            return "sent", False
        notifications = self._arcigy_customer_notifications(self.arcigy_auto_message_id)
        if not notifications:
            return "error", "E-mail s faktúrou nemá príjemcu."
        if notifications.filtered(lambda n: n.notification_status in PENDING_STATES):
            return "queued", False
        failed = notifications.filtered(lambda n: n.notification_status != "sent")
        failure_types = dict(self.env["mail.notification"]._fields["failure_type"]._description_selection(self.env))
        reasons = [
            n.failure_reason or n.sudo().mail_mail_id.failure_reason or failure_types.get(n.failure_type)
            or n.notification_status
            for n in failed
        ]
        return "error", "; ".join(reasons) or "neznáma chyba"

    def _arcigy_deliver_auto_invoices(self):
        """Send queued or failed e-mails of automatic invoices and report how it ended."""
        partners = self.env["res.partner"]
        for move in self:
            mails = self.env["mail.mail"].sudo().search([
                ("mail_message_id", "=", move.arcigy_auto_message_id.id),
                ("state", "in", ("outgoing", "exception")),
            ]) if move.arcigy_auto_message_id else self.env["mail.mail"]
            crash = False
            if mails and move._arcigy_auto_send_status()[0] != "sent":
                try:
                    with self.env.cr.savepoint():
                        mails.action_retry()
                        mails.send(raise_exception=False)
                except Exception as error:  # noqa: BLE001 - e.g. the SMTP session dropped; the mail stays queued
                    _logger.exception("Arcigy: e-mail of invoice %s failed", move.name)
                    crash = "%s: %s" % (type(error).__name__, error)
            self.env.invalidate_all()
            state, reason = move._arcigy_auto_send_status()
            if crash and state != "sent":
                state, reason = "error", crash
            client = move.commercial_partner_id
            if state == "sent":
                recovered = move.arcigy_auto_send_state == "error"
                move.write({"arcigy_auto_send_state": "sent", "arcigy_auto_send_error": False})
                partners._arcigy_report(
                    Markup("Automatická faktúra %s pre %s je %s odoslaná na %s.") % (
                        move._get_html_link(), client.name, "teraz" if recovered else "vystavená a",
                        move.partner_id.email_formatted),
                    client, move._arcigy_report_details())
            elif state == "error" and reason != move.arcigy_auto_send_error:
                move.write({"arcigy_auto_send_state": "error", "arcigy_auto_send_error": reason})
                move._message_log(body=escape("E-mail automatickej faktúry sa neodoslal: %s") % reason)
                partners._arcigy_report(
                    Markup("Faktúra %s pre %s je zaúčtovaná, ale e-mail sa neodoslal: %s. "
                           "Automat to skúsi znova o hodinu, alebo ju pošli ručne tlačidlom Poslať.") % (
                        move._get_html_link(), client.name, reason),
                    client)
            elif state == "error":
                move.arcigy_auto_send_state = "error"
            partners._arcigy_commit()

    def _arcigy_report_details(self):
        self.ensure_one()
        lang = self.env["res.partner"]._arcigy_report_lang()
        return Markup("Mesiac %s, %s, splatnosť %s.") % (
            month_text(self.arcigy_monthly_period),
            formatLang(self.with_context(lang=lang).env, self.amount_total, currency_obj=self.currency_id),
            format_date(self.env, self.invoice_date_due, lang_code=lang),
        )


class ResPartner(models.Model):
    _inherit = "res.partner"

    arcigy_auto_invoice = fields.Boolean(
        string="Automatická mesačná faktúra",
        tracking=True,
        copy=False,
        help="Každý mesiac 1. o 7:00 sa sama vystaví, zaúčtuje a pošle e-mailom faktúra za mesačný poplatok (MRR) "
        "za daný mesiac, rovnaká ako zo sprievodcu „Vystaviť faktúru“. Mesiace, ktoré už faktúru majú, preskočí. "
        "Výsledky a chyby hlási v kanáli #financie. Platí len pre Arcigy s. r. o.",
    )
    arcigy_auto_invoice_from = fields.Date(
        string="Fakturovať automaticky od",
        tracking=True,
        copy=False,
        help="Prvý mesiac, ktorý môže automat vyfakturovať. Pri zapnutí sa nastaví na mesiac po poslednom "
        "vyfakturovanom, najskôr na budúci mesiac. Skorší mesiac zadajte len vtedy, keď ho má automat dobehnúť.",
    )
    arcigy_auto_invoice_error = fields.Char(string="Chyba automatickej faktúry", readonly=True, copy=False)
    arcigy_last_invoiced_month = fields.Char(
        string="Mesačný poplatok vyfakturovaný za",
        compute="_compute_arcigy_last_invoiced_month",
        groups=ACCOUNTING_GROUPS,
    )

    @api.constrains("arcigy_auto_invoice", "is_company", "arcigy_client_key")
    def _check_arcigy_auto_invoice(self):
        for partner in self.filtered("arcigy_auto_invoice"):
            if not partner.is_company or not partner.arcigy_client_key:
                raise ValidationError("Automatickú mesačnú faktúru zapnete iba firme s kľúčom klienta.")

    @api.depends_context("company")
    def _compute_arcigy_last_invoiced_month(self):
        for partner in self:
            invoice = partner._arcigy_last_month_invoice()
            partner.arcigy_last_invoiced_month = (
                "%s (%s)" % (month_text(invoice.arcigy_monthly_period), invoice.name or invoice.display_name)
                if invoice else False
            )

    # -- which months are invoiced ---------------------------------------------------------------------------

    def _arcigy_monthly_invoice_domain(self):
        return [
            ("commercial_partner_id", "=", self.commercial_partner_id.id),
            ("company_id", "=", self.env.company.id),
            ("move_type", "=", "out_invoice"),
            ("state", "!=", "cancel"),
            ("arcigy_monthly_period", "!=", False),
        ]

    def _arcigy_month_invoice(self, day):
        """The invoice that already bills the month of ``day`` (the one the database lets exist only once)."""
        self.ensure_one()
        if not day:
            return self.env["account.move"]
        return self.env["account.move"].sudo().search(
            self._arcigy_monthly_invoice_domain() + [
                ("arcigy_monthly_period", "=", fields.Date.start_of(day, "month")),
                ("payment_state", "!=", "reversed"),
            ], limit=1)

    def _arcigy_last_month_invoice(self):
        """Invoice of the latest invoiced month, drafts and fully credited invoices included."""
        self.ensure_one()
        return self.env["account.move"].sudo().search(
            self._arcigy_monthly_invoice_domain(), order="arcigy_monthly_period desc, id desc", limit=1)

    def _arcigy_default_auto_invoice_from(self):
        self.ensure_one()
        next_month = fields.Date.start_of(self._arcigy_local_now().date(), "month") + relativedelta(months=1)
        last = self._arcigy_last_month_invoice().arcigy_monthly_period
        return max(next_month, last + relativedelta(months=1)) if last else next_month

    # -- the switch ------------------------------------------------------------------------------------------

    @api.model
    def _arcigy_normalize_auto_values(self, vals):
        if vals.get("arcigy_auto_invoice_from"):
            vals["arcigy_auto_invoice_from"] = fields.Date.start_of(
                fields.Date.to_date(vals["arcigy_auto_invoice_from"]), "month")
        if "arcigy_auto_invoice" in vals and not vals["arcigy_auto_invoice"]:
            # Off means off: switching it on later must not catch up the months in between.
            vals.update({"arcigy_auto_invoice_from": False, "arcigy_auto_invoice_error": False})

    @api.onchange("arcigy_auto_invoice")
    def _onchange_arcigy_auto_invoice(self):
        # Show the first month on the form before saving, so the owner sees what the switch will do.
        if self.arcigy_auto_invoice and not self.arcigy_auto_invoice_from and self._origin:
            self.arcigy_auto_invoice_from = self._origin._arcigy_default_auto_invoice_from()
        elif not self.arcigy_auto_invoice:
            self.arcigy_auto_invoice_from = False

    def _arcigy_fill_auto_invoice_from(self):
        for partner in self.filtered(lambda p: p.arcigy_auto_invoice and not p.arcigy_auto_invoice_from):
            partner.arcigy_auto_invoice_from = partner._arcigy_default_auto_invoice_from()

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._arcigy_normalize_auto_values(vals)
        partners = super().create(vals_list)
        if any(vals.get("arcigy_auto_invoice") for vals in vals_list):
            partners._arcigy_fill_auto_invoice_from()
        return partners

    def write(self, vals):
        if "arcigy_auto_invoice" in vals or "arcigy_auto_invoice_from" in vals:
            vals = dict(vals)
            self._arcigy_normalize_auto_values(vals)
        result = super().write(vals)
        if vals.get("arcigy_auto_invoice"):
            self._arcigy_fill_auto_invoice_from()
        return result

    # -- the cron --------------------------------------------------------------------------------------------

    @api.model
    def _cron_arcigy_monthly_invoices(self):
        for company in self.env["res.company"].sudo().search([("arcigy_auto_invoicing", "=", True)]):
            partners = self.sudo().with_company(company)
            # E-mails of earlier invoices first: their invoices exist, only the delivery is missing.
            partners.env["account.move"].search([
                ("company_id", "=", company.id),
                ("state", "=", "posted"),
                ("arcigy_auto_invoice", "=", True),
                ("arcigy_auto_send_state", "in", ("queued", "error")),
            ])._arcigy_deliver_auto_invoices()
            clients = partners.search([
                ("arcigy_auto_invoice", "=", True),
                ("is_company", "=", True),
                ("arcigy_client_key", "!=", False),
            ])
            for client in clients:
                client._arcigy_run_auto_invoice()

    def _arcigy_local_now(self):
        tz = self.env.company.partner_id.tz or DEFAULT_TZ
        return fields.Datetime.context_timestamp(self.with_context(tz=tz), fields.Datetime.now())

    def _arcigy_due_months(self, now):
        """Months to invoice now: from the later of "od" and the month after the last invoiced one up to this month
        (this month only from 7:00 on the 1st)."""
        self.ensure_one()
        current = fields.Date.start_of(now.date(), "month")
        if now.day == 1 and now.hour < ISSUE_HOUR:
            current -= relativedelta(months=1)
        start = fields.Date.start_of(self.arcigy_auto_invoice_from, "month")
        last = self._arcigy_last_month_invoice().arcigy_monthly_period
        if last:
            start = max(start, last + relativedelta(months=1))
        months = []
        while start <= current:
            months.append(start)
            start += relativedelta(months=1)
        return months

    def _arcigy_auto_invoice_problem(self):
        """Why no invoice can be made now, checked before anything is created."""
        if self.arcigy_mrr <= 0:
            return "MRR na karte klienta je 0."
        contact = self.browse(self.address_get(["invoice"])["invoice"])
        if not email_normalize(contact.email or ""):
            return "Fakturačný kontakt %s nemá platný e-mail." % contact.name
        return False

    def _arcigy_run_auto_invoice(self):
        self.ensure_one()
        if not self.arcigy_auto_invoice_from:
            self._arcigy_fill_auto_invoice_from()
            self._arcigy_commit()
        now = self._arcigy_local_now()
        months = self._arcigy_due_months(now)
        if not months:
            return
        if len(months) > MAX_CATCH_UP_MONTHS:
            self._arcigy_auto_invoice_failed(months[0], "naraz by vzniklo %d faktúr (%s – %s). Skontroluj „Fakturovať "
                                             "automaticky od“ na karte klienta." % (
                                                 len(months), month_text(months[0]), month_text(months[-1])))
            return
        for month in months:
            problem = self._arcigy_auto_invoice_problem()
            invoice = False
            if not problem:
                try:
                    with self.env.cr.savepoint():
                        invoice = self._arcigy_make_auto_invoice(month, now.date())
                except Exception as error:  # noqa: BLE001 - one client must never stop the others
                    _logger.exception("Arcigy: automatic invoice for %s, %s failed", self.name, month_text(month))
                    self.env.invalidate_all()
                    problem = error.args[0] if isinstance(error, UserError) else "%s: %s" % (type(error).__name__, error)
            if problem:
                self._arcigy_auto_invoice_failed(month, problem)
                return  # later months wait, invoices keep their order
            if self.arcigy_auto_invoice_error:
                self.arcigy_auto_invoice_error = False
            self._arcigy_commit()  # invoice, PDF and queued e-mail are final now
            invoice._arcigy_deliver_auto_invoices()

    def _arcigy_make_auto_invoice(self, month, today):
        """Posted invoice for ``month`` with its PDF and the e-mail queued, all in the current transaction."""
        wizard = self.env["arcigy.client.invoice.wizard"].create({
            "partner_id": self.id,
            "invoice_date": today,
            "separate_invoices": True,
            "include_setup": False,
            "include_monthly": True,
            "period_start": month,
            "period_end": fields.Date.end_of(month, "month"),
            "monthly_amount": self.arcigy_mrr,
            "monthly_supply_date": fields.Date.end_of(month, "month"),
        })
        invoice = wizard._create_invoices(
            # The salesperson decides the sender, as when the owner sends it by hand (never OdooBot).
            extra_values={"arcigy_auto_invoice": True, "invoice_user_id": self.user_id.id or False},
            automatic=True,
        )
        bank = invoice.partner_bank_id
        if not bank or not bank.allow_out_payment:
            raise UserError("Faktúra by nemala IBAN: firma nemá dôveryhodný bankový účet (Kontakty → Bankové účty).")
        invoice.action_post()
        # Sent in the salesperson's name, exactly as the owner's "Poslať" (Reply-To shows them, not OdooBot).
        sender = invoice.invoice_user_id
        if not sender.active or sender.share or not sender.has_group("account.group_account_invoice"):
            sender = self.env.ref("base.user_admin")
        self.env["account.move.send"].with_user(sender).with_context(
            mail_notify_force_send=False)._generate_and_send_invoices(invoice.with_user(sender), sending_methods=["email"])
        message = invoice._arcigy_invoice_email_message()
        if not message:
            raise UserError("E-mail s faktúrou sa nevytvoril.")
        invoice.write({"arcigy_auto_message_id": message.id, "arcigy_auto_send_state": "queued"})
        # Logged without notifying followers: the cron reports in #financie itself.
        self._message_log(body=Markup("Automatická mesačná faktúra za %s: %s (%s).") % (
            month_text(month), invoice._get_html_link(),
            formatLang(self.with_context(lang=self._arcigy_report_lang()).env, invoice.amount_total,
                       currency_obj=invoice.currency_id)))
        return invoice

    def _arcigy_auto_invoice_failed(self, month, problem):
        problem = "%s." % str(problem).strip().rstrip(".")
        text = "%s: %s" % (month_text(month), problem)
        if text == self.arcigy_auto_invoice_error:
            return  # already reported
        self.arcigy_auto_invoice_error = text
        self._message_log(body=escape("Automatická faktúra za %s sa nevystavila: %s") % (month_text(month), problem))
        self._arcigy_report(
            Markup("Automatická faktúra pre %s za %s sa nevystavila: %s Nič sa nezaúčtovalo ani neodoslalo; "
                   "automat to skúsi znova o hodinu.") % (self._get_html_link(), month_text(month), problem),
            self)
        self._arcigy_commit()

    # -- reporting -------------------------------------------------------------------------------------------

    @api.model
    def _arcigy_report_lang(self):
        lang = self.env.ref("base.user_admin", raise_if_not_found=False).lang
        return lang or self.env.lang

    @api.model
    def _arcigy_report(self, body, client, details=None):
        """Message in the Discuss channel #financie (from OdooBot); without the channel, a note on the client."""
        if details:
            body = Markup("%s %s") % (body, details)
        channel = self.env["discuss.channel"].sudo().search(
            [("name", "=", REPORT_CHANNEL), ("channel_type", "=", "channel")], limit=1)
        if channel:
            channel.message_post(body=body, author_id=self.env.ref("base.partner_root").id,
                                 message_type="comment", subtype_xmlid="mail.mt_comment")
        else:
            _logger.warning("Arcigy: channel #%s not found, report kept on %s: %s", REPORT_CHANNEL, client.name, body)
            client._message_log(body=body)

    @api.model
    def _arcigy_commit(self):
        if not modules.module.current_test:
            self.env["ir.cron"]._commit_progress(1)
