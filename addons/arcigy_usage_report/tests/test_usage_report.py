import json

from odoo import Command, fields
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged
from odoo.tools.misc import file_path


def example_report():
    """The weekly report as the app sends it (kitchen app: src/core/usage-report/usage-report-types.ts)."""
    with open(file_path("arcigy_usage_report/tests/fixtures/usage-report.v1.example.json"), encoding="utf-8") as handle:
        return json.load(handle)


@tagged("post_install", "-at_install")
class TestUsageReport(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Partner = cls.env["res.partner"]
        cls.delfi = Partner.create({"name": "DELFI s.r.o.", "is_company": True, "arcigy_client_key": "client_delfi"})
        cls.ales = Partner.create({"name": "Aleš Novák", "parent_id": cls.delfi.id, "type": "contact", "arcigy_user_key": "client_delfi:u1"})
        # Same user key under another company must not be matched to a DELFI line.
        cls.other = Partner.create({"name": "Iná firma", "is_company": True, "arcigy_client_key": "client_other"})
        cls.ingest_user = cls.env["res.users"].create({
            "name": "Arcigy usage ingest", "login": "arcigy-usage-ingest-test",
            "group_ids": [Command.set([cls.env.ref("base.group_portal").id, cls.env.ref("arcigy_client_crm.group_crm_ingest").id])],
        })
        cls.plain_user = cls.env["res.users"].create({
            "name": "Bežný používateľ", "login": "arcigy-usage-plain-test",
            "group_ids": [Command.set([cls.env.ref("base.group_user").id])],
        })
        cls.manager = cls.env["res.users"].create({
            "name": "Správca klientov", "login": "arcigy-usage-manager-test",
            "group_ids": [Command.set([cls.env.ref("base.group_user").id, cls.env.ref("arcigy_client_crm.group_crm_manager").id])],
        })
        cls.channel = cls.env["discuss.channel"].create({"name": "ranný-prehľad", "channel_type": "channel"})
        cls.Report = cls.env["arcigy.usage.report"]

    def ingest(self, payload, user=None):
        return self.Report.with_user(user or self.ingest_user).arcigy_ingest(payload)

    def channel_messages(self):
        return self.env["mail.message"].search([("model", "=", "discuss.channel"), ("res_id", "=", self.channel.id),
                                                ("message_type", "=", "comment")])

    def lines(self, report, line_type):
        return report.line_ids.filtered(lambda line: line.line_type == line_type)

    def test_weekly_report_is_applied_with_matched_partner_and_contact(self):
        result = self.ingest(example_report())
        self.assertEqual((result["ok"], result["state"], result["replayed"]), (True, "applied", False))
        report = self.Report.browse(result["report"])
        self.assertEqual(report.name, "Týždeň 23. 11. – 29. 11. 2026 (prod)")
        self.assertEqual((report.period_type, report.date_from, report.previous_date_to),
                         ("week", fields.Date.to_date("2026-11-23"), fields.Date.to_date("2026-11-22")))
        self.assertEqual((report.active_users, report.active_companies, report.projects_created, report.ai_calls), (3, 2, 4, 140))
        self.assertAlmostEqual(report.active_hours, 14.5)
        self.assertAlmostEqual(report.prev_active_hours, 12.0)
        self.assertAlmostEqual(report.active_hours_delta_pct, 20.8)
        self.assertAlmostEqual(report.projects_created_delta_pct, 100.0)
        self.assertAlmostEqual(report.tool_success_delta_pts, 1.2)
        self.assertAlmostEqual(report.stickiness_pct, 53.3)
        self.assertEqual((report.users_new, report.users_returning, report.users_dormant), (1, 2, 1))
        self.assertEqual(report.null_fields, "|")

        companies = self.lines(report, "company")
        self.assertEqual(len(companies), 3)
        delfi = companies.filtered(lambda line: line.client_key == "client_delfi")
        self.assertEqual(delfi.partner_id, self.delfi)
        self.assertEqual((delfi.active_users, delfi.users_total, delfi.prev_active_users), (2, 3, 2))
        self.assertAlmostEqual(delfi.active_hours, 11.0)
        stobi = companies.filtered(lambda line: line.client_key == "client_stobi")
        self.assertFalse(stobi.partner_id, "an unknown company keeps its key and is not invented in Odoo")
        self.assertEqual(stobi.name, "STOBI nábytok")
        self.assertIn("|median_hours_to_first_offer|", stobi.null_fields)
        self.assertTrue(companies.filtered(lambda line: line.client_key == "client_arcigy").internal)

        users = self.lines(report, "user")
        self.assertEqual(len(users), 4)
        ales = users.filtered(lambda line: line.user_key == "client_delfi:u1")
        self.assertEqual((ales.contact_id, ales.partner_id, ales.role), (self.ales, self.delfi, "administrator"))
        bea = users.filtered(lambda line: line.user_key == "client_delfi:u2")
        self.assertFalse(bea.contact_id)
        self.assertEqual(bea.name, "Bea")

        tools = self.lines(report, "tool")
        self.assertEqual(len(tools), 7)
        dxf = tools.filtered(lambda line: line.name == "drawing.export.dxf")
        self.assertIn("|prev_success_pct|", dxf.null_fields)
        mcp = self.lines(report, "ai_tool")
        self.assertEqual(set(mcp.mapped("channel")), {"mcp", "rest"})
        self.assertEqual(sorted(self.lines(report, "ai_client").mapped("name")), ["ChatGPT", "Claude"])
        self.assertEqual(len(report.cohort_ids), 3)
        first = report.cohort_ids.sorted("week_start")[0]
        self.assertEqual((first.size, first.pct_3), (2, 50.0))
        self.assertIn("|pct_4|", first.null_fields)

        html = str(report.summary_html)
        self.assertIn("Hlavné čísla", html)
        self.assertIn("↑ 20,8 %", html)
        self.assertIn("DELFI s.r.o.", html)
        self.assertIn("STOBI nábytok", html)
        self.assertIn("Interné a testovacie kontá", html)
        worst = html.split("Najmenej úspešné nástroje")[1].split("MCP a REST")[0]
        self.assertIn("board.edit.outline", worst)
        self.assertNotIn("drawing.export.dxf", worst, "tools with fewer than 5 runs are not ranked as worst")
        top_companies = html.split("Top firmy")[1].split("Najpoužívanejšie")[0]
        self.assertNotIn("Arcigy (interné)", top_companies, "internal companies stay out of the top list")

    def test_replay_is_idempotent(self):
        first = self.ingest(example_report())
        again = self.ingest(example_report())
        self.assertEqual((again["ok"], again["replayed"], again["report"]), (True, True, first["report"]))
        self.assertEqual(self.Report.search_count([]), 1)
        self.assertEqual(self.env["arcigy.usage.report.line"].search_count([]), 3 + 4 + 7 + 3 + 2)
        self.assertEqual(len(self.channel_messages()), 1)

    def test_changed_payload_replaces_lines_without_posting_again(self):
        first = self.ingest(example_report())
        fixed = example_report()
        fixed["generated_at"] = "2026-11-30T06:00:00.000Z"
        fixed["tools"] = fixed["tools"][:2]
        fixed["tools"][0]["runs"] = 999
        fixed["totals"]["current"]["projectsCreated"] = 6
        result = self.ingest(fixed)
        self.assertEqual((result["ok"], result["replaced"], result["report"]), (True, True, first["report"]))
        report = self.Report.browse(result["report"])
        self.assertEqual(self.Report.search_count([]), 1)
        self.assertEqual(report.projects_created, 6)
        tools = self.lines(report, "tool")
        self.assertEqual(len(tools), 2)
        self.assertEqual(tools.filtered(lambda line: line.name == "kitchen.module.resize").runs, 999)
        self.assertEqual(len(self.channel_messages()), 1, "a recomputed report is not announced again")

    def test_older_copy_never_overwrites_a_recomputed_report(self):
        fixed = example_report()
        fixed["generated_at"] = "2026-11-30T06:00:00.000Z"
        fixed["totals"]["current"]["projectsCreated"] = 6
        self.ingest(fixed)
        result = self.ingest(example_report())
        self.assertTrue(result.get("ignored_older"))
        self.assertEqual(self.Report.search([]).projects_created, 6)

    def test_invalid_payloads_are_rejected_and_recorded(self):
        def broken(change):
            payload = example_report()
            change(payload)
            return payload

        cases = {
            "schema_version": broken(lambda p: p.update(schema_version=2)),
            "period_type": broken(lambda p: p.update(period_type="day")),
            "date_from": broken(lambda p: p.update(date_from="2026-13-01")),
            "activeUsers is missing": broken(lambda p: p["totals"]["current"].pop("activeUsers")),
            "must not be negative": broken(lambda p: p["tools"][0].update(runs=-1)),
            "must be finite": broken(lambda p: p["totals"].update(dau=float("inf"))),
            "percentage": broken(lambda p: p["tools"][0].update(successPct=140)),
            "at most 500": broken(lambda p: p.update(companies=p["companies"] * 200)),
            "must be a number": broken(lambda p: p["users"][0]["current"].update(activeHours="8")),
            "previous period": broken(lambda p: p.update(previous_date_to="2026-11-23")),
            "channel": broken(lambda p: p["aiTools"][0].update(channel="grpc")),
        }
        for expected, payload in cases.items():
            with self.subTest(expected):
                result = self.ingest(payload)
                self.assertFalse(result["ok"])
                self.assertEqual(result["state"], "rejected")
                self.assertIn(expected, result["error"])
                record = self.Report.browse(result["report"])
                self.assertEqual((record.state, record.report_id), ("rejected", False))
                self.assertIn(expected, record.error)
        self.assertFalse(self.ingest("not an object")["ok"])
        self.assertEqual(self.Report.search_count([("state", "=", "applied")]), 0)
        self.assertEqual(self.env["arcigy.usage.report.line"].search_count([]), 0)
        self.assertEqual(len(self.channel_messages()), 0)
        # The same broken payload again is not stored twice, and a fixed report with the same id is accepted.
        self.ingest(cases["schema_version"])
        self.assertEqual(self.Report.search_count([("state", "=", "rejected")]), len(cases) + 1)
        self.assertTrue(self.ingest(example_report())["ok"])

    def test_unknown_extra_keys_are_tolerated(self):
        payload = example_report()
        payload["future_section"] = {"x": 1}
        payload["totals"]["current"]["futureMetric"] = 5
        payload["tools"][0]["futureColumn"] = "y"
        result = self.ingest(payload)
        self.assertTrue(result["ok"])
        report = self.Report.browse(result["report"])
        self.assertNotIn("futureMetric", report.totals_json["current"])

    def test_ingest_group_is_required_and_cannot_write_directly(self):
        with self.assertRaises(AccessError):
            self.ingest(example_report(), user=self.plain_user)
        with self.assertRaises(AccessError):
            self.Report.with_user(self.ingest_user).create({"name": "x", "null_fields": "|"})
        result = self.ingest(example_report())
        with self.assertRaises(AccessError):
            self.Report.with_user(self.ingest_user).browse(result["report"]).write({"name": "y"})
        with self.assertRaises(AccessError):
            self.env["arcigy.usage.report.line"].with_user(self.ingest_user).search([])

    def test_only_managers_read_reports_and_user_lines(self):
        self.ingest(example_report())
        with self.assertRaises(AccessError):
            self.Report.with_user(self.plain_user).search([])
        with self.assertRaises(AccessError):
            self.env["arcigy.usage.report.line"].with_user(self.plain_user).search([("line_type", "=", "user")])
        lines = self.env["arcigy.usage.report.line"].with_user(self.manager).search([("line_type", "=", "user")])
        self.assertEqual(len(lines), 4)
        self.assertTrue(self.Report.with_user(self.manager).search([]).summary_html)

    def test_channel_post_only_for_configured_environments(self):
        result = self.ingest(example_report())
        messages = self.channel_messages()
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages.author_id, self.env.ref("base.partner_root"))
        body = str(messages.body)
        self.assertIn("Týždenný report používania appky", body)
        self.assertIn("Hodiny v appke: 14,5 (↑ 20,8 %)", body)
        self.assertIn(f"/odoo/arcigy.usage.report/{result['report']}", body)

        develop = example_report()
        develop.update(environment="develop", report_id="develop:week:2026-11-23")
        self.assertTrue(self.ingest(develop)["ok"])
        self.assertEqual(len(self.channel_messages()), 1, "develop reports are stored but not announced by default")

        self.env["ir.config_parameter"].sudo().set_param("arcigy_usage_report.post_environments", "prod, develop")
        develop_month = example_report()
        develop_month.update(environment="develop", report_id="develop:month:2026-11", period_type="month",
                             date_from="2026-11-01", date_to="2026-11-30", previous_date_from="2026-10-01",
                             previous_date_to="2026-10-31")
        result = self.ingest(develop_month)
        self.assertEqual(self.Report.browse(result["report"]).name, "Mesiac 1. 11. – 30. 11. 2026 (develop)")
        self.assertEqual(len(self.channel_messages()), 2)

    def test_missing_channel_is_skipped(self):
        self.env["ir.config_parameter"].sudo().set_param("arcigy_usage_report.channel", "neexistuje")
        result = self.ingest(example_report())
        self.assertTrue(result["ok"])
        self.assertEqual(len(self.channel_messages()), 0)

    def test_null_metrics_stay_empty(self):
        payload = example_report()
        for metrics in [payload["totals"]["current"], payload["totals"]["previous"]] + [
                line[period] for line in payload["companies"] + payload["users"] for period in ("current", "previous")]:
            metrics.update(activeHours=None, sessions=None, avgSessionMinutes=None, avgActiveMinutesPerProject=None,
                           errorsPerSession=None)
        payload["totals"]["activityTracked"] = False
        report = self.Report.browse(self.ingest(payload)["report"])
        self.assertFalse(report.activity_tracked)
        for name in ("active_hours", "sessions", "prev_active_hours", "active_hours_delta_pct", "errors_per_session"):
            self.assertIn(f"|{name}|", report.null_fields)
        self.assertNotIn("|active_users|", report.null_fields)
        self.env.flush_all()
        self.env.cr.execute("SELECT active_hours, sessions, active_hours_delta_pct FROM arcigy_usage_report WHERE id = %s", [report.id])
        self.assertEqual(self.env.cr.fetchone(), (None, None, None), "null is stored as NULL, never as 0")
        line = self.lines(report, "company").filtered(lambda line: line.client_key == "client_delfi")
        self.assertIn("|active_hours|", line.null_fields)
        self.env.cr.execute("SELECT active_hours, active_users FROM arcigy_usage_report_line WHERE id = %s", [line.id])
        self.assertEqual(self.env.cr.fetchone(), (None, 2))
        html = str(report.summary_html)
        self.assertIn("sa v tomto období nemerali", html)
        hours_row = html.split("Hodiny v appke</td>")[1].split("</tr>")[0]
        self.assertEqual(hours_row.count(">—<"), 3, "now, before and change are empty, not 0")
        self.assertIn("Hodiny v appke: nemerané", str(self.channel_messages().body))
