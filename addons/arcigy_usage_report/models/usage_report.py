import hashlib
import json
import logging
import math
import re
from collections import defaultdict
from datetime import date, datetime, timezone

from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import AccessError
from odoo.tools import SQL

from . import usage_report_summary as summary

_logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
INGEST_GROUP = "arcigy_client_crm.group_crm_ingest"
CHANNEL_PARAM = "arcigy_usage_report.channel"
CHANNEL_DEFAULT = "ranný-prehľad"
POST_ENVIRONMENTS_PARAM = "arcigy_usage_report.post_environments"
POST_ENVIRONMENTS_DEFAULT = "prod"

REPORT_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")
ENVIRONMENT = re.compile(r"^[a-z0-9_-]{1,40}$")
KEY = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PERIOD_TYPES = [("week", "Týždeň"), ("month", "Mesiac")]
MAX_COMPANIES = 500
MAX_USERS = 5000
MAX_TOOLS = 2000
MAX_AI_CLIENTS = 200
MAX_COHORTS = 104
MAX_NAME = 200
MAX_TEXT = 128

# (JSON key in UsageActivityMetrics, Odoo field name, nullable, kind). kind: count | number | pct.
ACTIVITY_METRICS = [
    ("activeUsers", "active_users", False, "count"),
    ("activeHours", "active_hours", True, "number"),
    ("sessions", "sessions", True, "count"),
    ("avgSessionMinutes", "avg_session_minutes", True, "number"),
    ("activeDays", "active_days", False, "count"),
    ("projectsCreated", "projects_created", False, "count"),
    ("projectsEdited", "projects_edited", False, "count"),
    ("projectsCompleted", "projects_completed", False, "count"),
    ("offersGenerated", "offers_generated", False, "count"),
    ("offersSent", "offers_sent", False, "count"),
    ("medianHoursToFirstOffer", "median_hours_to_first_offer", True, "number"),
    ("avgActiveMinutesPerProject", "avg_active_minutes_per_project", True, "number"),
    ("toolRuns", "tool_runs", False, "count"),
    ("toolSuccessPct", "tool_success_pct", True, "pct"),
    ("toolFailures", "tool_failures", False, "count"),
    ("errorsPerSession", "errors_per_session", True, "number"),
    ("aiCalls", "ai_calls", False, "count"),
    ("aiSuccessPct", "ai_success_pct", True, "pct"),
]
LIFECYCLE_KEYS = ["new", "returning", "resurrected", "dormant"]
# Headline fields compared with the previous period: (field, previous field, delta field, delta in percentage points?).
HEADLINE_DELTAS = [
    ("active_hours", "prev_active_hours", "active_hours_delta_pct", False),
    ("active_users", "prev_active_users", "active_users_delta_pct", False),
    ("projects_created", "prev_projects_created", "projects_created_delta_pct", False),
    ("tool_success_pct", "prev_tool_success_pct", "tool_success_delta_pts", True),
    ("ai_calls", "prev_ai_calls", "ai_calls_delta_pct", False),
]


class ReportRejected(Exception):
    """The payload is structurally invalid; it is recorded as rejected and never applied."""


class ArcigyUsageReport(models.Model):
    _name = "arcigy.usage.report"
    _description = "Arcigy app usage report"
    _inherit = ["mail.thread"]
    _order = "date_from desc, period_type, id desc"

    name = fields.Char(string="Report", required=True, readonly=True)
    report_id = fields.Char(string="ID reportu", readonly=True, index=True, copy=False)
    environment = fields.Char(string="Prostredie", readonly=True, index=True)
    period_type = fields.Selection(PERIOD_TYPES, string="Obdobie", readonly=True, index=True)
    date_from = fields.Date(string="Od", readonly=True, index=True)
    date_to = fields.Date(string="Do", readonly=True)
    previous_date_from = fields.Date(string="Predchádzajúce od", readonly=True)
    previous_date_to = fields.Date(string="Predchádzajúce do", readonly=True)
    time_zone = fields.Char(string="Časové pásmo", readonly=True)
    generated_at = fields.Datetime(string="Vytvorený v aplikácii", readonly=True)
    received_at = fields.Datetime(string="Prijatý", readonly=True, default=fields.Datetime.now)
    payload_sha256 = fields.Char(string="SHA-256", readonly=True, index=True)
    state = fields.Selection([("applied", "Zapísaný"), ("rejected", "Odmietnutý")], string="Stav", readonly=True, index=True)
    error = fields.Text(string="Chyba", readonly=True)
    # "|field|field|" of metrics the app sent as null (not measurable). Views hide them, so null is never shown as 0.
    null_fields = fields.Char(string="Nemerané hodnoty", readonly=True, default="|", required=True)
    activity_tracked = fields.Boolean(string="Aktivita meraná", readonly=True)
    totals_json = fields.Json(string="Súčty (JSON)", readonly=True)

    active_users = fields.Integer(string="Aktívni používatelia", readonly=True)
    active_companies = fields.Integer(string="Aktívne firmy", readonly=True)
    active_hours = fields.Float(string="Hodiny v appke", readonly=True, digits=(16, 1))
    sessions = fields.Integer(string="Sedenia", readonly=True)
    avg_session_minutes = fields.Float(string="Priem. sedenie (min)", readonly=True, digits=(16, 1), aggregator="avg")
    active_days = fields.Integer(string="Aktívne dni", readonly=True)
    dau = fields.Float(string="DAU", readonly=True, digits=(16, 1), aggregator="avg")
    wau = fields.Float(string="WAU", readonly=True, digits=(16, 1), aggregator="avg")
    mau = fields.Float(string="MAU", readonly=True, digits=(16, 1), aggregator="avg")
    stickiness_pct = fields.Float(string="Stickiness %", readonly=True, digits=(16, 1), aggregator="avg")
    projects_created = fields.Integer(string="Nové projekty", readonly=True)
    projects_edited = fields.Integer(string="Upravené projekty", readonly=True)
    projects_completed = fields.Integer(string="Dokončené zákazky", readonly=True)
    offers_generated = fields.Integer(string="Ponuky (PDF)", readonly=True)
    offers_sent = fields.Integer(string="Odoslané ponuky", readonly=True)
    median_hours_to_first_offer = fields.Float(string="Medián hodín do 1. ponuky", readonly=True, digits=(16, 1), aggregator="avg")
    avg_active_minutes_per_project = fields.Float(string="Priem. minút na projekt", readonly=True, digits=(16, 1), aggregator="avg")
    tool_runs = fields.Integer(string="Spustenia nástrojov", readonly=True)
    tool_success_pct = fields.Float(string="Úspešnosť nástrojov %", readonly=True, digits=(16, 1), aggregator="avg")
    tool_failures = fields.Integer(string="Zlyhania nástrojov", readonly=True)
    errors_per_session = fields.Float(string="Chyby na sedenie", readonly=True, digits=(16, 2), aggregator="avg")
    ai_calls = fields.Integer(string="AI volania", readonly=True)
    ai_success_pct = fields.Float(string="Úspešnosť AI %", readonly=True, digits=(16, 1), aggregator="avg")
    new_companies = fields.Integer(string="Nové firmy", readonly=True)
    activated_companies = fields.Integer(string="Aktivované firmy", readonly=True)
    users_new = fields.Integer(string="Noví používatelia", readonly=True)
    users_returning = fields.Integer(string="Vracajúci sa", readonly=True)
    users_resurrected = fields.Integer(string="Znovu aktívni", readonly=True)
    users_dormant = fields.Integer(string="Odpadnutí (spiaci)", readonly=True)
    companies_new = fields.Integer(string="Nové aktívne firmy", readonly=True)
    companies_returning = fields.Integer(string="Vracajúce sa firmy", readonly=True)
    companies_resurrected = fields.Integer(string="Znovu aktívne firmy", readonly=True)
    companies_dormant = fields.Integer(string="Spiace firmy", readonly=True)

    prev_active_hours = fields.Float(string="Hodiny predtým", readonly=True, digits=(16, 1))
    prev_active_users = fields.Integer(string="Používatelia predtým", readonly=True)
    prev_active_companies = fields.Integer(string="Firmy predtým", readonly=True)
    prev_projects_created = fields.Integer(string="Nové projekty predtým", readonly=True)
    prev_tool_success_pct = fields.Float(string="Úspešnosť nástrojov predtým %", readonly=True, digits=(16, 1), aggregator="avg")
    prev_ai_calls = fields.Integer(string="AI volania predtým", readonly=True)
    active_hours_delta_pct = fields.Float(string="Zmena hodín %", readonly=True, digits=(16, 1), aggregator="avg")
    active_users_delta_pct = fields.Float(string="Zmena používateľov %", readonly=True, digits=(16, 1), aggregator="avg")
    projects_created_delta_pct = fields.Float(string="Zmena nových projektov %", readonly=True, digits=(16, 1), aggregator="avg")
    tool_success_delta_pts = fields.Float(string="Zmena úspešnosti nástrojov (p. b.)", readonly=True, digits=(16, 1), aggregator="avg")
    ai_calls_delta_pct = fields.Float(string="Zmena AI volaní %", readonly=True, digits=(16, 1), aggregator="avg")

    line_ids = fields.One2many("arcigy.usage.report.line", "report_id", string="Riadky", readonly=True)
    company_line_ids = fields.One2many("arcigy.usage.report.line", "report_id", string="Firmy", readonly=True,
                                       domain=[("line_type", "=", "company")])
    user_line_ids = fields.One2many("arcigy.usage.report.line", "report_id", string="Používatelia", readonly=True,
                                    domain=[("line_type", "=", "user")], groups="arcigy_client_crm.group_crm_manager")
    tool_line_ids = fields.One2many("arcigy.usage.report.line", "report_id", string="Nástroje appky", readonly=True,
                                    domain=[("line_type", "=", "tool")])
    ai_tool_line_ids = fields.One2many("arcigy.usage.report.line", "report_id", string="MCP/REST nástroje", readonly=True,
                                       domain=[("line_type", "=", "ai_tool")])
    ai_client_line_ids = fields.One2many("arcigy.usage.report.line", "report_id", string="AI klienti", readonly=True,
                                         domain=[("line_type", "=", "ai_client")])
    cohort_ids = fields.One2many("arcigy.usage.report.cohort", "report_id", string="Kohorty", readonly=True)
    summary_html = fields.Html(string="Súhrn", compute="_compute_summary_html", sanitize=False)

    _report_id_unique = models.Constraint("UNIQUE(report_id)", "Report s týmto ID už existuje.")

    @api.depends("totals_json", "line_ids", "cohort_ids", "state", "null_fields")
    def _compute_summary_html(self):
        for report in self:
            report.summary_html = summary.render_report_html(report)

    # ------------------------------------------------------------------ ingest

    @api.model
    def arcigy_ingest(self, payload):
        """JSON-2 entry point for the app's weekly and monthly usage report; only the ingest group may call it."""
        if not (self.env.user.has_group(INGEST_GROUP) or self.env.is_system()):
            raise AccessError("Only the Arcigy CRM ingest user may send usage reports.")
        return self.sudo()._arcigy_ingest(payload)

    def _arcigy_ingest(self, payload):
        sha = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
        report_id = payload.get("report_id") if isinstance(payload, dict) else None
        existing = self.search([("report_id", "=", report_id)], limit=1) if isinstance(report_id, str) and report_id else self.browse()
        if existing and existing.payload_sha256 == sha:
            return {"ok": True, "state": existing.state, "report": existing.id, "replayed": True}
        if not existing:
            same_rejected = self.search([("state", "=", "rejected"), ("payload_sha256", "=", sha)], limit=1)
            if same_rejected:
                return {"ok": False, "state": "rejected", "report": same_rejected.id, "replayed": True, "error": same_rejected.error}
        try:
            self._arcigy_validate(payload)
        except ReportRejected as error:
            rejected = self.create(self._arcigy_rejected_values(payload, report_id, sha, str(error)))
            store_nulls(rejected)
            _logger.warning("Arcigy usage report %s rejected: %s", report_id, error)
            return {"ok": False, "state": "rejected", "report": rejected.id, "error": str(error)}

        values = self._arcigy_report_values(payload, sha)
        if existing:
            if existing.generated_at and values["generated_at"] < existing.generated_at:
                # An older copy arriving late must never overwrite a recomputed (newer) report.
                return {"ok": True, "state": existing.state, "report": existing.id, "replayed": True, "ignored_older": True}
            existing.line_ids.unlink()
            existing.cohort_ids.unlink()
            existing.write(values)
            store_nulls(existing)
            existing._arcigy_create_children(payload)
            existing.message_post(
                body=Markup("<p>Report bol znova poslaný z aplikácie s inými číslami; riadky boli nahradené.</p>"),
                message_type="notification", subtype_xmlid="mail.mt_note",
            )
            return {"ok": True, "state": "applied", "report": existing.id, "replayed": False, "replaced": True}

        report = self.with_context(mail_create_nolog=True, mail_create_nosubscribe=True).create(values)
        store_nulls(report)
        report._arcigy_create_children(payload)
        report._arcigy_post_summary()
        return {"ok": True, "state": "applied", "report": report.id, "replayed": False, "replaced": False}

    def _arcigy_rejected_values(self, payload, report_id, sha, error):
        claimed = report_id if isinstance(report_id, str) and report_id else sha[:16]
        environment = payload.get("environment") if isinstance(payload, dict) else None
        return {
            "name": f"Odmietnutý: {claimed[:MAX_TEXT]}",
            "state": "rejected",
            "error": error[:2000],
            "payload_sha256": sha,
            "environment": environment[:40] if isinstance(environment, str) else False,
            "null_fields": _null_marker(_report_metric_fields()),
        }

    def _arcigy_report_values(self, payload, sha):
        totals = payload["totals"]
        current, previous = totals["current"], totals["previous"]
        values = {
            "report_id": payload["report_id"],
            "environment": payload["environment"],
            "period_type": payload["period_type"],
            "date_from": payload["date_from"],
            "date_to": payload["date_to"],
            "previous_date_from": payload["previous_date_from"],
            "previous_date_to": payload["previous_date_to"],
            "time_zone": payload["time_zone"][:MAX_TEXT],
            "generated_at": _parse_datetime(payload["generated_at"]),
            "received_at": fields.Datetime.now(),
            "payload_sha256": sha,
            "state": "applied",
            "error": False,
            "activity_tracked": totals["activityTracked"],
            "totals_json": _known_totals(totals),
            "name": report_name(payload),
        }
        nulls = []
        _apply_metrics(values, nulls, current, "")
        _put(values, nulls, "prev_active_hours", previous["activeHours"], "number")
        _put(values, nulls, "prev_active_users", previous["activeUsers"], "count")
        _put(values, nulls, "prev_projects_created", previous["projectsCreated"], "count")
        _put(values, nulls, "prev_tool_success_pct", previous["toolSuccessPct"], "pct")
        _put(values, nulls, "prev_ai_calls", previous["aiCalls"], "count")
        _put(values, nulls, "active_companies", totals["activeCompanies"], "count")
        _put(values, nulls, "prev_active_companies", totals["previousActiveCompanies"], "count")
        for name in ("dau", "wau", "mau"):
            _put(values, nulls, name, totals[name], "number")
        _put(values, nulls, "stickiness_pct", totals["stickinessPct"], "pct")
        _put(values, nulls, "new_companies", totals["newCompanies"], "count")
        _put(values, nulls, "activated_companies", totals["activatedCompanies"], "count")
        for key in LIFECYCLE_KEYS:
            _put(values, nulls, f"users_{key}", totals["userLifecycle"][key], "count")
            _put(values, nulls, f"companies_{key}", totals["companyLifecycle"][key], "count")
        for field_name, prev_name, delta_name, points in HEADLINE_DELTAS:
            current_value = None if field_name in nulls else values[field_name]
            previous_value = None if prev_name in nulls else values[prev_name]
            _put(values, nulls, delta_name, delta(current_value, previous_value, points), "number")
        values["null_fields"] = _null_marker(nulls)
        return values

    def _arcigy_create_children(self, payload):
        self.ensure_one()
        Partner = self.env["res.partner"]
        client_keys = {line["clientKey"] for line in payload["companies"] + payload["users"]}
        partners = {p.arcigy_client_key: p for p in Partner.search([("arcigy_client_key", "in", list(client_keys))])}
        user_keys = [line["userKey"] for line in payload["users"]]
        contacts = {c.arcigy_user_key: c for c in Partner.search([("arcigy_user_key", "in", user_keys)])}
        rows = []
        for line in payload["companies"]:
            partner = partners.get(line["clientKey"])
            row = {
                "line_type": "company", "name": _text(line["name"], MAX_NAME) or line["clientKey"],
                "client_key": line["clientKey"], "partner_id": partner.id if partner else False,
                "internal": line["internal"], "users_total": _count(line["usersTotal"]),
            }
            rows.append(_with_activity(row, line))
        for line in payload["users"]:
            partner = partners.get(line["clientKey"])
            contact = contacts.get(line["userKey"])
            if contact and (not partner or contact.parent_id != partner):
                contact = None  # The user key must belong to the same company in Odoo too.
            row = {
                "line_type": "user", "name": _text(line["name"], MAX_NAME) or line["userKey"],
                "client_key": line["clientKey"], "partner_id": partner.id if partner else False,
                "user_key": line["userKey"], "contact_id": contact.id if contact else False,
                "role": _text(line["role"], MAX_TEXT) or False, "internal": line["internal"],
            }
            rows.append(_with_activity(row, line))
        for line in payload["tools"]:
            row, nulls = {"line_type": "tool", "name": _text(line["tool"], MAX_NAME)}, []
            for key, field_name, kind in (("runs", "runs", "count"), ("ok", "ok_count", "count"), ("failed", "failed_count", "count"),
                                          ("undone", "undone_count", "count"), ("successPct", "success_pct", "pct"),
                                          ("avgDurationMs", "avg_duration_ms", "number"), ("users", "users", "count"),
                                          ("companies", "companies", "count"), ("previousRuns", "prev_runs", "count"),
                                          ("previousSuccessPct", "prev_success_pct", "pct")):
                _put(row, nulls, field_name, line[key], kind)
            rows.append(_finish_line(row, nulls, ["ok_count", "failed_count", "undone_count", "runs", "success_pct",
                                                  "avg_duration_ms", "p95_duration_ms", "users", "companies", "prev_runs",
                                                  "prev_success_pct"]))
        for line in payload["aiTools"]:
            row, nulls = {"line_type": "ai_tool", "name": _text(line["tool"], MAX_NAME), "channel": line["channel"]}, []
            for key, field_name, kind in (("calls", "runs", "count"), ("ok", "ok_count", "count"), ("errors", "failed_count", "count"),
                                          ("successPct", "success_pct", "pct"), ("avgDurationMs", "avg_duration_ms", "number"),
                                          ("p95DurationMs", "p95_duration_ms", "number"), ("companies", "companies", "count"),
                                          ("previousCalls", "prev_runs", "count"), ("previousSuccessPct", "prev_success_pct", "pct")):
                _put(row, nulls, field_name, line[key], kind)
            rows.append(_finish_line(row, nulls, ["ok_count", "failed_count", "runs", "success_pct", "avg_duration_ms",
                                                  "p95_duration_ms", "companies", "prev_runs", "prev_success_pct"]))
        for line in payload["aiClients"]:
            row, nulls = {"line_type": "ai_client", "name": _text(line["appName"], MAX_NAME)}, []
            for key, field_name, kind in (("calls", "runs", "count"), ("ok", "ok_count", "count"), ("errors", "failed_count", "count"),
                                          ("successPct", "success_pct", "pct"), ("users", "users", "count"),
                                          ("companies", "companies", "count"), ("previousCalls", "prev_runs", "count")):
                _put(row, nulls, field_name, line[key], kind)
            rows.append(_finish_line(row, nulls, ["ok_count", "failed_count", "runs", "success_pct", "users", "companies", "prev_runs"]))
        for row in rows:
            row["report_id"] = self.id
        store_nulls(self.env["arcigy.usage.report.line"].create(rows))

        cohorts = []
        for cohort in payload["cohorts"]:
            row, nulls = {"report_id": self.id, "week_start": cohort["weekStart"], "size": _count(cohort["size"]),
                          "retained_text": ", ".join(summary.fmt(value, 0) for value in cohort["retainedPct"])}, []
            for index in range(8):
                value = cohort["retainedPct"][index] if index < len(cohort["retainedPct"]) else None
                _put(row, nulls, f"pct_{index}", value, "pct")
            row["null_fields"] = _null_marker(nulls)
            cohorts.append(row)
        store_nulls(self.env["arcigy.usage.report.cohort"].create(cohorts))

    # ------------------------------------------------------------------ discuss

    def _arcigy_post_summary(self):
        """Short Slovak summary of a NEW applied report in the configured Discuss channel; never breaks the ingest."""
        self.ensure_one()
        params = self.env["ir.config_parameter"].sudo()
        environments = {item.strip() for item in (params.get_param(POST_ENVIRONMENTS_PARAM) or POST_ENVIRONMENTS_DEFAULT).split(",")}
        if self.environment not in environments:
            return False
        channel_name = (params.get_param(CHANNEL_PARAM) or CHANNEL_DEFAULT).strip()
        channel = self.env["discuss.channel"].sudo().search([("name", "=", channel_name), ("channel_type", "=", "channel")], limit=1)
        if not channel:
            _logger.warning("Arcigy usage report: Discuss channel %r not found, summary not posted.", channel_name)
            return False
        try:
            with self.env.cr.savepoint():
                return channel.with_context(mail_create_nosubscribe=True).message_post(
                    body=summary.render_channel_message(self),
                    author_id=self.env.ref("base.partner_root").id,
                    message_type="comment",
                    subtype_xmlid="mail.mt_comment",
                )
        except Exception:  # noqa: BLE001 - the report is stored; a failed chat post must not reject it.
            _logger.exception("Arcigy usage report: posting the summary to %r failed.", channel_name)
            return False

    # ------------------------------------------------------------------ validation

    def _arcigy_validate(self, payload):
        check(isinstance(payload, dict), "payload must be an object")
        check(payload.get("schema_version") == SCHEMA_VERSION, f"schema_version {payload.get('schema_version')!r} is not supported")
        check(isinstance(payload.get("report_id"), str) and REPORT_ID.match(payload["report_id"]), "invalid report_id")
        check(isinstance(payload.get("environment"), str) and ENVIRONMENT.match(payload["environment"]), "invalid environment")
        check(payload.get("period_type") in dict(PERIOD_TYPES), f"invalid period_type {payload.get('period_type')!r}")
        dates = {key: _date(payload.get(key), key) for key in ("date_from", "date_to", "previous_date_from", "previous_date_to")}
        check(dates["date_from"] <= dates["date_to"], "date_from is after date_to")
        check(dates["previous_date_from"] <= dates["previous_date_to"], "previous_date_from is after previous_date_to")
        check(dates["previous_date_to"] < dates["date_from"], "the previous period must end before date_from")
        check(isinstance(payload.get("time_zone"), str) and 0 < len(payload["time_zone"]) <= MAX_TEXT, "invalid time_zone")
        check(isinstance(payload.get("generated_at"), str), "missing generated_at")
        try:
            _parse_datetime(payload["generated_at"])
        except ValueError:
            raise ReportRejected("invalid generated_at") from None

        totals = _obj(payload.get("totals"), "totals")
        _metrics(totals.get("current"), "totals.current")
        _metrics(totals.get("previous"), "totals.previous")
        for key in ("activeCompanies", "previousActiveCompanies", "dau", "wau", "mau", "newCompanies", "activatedCompanies"):
            _number(totals.get(key), f"totals.{key}")
        _number(totals.get("stickinessPct"), "totals.stickinessPct", nullable=True, pct=True)
        for key in ("userLifecycle", "companyLifecycle"):
            lifecycle = _obj(totals.get(key), f"totals.{key}")
            for name in LIFECYCLE_KEYS:
                _number(lifecycle.get(name), f"totals.{key}.{name}")
        check(isinstance(totals.get("activityTracked"), bool), "totals.activityTracked must be a boolean")

        companies = _list(payload.get("companies"), "companies", MAX_COMPANIES)
        for index, line in enumerate(companies):
            where = f"companies[{index}]"
            _obj(line, where)
            _key(line.get("clientKey"), f"{where}.clientKey")
            _string(line.get("name"), f"{where}.name")
            check(isinstance(line.get("internal"), bool), f"{where}.internal must be a boolean")
            _number(line.get("usersTotal"), f"{where}.usersTotal")
            _metrics(line.get("current"), f"{where}.current")
            _metrics(line.get("previous"), f"{where}.previous")
        users = _list(payload.get("users"), "users", MAX_USERS)
        for index, line in enumerate(users):
            where = f"users[{index}]"
            _obj(line, where)
            _key(line.get("clientKey"), f"{where}.clientKey")
            _key(line.get("userKey"), f"{where}.userKey")
            _string(line.get("name"), f"{where}.name")
            check("role" in line and (line["role"] is None or isinstance(line["role"], str)), f"{where}.role must be a string or null")
            check(isinstance(line.get("internal"), bool), f"{where}.internal must be a boolean")
            _metrics(line.get("current"), f"{where}.current")
            _metrics(line.get("previous"), f"{where}.previous")
        tools = _list(payload.get("tools"), "tools", MAX_TOOLS)
        for index, line in enumerate(tools):
            where = f"tools[{index}]"
            _obj(line, where)
            _string(line.get("tool"), f"{where}.tool", empty=False)
            for key in ("runs", "ok", "failed", "undone", "users", "companies", "previousRuns"):
                _number(line.get(key), f"{where}.{key}")
            _number(line.get("avgDurationMs"), f"{where}.avgDurationMs", nullable=True)
            for key in ("successPct", "previousSuccessPct"):
                _number(line.get(key), f"{where}.{key}", nullable=True, pct=True)
        ai_tools = _list(payload.get("aiTools"), "aiTools", MAX_TOOLS)
        for index, line in enumerate(ai_tools):
            where = f"aiTools[{index}]"
            _obj(line, where)
            check(line.get("channel") in ("mcp", "rest"), f"{where}.channel must be mcp or rest")
            _string(line.get("tool"), f"{where}.tool", empty=False)
            for key in ("calls", "ok", "errors", "companies", "previousCalls"):
                _number(line.get(key), f"{where}.{key}")
            for key in ("avgDurationMs", "p95DurationMs"):
                _number(line.get(key), f"{where}.{key}", nullable=True)
            for key in ("successPct", "previousSuccessPct"):
                _number(line.get(key), f"{where}.{key}", nullable=True, pct=True)
        ai_clients = _list(payload.get("aiClients"), "aiClients", MAX_AI_CLIENTS)
        for index, line in enumerate(ai_clients):
            where = f"aiClients[{index}]"
            _obj(line, where)
            _string(line.get("appName"), f"{where}.appName", empty=False)
            for key in ("calls", "ok", "errors", "users", "companies", "previousCalls"):
                _number(line.get(key), f"{where}.{key}")
            _number(line.get("successPct"), f"{where}.successPct", nullable=True, pct=True)
        cohorts = _list(payload.get("cohorts"), "cohorts", MAX_COHORTS)
        for index, cohort in enumerate(cohorts):
            where = f"cohorts[{index}]"
            _obj(cohort, where)
            _date(cohort.get("weekStart"), f"{where}.weekStart")
            _number(cohort.get("size"), f"{where}.size")
            retained = _list(cohort.get("retainedPct"), f"{where}.retainedPct", MAX_COHORTS)
            for position, value in enumerate(retained):
                _number(value, f"{where}.retainedPct[{position}]", pct=True)


# ---------------------------------------------------------------------- helpers

def check(condition, message):
    if not condition:
        raise ReportRejected(message)


def _obj(value, where):
    check(isinstance(value, dict), f"{where} must be an object")
    return value


def _list(value, where, limit):
    check(isinstance(value, list), f"{where} must be a list")
    check(len(value) <= limit, f"{where} has {len(value)} items, at most {limit} are allowed")
    return value


def _key(value, where):
    check(isinstance(value, str) and KEY.match(value), f"{where} is not a valid key")


def _string(value, where, empty=True):
    check(isinstance(value, str) and (empty or value.strip()), f"{where} must be a {'non-empty ' if not empty else ''}string")
    check(len(value) <= 2000, f"{where} is too long")


def _number(value, where, nullable=False, pct=False):
    if value is None and nullable:
        return
    check(isinstance(value, (int, float)) and not isinstance(value, bool), f"{where} must be a number")
    check(math.isfinite(value), f"{where} must be finite")
    check(value >= 0, f"{where} must not be negative")
    if pct:
        check(value <= 100.0001, f"{where} must be a percentage 0–100")


def _date(value, where):
    check(isinstance(value, str) and DATE.match(value), f"invalid {where}")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ReportRejected(f"invalid {where}") from None


def _metrics(value, where):
    _obj(value, where)
    for key, _field, nullable, kind in ACTIVITY_METRICS:
        check(key in value, f"{where}.{key} is missing")
        _number(value[key], f"{where}.{key}", nullable=nullable, pct=kind == "pct")


def _text(value, limit):
    return value.strip()[:limit] if isinstance(value, str) else ""


def _count(value):
    return int(round(value))


def _put(values, nulls, field_name, value, kind):
    """Writes a validated number; null becomes SQL NULL and is listed in `nulls` so views never show it as 0."""
    if value is None:
        values[field_name] = False
        nulls.append(field_name)
    elif kind == "count":
        values[field_name] = _count(value)
    else:
        values[field_name] = float(value)


def _apply_metrics(values, nulls, metrics, prefix):
    for key, field_name, _nullable, kind in ACTIVITY_METRICS:
        _put(values, nulls, prefix + field_name, metrics[key], kind)


def _with_activity(row, line):
    nulls = []
    _apply_metrics(row, nulls, line["current"], "")
    _apply_metrics(row, nulls, line["previous"], "prev_")
    return _finish_line(row, nulls, ["runs", "ok_count", "failed_count", "undone_count", "success_pct", "avg_duration_ms",
                                     "p95_duration_ms", "users", "companies", "prev_runs", "prev_success_pct"])


def _finish_line(row, nulls, not_applicable):
    """Columns that do not belong to this line type are hidden like nulls (a company has no p95, a tool no hours)."""
    if row["line_type"] in ("tool", "ai_tool", "ai_client"):
        not_applicable = not_applicable + [prefix + field for _k, field, _n, _t in ACTIVITY_METRICS for prefix in ("", "prev_")]
        not_applicable += ["users_total"]
        if row["line_type"] == "ai_tool":
            not_applicable += ["users"]
        if row["line_type"] == "ai_client":
            not_applicable += ["avg_duration_ms", "p95_duration_ms", "prev_success_pct"]
        if row["line_type"] == "tool":
            not_applicable += ["p95_duration_ms"]
        not_applicable = [name for name in not_applicable if name not in row]
    elif row["line_type"] == "user":
        not_applicable = not_applicable + ["users_total"]
    row["null_fields"] = _null_marker(nulls + not_applicable)
    return row


def store_nulls(records):
    """Odoo writes 0 for an empty number; null metrics become SQL NULL so graph and pivot averages skip them."""
    if not records:
        return records
    records.flush_recordset()
    groups = defaultdict(list)
    for record in records:
        names = tuple(
            name for name in (record.null_fields or "").split("|")
            if name in record._fields and record._fields[name].store and record._fields[name].type in ("integer", "float")
        )
        if names:
            groups[names].append(record.id)
    for names, ids in groups.items():
        assignments = SQL(", ").join(SQL("%s = NULL", SQL.identifier(name)) for name in names)
        records.env.cr.execute(SQL("UPDATE %s SET %s WHERE id = ANY(%s)", SQL.identifier(records._table), assignments, ids))
    records.invalidate_recordset()
    return records


def _null_marker(names):
    unique = sorted(set(names))
    return "|" + "".join(f"{name}|" for name in unique) if unique else "|"


def _report_metric_fields():
    names = [field for _k, field, _n, _t in ACTIVITY_METRICS]
    names += ["active_companies", "dau", "wau", "mau", "stickiness_pct", "new_companies", "activated_companies"]
    names += [f"{group}_{key}" for group in ("users", "companies") for key in LIFECYCLE_KEYS]
    names += ["prev_active_hours", "prev_active_users", "prev_active_companies", "prev_projects_created",
              "prev_tool_success_pct", "prev_ai_calls"]
    names += [delta_name for _f, _p, delta_name, _pts in HEADLINE_DELTAS]
    return names


def _known_totals(totals):
    """Totals as the summary reads them; unknown future keys are dropped."""
    metric_keys = [key for key, _f, _n, _t in ACTIVITY_METRICS]
    known = {key: totals[key] for key in ("activeCompanies", "previousActiveCompanies", "dau", "wau", "mau", "stickinessPct",
                                         "newCompanies", "activatedCompanies", "activityTracked")}
    known["current"] = {key: totals["current"][key] for key in metric_keys}
    known["previous"] = {key: totals["previous"][key] for key in metric_keys}
    known["userLifecycle"] = {key: totals["userLifecycle"][key] for key in LIFECYCLE_KEYS}
    known["companyLifecycle"] = {key: totals["companyLifecycle"][key] for key in LIFECYCLE_KEYS}
    return known


def delta(current, previous, points=False):
    """Change against the previous period: % (or percentage points); None when it cannot be computed."""
    if current is None or previous is None:
        return None
    if points:
        return round(current - previous, 1)
    if previous == 0:
        return None
    return round((current - previous) / previous * 100.0, 1)


def report_name(payload):
    start, end = date.fromisoformat(payload["date_from"]), date.fromisoformat(payload["date_to"])
    label = dict(PERIOD_TYPES)[payload["period_type"]]
    start_text = f"{start.day}. {start.month}." + (f" {start.year}" if start.year != end.year else "")
    return f"{label} {start_text} – {end.day}. {end.month}. {end.year} ({payload['environment']})"


def _parse_datetime(value):
    """ISO 8601 from the app (UTC, with Z) to the naive UTC datetime Odoo stores."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed
