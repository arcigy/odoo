"""PDF copies of posted customer invoices and credit notes on the Storage Box.

One record = one PDF of one invoice that has to be (or was) stored. The PDF is the invoice's official
document (``invoice_pdf_report_id``), the same file Odoo attaches when the invoice is sent, so the archive
and the e-mail to the client carry identical bytes.

- Posting an invoice only wakes the cron up; rendering and uploading happen later in the cron, so a slow or
  unreachable Storage Box never blocks or breaks posting.
- Files are named ``<year>/<number>.pdf``. When an invoice is reset to draft and posted again, Odoo makes a
  new PDF. If the client never got the previous PDF, the new one replaces it under the same name, so the
  archive holds only what was really issued. If the client got it (it is attached to an e-mail sent from the
  invoice, or the invoice was marked sent some other way), it stays untouched and the new PDF is stored as
  ``<number>_v2.pdf``. A file the archive did not write is never overwritten.
- Failures stay visible: the record and the invoice show the error, the cron retries with growing pauses and
  after three failed attempts the invoice gets a to-do activity that closes itself once the upload succeeds.
"""
import hashlib
import logging
import re
from datetime import timedelta

from odoo import _, api, fields, models, modules
from odoo.exceptions import UserError

from .storage import RemoteFileExists, SftpStorage, StorageError, config_from_env

_logger = logging.getLogger(__name__)

ARCHIVED_MOVE_TYPES = ("out_invoice", "out_refund")
# Minutes to wait before the next attempt, by number of failed attempts so far (the last one repeats).
RETRY_MINUTES = (5, 15, 60, 360)
ACTIVITY_AFTER_ATTEMPTS = 3
ACTIVITY_SUMMARY = "PDF faktúry nie je na Storage Boxe"
MAX_VERSION = 99


def remote_file_name(number, version):
    base = re.sub(r"[^0-9A-Za-z._-]+", "-", number).strip("-.") or "faktura"
    return "%s.pdf" % base if version <= 1 else "%s_v%d.pdf" % (base, version)


class ArcigyInvoiceArchive(models.Model):
    _name = "arcigy.invoice.archive"
    _description = "PDF faktúry na Storage Boxe"
    _order = "id desc"
    _rec_name = "move_name"

    move_id = fields.Many2one("account.move", string="Faktúra", ondelete="set null", index=True, readonly=True)
    move_name = fields.Char(string="Číslo", required=True, readonly=True)
    move_type = fields.Selection(
        [("out_invoice", "Faktúra"), ("out_refund", "Dobropis")], string="Druh", required=True, readonly=True
    )
    partner_name = fields.Char(string="Odberateľ", readonly=True)
    company_id = fields.Many2one("res.company", string="Firma", required=True, readonly=True, index=True)
    attachment_id = fields.Many2one("ir.attachment", string="PDF v Odoo", ondelete="set null", readonly=True)
    sha256 = fields.Char(string="SHA-256", readonly=True)
    size = fields.Integer(string="Veľkosť (B)", readonly=True)
    version = fields.Integer(string="Verzia", readonly=True)
    remote_path = fields.Char(string="Súbor na Storage Boxe", readonly=True)
    state = fields.Selection(
        [("pending", "Čaká"), ("done", "Uložené"), ("error", "Chyba"), ("skipped", "Netreba"), ("replaced", "Nahradené")],
        string="Stav",
        default="pending",
        required=True,
        index=True,
        readonly=True,
    )
    attempts = fields.Integer(string="Pokusy", readonly=True)
    last_error = fields.Text(string="Posledná chyba", readonly=True)
    next_attempt = fields.Datetime(string="Ďalší pokus", readonly=True, index=True)
    uploaded_at = fields.Datetime(string="Uložené", readonly=True)
    note = fields.Char(string="Poznámka", readonly=True)

    # -- storage -------------------------------------------------------------------------------------------

    @api.model
    def _arcigy_storage(self):
        """A context manager giving a connected storage (tests replace this method)."""
        return SftpStorage(config_from_env())

    # -- cron ----------------------------------------------------------------------------------------------

    @api.model
    def _cron_archive_invoices(self, limit=50):
        self._queue_new_pdfs(limit)
        self._upload_due(limit)

    @api.model
    def _commit_step(self):
        if not modules.module.current_test:
            self.env["ir.cron"]._commit_progress(1)

    @api.model
    def _trigger_cron(self):
        cron = self.env.ref("arcigy_invoice_archive.cron_archive_invoices", raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    @api.model
    def _queue_new_pdfs(self, limit):
        """Create a pending record for every posted invoice whose current PDF is not archived yet.

        An invoice without an official PDF counts too (its PDF is generated when the record is processed),
        unless a record is already waiting for it.
        """
        self.env.flush_all()
        self.env.cr.execute(
            """
            SELECT m.id
              FROM account_move m
              JOIN res_company c ON c.id = m.company_id AND c.arcigy_invoice_archive
              LEFT JOIN LATERAL (
                    SELECT a.id FROM ir_attachment a
                     WHERE a.res_model = 'account.move' AND a.res_id = m.id
                       AND a.res_field = 'invoice_pdf_report_file'
                  ORDER BY a.id DESC LIMIT 1
              ) pdf ON TRUE
             WHERE m.state = 'posted'
               AND m.move_type IN %s
               AND NOT EXISTS (
                    SELECT 1 FROM arcigy_invoice_archive r
                     WHERE r.move_id = m.id
                       AND (r.state IN ('pending', 'error') OR r.attachment_id = pdf.id)
               )
          ORDER BY m.id
             LIMIT %s
            """,
            [ARCHIVED_MOVE_TYPES, limit],
        )
        moves = self.env["account.move"].browse([row[0] for row in self.env.cr.fetchall()])
        for move in moves:
            self.sudo().create(
                {
                    "move_id": move.id,
                    "move_name": move.name,
                    "move_type": move.move_type,
                    "partner_name": move.commercial_partner_id.display_name,
                    "company_id": move.company_id.id,
                    "next_attempt": fields.Datetime.now(),
                }
            )
        if moves:
            self._commit_step()
        return moves

    @api.model
    def _upload_due(self, limit):
        due = self.sudo().search(
            [("state", "in", ("pending", "error")), ("next_attempt", "<=", fields.Datetime.now())],
            order="id",
            limit=limit,
        )
        storage = None
        connection_error = None
        try:
            for record in due:
                # The PDF is generated and kept in its own step, so a failed upload does not throw it away.
                try:
                    with self.env.cr.savepoint():
                        ready = record._prepare_pdf()
                except Exception as error:  # noqa: BLE001 - recorded on the record and retried
                    record._record_failure(error)
                    continue
                if not ready:
                    self._commit_step()
                    continue
                try:
                    if connection_error is not None:
                        raise connection_error
                    if storage is None:
                        connected = record._arcigy_storage()
                        connected.__enter__()
                        storage = connected
                    with self.env.cr.savepoint():
                        record._upload(storage)
                except Exception as error:  # noqa: BLE001 - recorded on the record and retried
                    if storage is None and isinstance(error, StorageError):
                        # No connection: every remaining record fails the same way without another attempt.
                        connection_error = error
                    record._record_failure(error)
                    continue
                self._commit_step()
        finally:
            if storage is not None:
                storage.__exit__(None, None, None)
        return due

    def _record_failure(self, error):
        if not isinstance(error, (StorageError, UserError)):
            _logger.exception("Archiving invoice %s on the Storage Box failed", self.move_name, exc_info=error)
        self.env.invalidate_all()
        self._mark_failed(error)
        self._commit_step()

    # -- one record ----------------------------------------------------------------------------------------

    def _prepare_pdf(self):
        """Attach the invoice's official PDF to the record; False when nothing has to be stored."""
        self.ensure_one()
        move = self.move_id
        if self.attachment_id:
            return True
        if not move or move.state != "posted":
            self.write({"state": "skipped", "note": "Faktúra už nie je zaúčtovaná, PDF sa neukladá.", "next_attempt": False})
            return False
        pdf = move._arcigy_official_pdf()
        content = pdf.raw or b""
        if not content:
            raise UserError(_("Faktúra %s nemá PDF.", move.name))
        digest = hashlib.sha256(content).hexdigest()
        values = {"attachment_id": pdf.id, "sha256": digest, "size": len(content), "move_name": move.name}
        same = self.search(
            [("move_id", "=", move.id), ("sha256", "=", digest), ("state", "=", "done"), ("id", "!=", self.id)], limit=1
        )
        if same:
            values.update(
                {
                    "state": "done",
                    "remote_path": same.remote_path,
                    "version": same.version,
                    "uploaded_at": same.uploaded_at,
                    "next_attempt": False,
                    "note": "Rovnaké PDF už je uložené.",
                }
            )
            self.write(values)
            return False
        self.write(values)
        return True

    def _year(self):
        move = self.move_id
        date = (move and (move.invoice_date or move.date)) or fields.Date.context_today(self)
        return date.year

    def _next_version(self):
        others = self.search([("move_id", "=", self.move_id.id), ("id", "!=", self.id), ("remote_path", "!=", False)])
        return max(others.mapped("version") or [0]) + 1

    def _given_to_client(self):
        """Whether the client may have this PDF, so it must stay in the archive as it is."""
        self.ensure_one()
        move = self.move_id
        attachments = self.env["mail.message"].sudo().search(
            [("model", "=", "account.move"), ("res_id", "=", move.id), ("attachment_ids", "!=", False)]
        ).attachment_ids
        sent = {hashlib.sha256(a.raw or b"").hexdigest() for a in attachments if a.mimetype == "application/pdf"}
        if self.sha256 in sent:
            return True
        archived = set(self.search([("move_id", "=", move.id)]).mapped("sha256"))
        # Marked sent without any archived PDF in an e-mail (printed, downloaded, sent by post): which
        # version the client has is unknown, so none is replaced.
        return bool(move.is_move_sent and not sent & archived)

    def _unsent_previous(self):
        """The stored PDF of the same invoice that the client never got, which this record replaces."""
        previous = self.search(
            [("move_id", "=", self.move_id.id), ("id", "!=", self.id), ("state", "=", "done"), ("remote_path", "!=", False)],
            order="version desc, id desc",
            limit=1,
        )
        if not previous or not previous.version or previous._given_to_client():
            return self.browse()
        return previous

    def _upload(self, storage):
        self.ensure_one()
        content = self.attachment_id.raw
        if not content or hashlib.sha256(content).hexdigest() != self.sha256:
            raise UserError(_("PDF faktúry %s sa v Odoo zmenilo alebo zmizlo.", self.move_name))
        if not self.version:
            previous = self._unsent_previous()
            path = previous and "%d/%s" % (self._year(), remote_file_name(self.move_name, previous.version))
            if previous and storage.location(path) == previous.remote_path:
                existing = storage.read(path)
                # Already swapped by an attempt that failed afterwards: the file holds this PDF.
                if existing is None or hashlib.sha256(existing).hexdigest() != self.sha256:
                    storage.replace(path, content, previous.sha256)
                previous.write({"state": "replaced", "note": "Klient túto verziu nedostal, nahradila ju opravená."})
                self._mark_done(storage.location(path), previous.version, "Nahradilo PDF, ktoré klient nedostal.")
                return
        version = self.version or self._next_version()
        note = False
        while True:
            path = "%d/%s" % (self._year(), remote_file_name(self.move_name, version))
            try:
                storage.put_new(path, content)
                break
            except RemoteFileExists:
                existing = storage.read(path)
                if existing is not None and hashlib.sha256(existing).hexdigest() == self.sha256:
                    note = "Súbor už bol uložený skôr."
                    break
                if version >= MAX_VERSION:
                    raise
                note = "Súbor %s už existoval s iným obsahom, nechal som ho tak." % path
                version += 1
        self._mark_done(storage.location(path), version, note)

    def _mark_done(self, path, version, note):
        self.write(
            {
                "state": "done",
                "version": version,
                "remote_path": path,
                "uploaded_at": fields.Datetime.now(),
                "next_attempt": False,
                "last_error": False,
                "note": note,
            }
        )
        move = self.move_id
        move._message_log(body=_("PDF uložené na Storage Box: %s", path))
        move._arcigy_close_archive_activity()

    def _mark_failed(self, error):
        self.ensure_one()
        attempts = self.attempts + 1
        wait = RETRY_MINUTES[min(attempts, len(RETRY_MINUTES)) - 1]
        message = str(error) or type(error).__name__
        self.write(
            {
                "state": "error",
                "attempts": attempts,
                "last_error": message,
                "next_attempt": fields.Datetime.now() + timedelta(minutes=wait),
            }
        )
        move = self.move_id
        if move and attempts == 1:
            move._message_log(body=_("PDF sa nepodarilo uložiť na Storage Box, skúsim znova o %(minutes)s min: %(error)s",
                                     minutes=wait, error=message))
        if move and attempts == ACTIVITY_AFTER_ATTEMPTS:
            move._arcigy_schedule_archive_activity(message)

    # -- UI ------------------------------------------------------------------------------------------------

    def action_retry_now(self):
        open_records = self.filtered(lambda r: r.state in ("pending", "error"))
        open_records.sudo().write({"next_attempt": fields.Datetime.now()})
        self._trigger_cron()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "type": "info",
                "message": _("Uloženie na Storage Box sa spustí do minúty."),
                "next": {"type": "ir.actions.act_window_close"},
            },
        }
