from odoo import models


class MailMail(models.Model):
    _inherit = "mail.mail"

    def send(self, auto_commit=False, raise_exception=False, post_send_callback=None):
        # During a Claude action that is not confirmed yet nothing leaves Odoo right away: the e-mail stays queued
        # and is either rolled back (it goes outside -> the action waits for the owner) or sent by the mail queue.
        if self.env.context.get("arcigy_mcp_hold_mail"):
            return True
        return super().send(auto_commit=auto_commit, raise_exception=raise_exception, post_send_callback=post_send_callback)
