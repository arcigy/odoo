"""Invoice e-mails to clients: the PDF is attached, there is no button to the Odoo portal.

The standard header adds "View invoice" with a portal link (and a sign-up token) on the Odoo server's
technical address; clients should not be invited to the portal, so the header is switched off.
"""
from odoo import api, models


class AccountMoveSend(models.AbstractModel):
    _inherit = "account.move.send"

    @api.model
    def _send_mail(self, move, mail_template, **kwargs):
        return super()._send_mail(move.with_context(email_notification_allow_header=False), mail_template, **kwargs)
