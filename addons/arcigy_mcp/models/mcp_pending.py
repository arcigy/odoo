import json
import secrets
from datetime import timedelta

from odoo import api, fields, models

PENDING_TTL = timedelta(minutes=30)
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class ArcigyMcpPending(models.Model):
    _name = "arcigy.mcp.pending"
    _description = "Claude MCP – akcia čakajúca na potvrdenie"
    _order = "id desc"

    code = fields.Char(string="Kód", required=True, readonly=True, index=True)
    user_id = fields.Many2one("res.users", string="Používateľ", required=True, readonly=True, index=True)
    tool = fields.Char(string="Nástroj", required=True, readonly=True)
    arguments = fields.Text(string="Vstup", required=True, readonly=True)
    preview = fields.Text(string="Čo sa stane", readonly=True)
    reason = fields.Char(string="Prečo potvrdenie", readonly=True)
    expires_at = fields.Datetime(string="Platí do", required=True, readonly=True)
    state = fields.Selection(
        [("waiting", "Čaká"), ("done", "Vykonané"), ("failed", "Zlyhalo"), ("expired", "Vypršané")],
        default="waiting", string="Stav", readonly=True)
    result = fields.Text(string="Výsledok", readonly=True)

    @api.model
    def open_request(self, tool, arguments, preview, reason):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        record = self.sudo().create({
            "code": code,
            "user_id": self.env.uid,
            "tool": tool,
            "arguments": json.dumps(arguments, ensure_ascii=False, default=str),
            "preview": preview,
            "reason": reason,
            "expires_at": fields.Datetime.now() + PENDING_TTL,
        })
        return record

    @api.model
    def find_open(self, code):
        code = (code or "").strip().upper()
        record = self.sudo().search([("code", "=", code), ("user_id", "=", self.env.uid)], limit=1)
        if not record:
            return record, "Kód %s neexistuje (alebo patrí inému používateľovi)." % code
        if record.state != "waiting":
            return self.browse(), "Kód %s už bol použitý (stav: %s)." % (code, record.state)
        if record.expires_at < fields.Datetime.now():
            record.state = "expired"
            return self.browse(), "Kód %s vypršal; priprav akciu znova." % code
        return record, None
