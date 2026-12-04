from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import format_datetime

from .invoice_archive import ACTIVITY_SUMMARY, ARCHIVED_MOVE_TYPES


class AccountMove(models.Model):
    _inherit = "account.move"

    arcigy_archive_ids = fields.One2many("arcigy.invoice.archive", "move_id", string="Storage Box", readonly=True)
    arcigy_archive_enabled = fields.Boolean(compute="_compute_arcigy_archive")
    arcigy_archive_state = fields.Selection(
        [("pending", "Čaká"), ("done", "Uložené"), ("error", "Chyba")],
        string="Stav na Storage Boxe",
        compute="_compute_arcigy_archive",
    )
    arcigy_archive_message = fields.Char(compute="_compute_arcigy_archive")

    def _arcigy_archived_document(self):
        return self.move_type in ARCHIVED_MOVE_TYPES and self.company_id.arcigy_invoice_archive

    @api.depends("arcigy_archive_ids.state", "move_type", "company_id", "state")
    def _compute_arcigy_archive(self):
        for move in self:
            enabled = bool(move._arcigy_archived_document())
            records = move.sudo().arcigy_archive_ids
            failed = records.filtered(lambda r: r.state == "error")[:1]
            waiting = records.filtered(lambda r: r.state == "pending")[:1]
            done = records.filtered(lambda r: r.state == "done")[:1]
            move.arcigy_archive_enabled = enabled
            if not enabled or move.state != "posted" and not records:
                move.arcigy_archive_state = False
                move.arcigy_archive_message = False
            elif failed:
                move.arcigy_archive_state = "error"
                move.arcigy_archive_message = _(
                    "PDF sa nepodarilo uložiť na Storage Box (pokus %(attempts)s, ďalší %(next)s): %(error)s",
                    attempts=failed.attempts,
                    next=format_datetime(move.env, failed.next_attempt, dt_format="d. M. HH:mm") if failed.next_attempt else "-",
                    error=failed.last_error,
                )
            elif waiting or move.state == "posted" and not done:
                move.arcigy_archive_state = "pending"
                move.arcigy_archive_message = _("PDF sa do pár minút uloží na Storage Box.")
            else:
                move.arcigy_archive_state = "done"
                move.arcigy_archive_message = _("PDF je na Storage Boxe: %s", done.remote_path)

    # -- posting -------------------------------------------------------------------------------------------

    def _post(self, soft=True):
        posted = super()._post(soft=soft)
        if any(move._arcigy_archived_document() for move in posted):
            self.env["arcigy.invoice.archive"]._trigger_cron()
        return posted

    # -- the PDF -------------------------------------------------------------------------------------------

    def _arcigy_official_pdf(self):
        """The invoice PDF that Odoo sends to the client (``invoice_pdf_report_id``), generated if missing.

        Generated exactly as the Send wizard does, so a later e-mail reuses this very file. Generating it
        here must not make the invoice look sent: ``is_move_sent`` keeps its value (see account.move.send).
        """
        self.ensure_one()
        # Read it from the database: resetting to draft detaches the PDF without refreshing this cached field.
        self.invalidate_recordset(["invoice_pdf_report_id", "invoice_pdf_report_file"])
        if self.invoice_pdf_report_id:
            return self.invoice_pdf_report_id
        self.env.cr.execute("SELECT id FROM account_move WHERE id = %s FOR UPDATE", [self.id])
        self.invalidate_recordset(["invoice_pdf_report_id", "invoice_pdf_report_file", "is_move_sent"])
        if self.invoice_pdf_report_id:
            return self.invoice_pdf_report_id
        was_sent = self.is_move_sent
        sender = self.env["account.move.send"].sudo()
        move = self.sudo()
        invoices_data = {move: sender._get_default_sending_settings(move, sending_methods=[])}
        sender._generate_invoice_documents(invoices_data)
        error = invoices_data[move].get("error")
        if error:
            raise UserError(_("PDF faktúry %(name)s sa nepodarilo vytvoriť: %(error)s", name=self.name,
                              error=sender._format_error_text(error)))
        if move.is_move_sent != was_sent:
            move.is_move_sent = was_sent
        self.invalidate_recordset(["invoice_pdf_report_id", "invoice_pdf_report_file"])
        if not self.invoice_pdf_report_id:
            raise UserError(_("PDF faktúry %s sa nepodarilo vytvoriť.", self.name))
        return self.invoice_pdf_report_id

    @api.depends("is_being_sent", "invoice_pdf_report_id", "is_move_sent", "company_id", "move_type")
    def _compute_highlight_send_button(self):
        # The archive may create the PDF before the invoice is sent; the button stays highlighted until it is.
        super()._compute_highlight_send_button()
        for move in self:
            if move._arcigy_archived_document():
                move.highlight_send_button = not move.is_being_sent and not move.is_move_sent

    # -- visible failure -----------------------------------------------------------------------------------

    def _arcigy_schedule_archive_activity(self, error):
        self.ensure_one()
        if self.activity_ids.filtered(lambda a: a.summary == ACTIVITY_SUMMARY):
            return
        user = self.invoice_user_id or self.env.ref("base.user_admin", raise_if_not_found=False) or self.env.user
        self.sudo().activity_schedule(
            "mail.mail_activity_data_todo",
            summary=ACTIVITY_SUMMARY,
            note=_("Odoo ho skúša uložiť znova samo. Posledná chyba: %s", error),
            user_id=user.id,
        )

    def _arcigy_close_archive_activity(self):
        activities = self.sudo().activity_ids.filtered(lambda a: a.summary == ACTIVITY_SUMMARY)
        if activities:
            activities.action_feedback(feedback=_("PDF je uložené na Storage Boxe."))

    def action_arcigy_archive_retry(self):
        self.ensure_one()
        return self.sudo().arcigy_archive_ids.filtered(lambda r: r.state in ("pending", "error")).action_retry_now()


class AccountMoveSend(models.AbstractModel):
    _inherit = "account.move.send"

    @api.model
    def _hook_if_success(self, moves_data, from_cron=False):
        # Odoo marks an invoice as sent only when sending creates its PDF. When the archive created the PDF
        # first, sending must still mark it.
        super()._hook_if_success(moves_data, from_cron=from_cron)
        for move in moves_data:
            if not move.is_move_sent and move._arcigy_archived_document():
                move.is_move_sent = True
