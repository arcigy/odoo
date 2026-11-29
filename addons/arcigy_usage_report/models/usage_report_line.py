from odoo import fields, models

LINE_TYPES = [
    ("company", "Firma"),
    ("user", "Používateľ"),
    ("tool", "Nástroj appky"),
    ("ai_tool", "MCP·REST nástroj"),
    ("ai_client", "AI klient"),
]


class ArcigyUsageReportLine(models.Model):
    """One row of a usage report: a company, a person, an editor tool, an MCP/REST tool or an AI client."""

    _name = "arcigy.usage.report.line"
    _description = "Arcigy app usage report line"
    _order = "report_id desc, line_type, internal, id"

    report_id = fields.Many2one("arcigy.usage.report", string="Report", required=True, ondelete="cascade", index=True, readonly=True)
    environment = fields.Char(related="report_id.environment", store=True, string="Prostredie")
    period_type = fields.Selection(related="report_id.period_type", store=True, string="Obdobie")
    date_from = fields.Date(related="report_id.date_from", store=True, string="Od")
    activity_tracked = fields.Boolean(related="report_id.activity_tracked", string="Aktivita meraná")
    line_type = fields.Selection(LINE_TYPES, string="Typ", required=True, index=True, readonly=True)
    name = fields.Char(string="Názov", required=True, readonly=True)
    client_key = fields.Char(string="Kľúč klienta", readonly=True, index=True)
    partner_id = fields.Many2one("res.partner", string="Firma", ondelete="set null", index=True, readonly=True)
    user_key = fields.Char(string="Kľúč používateľa", readonly=True)
    contact_id = fields.Many2one("res.partner", string="Kontakt", ondelete="set null", readonly=True)
    role = fields.Char(string="Rola", readonly=True)
    internal = fields.Boolean(string="Interné / test", readonly=True, index=True)
    channel = fields.Selection([("mcp", "MCP"), ("rest", "REST")], string="Kanál", readonly=True)
    null_fields = fields.Char(string="Nemerané hodnoty", readonly=True, default="|", required=True)

    # Company and person lines (UsageActivityMetrics).
    users_total = fields.Integer(string="Ľudia spolu", readonly=True)
    active_users = fields.Integer(string="Aktívni", readonly=True)
    active_hours = fields.Float(string="Hodiny", readonly=True, digits=(16, 1))
    sessions = fields.Integer(string="Sedenia", readonly=True)
    avg_session_minutes = fields.Float(string="Priem. sedenie (min)", readonly=True, digits=(16, 1), aggregator="avg")
    active_days = fields.Integer(string="Aktívne dni", readonly=True)
    projects_created = fields.Integer(string="Nové projekty", readonly=True)
    projects_edited = fields.Integer(string="Upravené projekty", readonly=True)
    projects_completed = fields.Integer(string="Dokončené zákazky", readonly=True)
    offers_generated = fields.Integer(string="Ponuky (PDF)", readonly=True)
    offers_sent = fields.Integer(string="Odoslané ponuky", readonly=True)
    median_hours_to_first_offer = fields.Float(string="Medián h do 1. ponuky", readonly=True, digits=(16, 1), aggregator="avg")
    avg_active_minutes_per_project = fields.Float(string="Min. na projekt", readonly=True, digits=(16, 1), aggregator="avg")
    tool_runs = fields.Integer(string="Spustenia nástrojov", readonly=True)
    tool_success_pct = fields.Float(string="Úspešnosť nástrojov %", readonly=True, digits=(16, 1), aggregator="avg")
    tool_failures = fields.Integer(string="Zlyhania nástrojov", readonly=True)
    errors_per_session = fields.Float(string="Chyby na sedenie", readonly=True, digits=(16, 2), aggregator="avg")
    ai_calls = fields.Integer(string="AI volania", readonly=True)
    ai_success_pct = fields.Float(string="Úspešnosť AI %", readonly=True, digits=(16, 1), aggregator="avg")

    prev_active_users = fields.Integer(string="Aktívni predtým", readonly=True)
    prev_active_hours = fields.Float(string="Hodiny predtým", readonly=True, digits=(16, 1))
    prev_sessions = fields.Integer(string="Sedenia predtým", readonly=True)
    prev_avg_session_minutes = fields.Float(string="Priem. sedenie predtým", readonly=True, digits=(16, 1), aggregator="avg")
    prev_active_days = fields.Integer(string="Aktívne dni predtým", readonly=True)
    prev_projects_created = fields.Integer(string="Nové projekty predtým", readonly=True)
    prev_projects_edited = fields.Integer(string="Upravené projekty predtým", readonly=True)
    prev_projects_completed = fields.Integer(string="Dokončené predtým", readonly=True)
    prev_offers_generated = fields.Integer(string="Ponuky predtým", readonly=True)
    prev_offers_sent = fields.Integer(string="Odoslané ponuky predtým", readonly=True)
    prev_median_hours_to_first_offer = fields.Float(string="Medián h do 1. ponuky predtým", readonly=True, digits=(16, 1), aggregator="avg")
    prev_avg_active_minutes_per_project = fields.Float(string="Min. na projekt predtým", readonly=True, digits=(16, 1), aggregator="avg")
    prev_tool_runs = fields.Integer(string="Spustenia nástrojov predtým", readonly=True)
    prev_tool_success_pct = fields.Float(string="Úspešnosť nástrojov predtým %", readonly=True, digits=(16, 1), aggregator="avg")
    prev_tool_failures = fields.Integer(string="Zlyhania nástrojov predtým", readonly=True)
    prev_errors_per_session = fields.Float(string="Chyby na sedenie predtým", readonly=True, digits=(16, 2), aggregator="avg")
    prev_ai_calls = fields.Integer(string="AI volania predtým", readonly=True)
    prev_ai_success_pct = fields.Float(string="Úspešnosť AI predtým %", readonly=True, digits=(16, 1), aggregator="avg")

    # Tool, MCP/REST tool and AI client lines.
    runs = fields.Integer(string="Spustenia / volania", readonly=True)
    ok_count = fields.Integer(string="OK", readonly=True)
    failed_count = fields.Integer(string="Chyby", readonly=True)
    undone_count = fields.Integer(string="Vrátené späť", readonly=True)
    success_pct = fields.Float(string="Úspešnosť %", readonly=True, digits=(16, 1), aggregator="avg")
    avg_duration_ms = fields.Float(string="Priem. trvanie (ms)", readonly=True, digits=(16, 0), aggregator="avg")
    p95_duration_ms = fields.Float(string="p95 trvanie (ms)", readonly=True, digits=(16, 0), aggregator="max")
    users = fields.Integer(string="Ľudia", readonly=True, aggregator="max")
    companies = fields.Integer(string="Firmy", readonly=True, aggregator="max")
    prev_runs = fields.Integer(string="Spustenia predtým", readonly=True)
    prev_success_pct = fields.Float(string="Úspešnosť predtým %", readonly=True, digits=(16, 1), aggregator="avg")


class ArcigyUsageReportCohort(models.Model):
    """Weekly retention cohort: people whose first active week starts `week_start` and the share active later."""

    _name = "arcigy.usage.report.cohort"
    _description = "Arcigy app usage retention cohort"
    _order = "report_id desc, week_start"

    report_id = fields.Many2one("arcigy.usage.report", string="Report", required=True, ondelete="cascade", index=True, readonly=True)
    week_start = fields.Date(string="Prvý týždeň", required=True, readonly=True)
    size = fields.Integer(string="Ľudia", readonly=True)
    retained_text = fields.Char(string="Ostáva v ďalších týždňoch (%)", readonly=True)
    null_fields = fields.Char(string="Nemerané hodnoty", readonly=True, default="|", required=True)
    pct_0 = fields.Float(string="T0 %", readonly=True, digits=(16, 0), aggregator="avg")
    pct_1 = fields.Float(string="T1 %", readonly=True, digits=(16, 0), aggregator="avg")
    pct_2 = fields.Float(string="T2 %", readonly=True, digits=(16, 0), aggregator="avg")
    pct_3 = fields.Float(string="T3 %", readonly=True, digits=(16, 0), aggregator="avg")
    pct_4 = fields.Float(string="T4 %", readonly=True, digits=(16, 0), aggregator="avg")
    pct_5 = fields.Float(string="T5 %", readonly=True, digits=(16, 0), aggregator="avg")
    pct_6 = fields.Float(string="T6 %", readonly=True, digits=(16, 0), aggregator="avg")
    pct_7 = fields.Float(string="T7 %", readonly=True, digits=(16, 0), aggregator="avg")
