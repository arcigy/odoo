"""Invoice numbers as one unbroken number (20260003), continuing the series issued before Odoo.

Only a sales journal whose "sequence_override_regex" is PLAIN_NUMBER_REGEX numbers this way;
ops/arcigy-invoicing/setup_invoicing.py sets it on the Arcigy sales journal. Odoo 19 only finds the year
in a number when a non-digit follows it (FA/2026/00001), and the regex makes it read the year from
20260003, so the series restarts every year (20270001). In such a journal:

- a new series starts as YYYY0001 instead of FA/YYYY/00001 (credit notes with their own series as
  DYYYY0001);
- ``arcigy_number_before_odoo`` is the last number issued elsewhere (eFaktúra): the first Odoo invoice
  of that year takes the next one; later years start again at YYYY0001.
"""
from odoo import fields, models

# Odoo splits numbers with this regex: "seq" must be the only capturing group besides the named ones, and
# drafts without a number must match too, hence the optional prefix/year part.
PLAIN_NUMBER_REGEX = r"^(?:(?P<prefix1>\D*)(?P<year>(?:19|20|21)\d{2})(?P<prefix2>\D*))?(?P<seq>\d*)(?P<suffix>\D*)$"


class AccountJournal(models.Model):
    _inherit = "account.journal"

    arcigy_number_before_odoo = fields.Char(
        string="Posledné číslo faktúry pred Odoo",
        help="Posledné číslo faktúry vystavenej mimo Odoo (napr. v eFaktúre). Prvá faktúra z Odoo v tom roku dostane "
        "nasledujúce číslo. Platí len pre denník s číslami bez lomiek (20260001).",
        copy=False,
    )

    def _arcigy_plain_numbers(self):
        return self.type == "sale" and self.sequence_override_regex == PLAIN_NUMBER_REGEX


class AccountMove(models.Model):
    _inherit = "account.move"

    def _arcigy_in_invoice_series(self):
        if not self.journal_id._arcigy_plain_numbers():
            return False
        if self.move_type == "out_invoice":
            return True
        return self.move_type == "out_refund" and not self.journal_id.refund_sequence

    def _get_starting_sequence(self):
        starting = super()._get_starting_sequence()
        if not self.journal_id._arcigy_plain_numbers():
            return starting
        year = (self.date or self.invoice_date or fields.Date.context_today(self)).year
        if self.move_type in ("out_refund", "in_refund") and self.journal_id.refund_sequence:
            return "D%04d0000" % year
        return "%04d0000" % year

    def _get_last_sequence(self, relaxed=False, with_prefix=None):
        last = super()._get_last_sequence(relaxed=relaxed, with_prefix=with_prefix)
        if last or with_prefix is not None or not self._arcigy_in_invoice_series():
            return last
        seed = (self.journal_id.arcigy_number_before_odoo or "").strip()
        if not seed:
            return last
        if relaxed:
            # Only the format matters here: Odoo restarts the counter for the new year.
            return seed
        date = self.date or self.invoice_date
        return seed if date and seed.startswith("%04d" % date.year) else last

    def _get_mail_template(self):
        """Client invoices go out with the Arcigy text (data/mail_template_data.xml) instead of Odoo's."""
        template = super()._get_mail_template()
        if template == self.env.ref("account.email_template_edi_invoice", raise_if_not_found=False):
            # Until the module is upgraded after a deploy the record may not exist yet.
            return self.env.ref("arcigy_client_crm.mail_template_arcigy_invoice", raise_if_not_found=False) or template
        return template
