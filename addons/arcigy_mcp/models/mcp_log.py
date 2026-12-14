import json
import logging

from odoo import api, fields, models
from odoo.modules import module as odoo_module

_logger = logging.getLogger(__name__)
MAX_TEXT = 4000


def short_json(value, limit=MAX_TEXT):
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(value)
    return text if len(text) <= limit else text[:limit] + " …"


class ArcigyMcpLog(models.Model):
    _name = "arcigy.mcp.log"
    _description = "Claude MCP – denník"
    _order = "id desc"

    user_id = fields.Many2one("res.users", string="Používateľ", readonly=True, index=True)
    client_name = fields.Char(string="Aplikácia", readonly=True)
    tool = fields.Char(string="Nástroj", readonly=True, index=True)
    model_name = fields.Char(string="Model", readonly=True)
    record_ids = fields.Char(string="Záznamy", readonly=True)
    arguments = fields.Text(string="Vstup", readonly=True)
    result = fields.Text(string="Výsledok", readonly=True)
    status = fields.Selection(
        [("ok", "OK"), ("error", "Chyba"), ("pending", "Čaká na potvrdenie"), ("confirmed", "Potvrdené a vykonané")],
        string="Stav", readonly=True, index=True)
    duration_ms = fields.Integer(string="Trvanie (ms)", readonly=True)

    @api.model
    def write_entry(self, values):
        """Written in its own transaction, so the journal keeps failed calls too."""
        values = dict(values)
        for key in ("arguments", "result"):
            if key in values and not isinstance(values[key], str):
                values[key] = short_json(values[key])
        if getattr(odoo_module, "current_test", False):
            # tests run in one transaction that is rolled back; a second cursor would not see their users
            return self.sudo().create(values)
        try:
            with self.env.registry.cursor() as cr:
                self.with_env(self.env(cr=cr, su=True)).create(values)
        except Exception:  # never let the journal break the tool call
            _logger.exception("Claude MCP: journal entry failed")
