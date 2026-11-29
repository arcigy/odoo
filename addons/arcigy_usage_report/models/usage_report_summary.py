"""Slovak, phone-readable rendering of a usage report: the form's summary and the short Discuss message."""

from markupsafe import Markup, escape

NBSP = " "
TABLE = Markup('<div style="overflow-x:auto"><table style="width:100%;border-collapse:collapse;font-size:13px">')
TABLE_END = Markup("</table></div>")
TH = 'style="text-align:{align};padding:4px 6px;border-bottom:2px solid #ccc;white-space:nowrap"'
TD = 'style="text-align:{align};padding:4px 6px;border-bottom:1px solid #eee{nowrap}"'
GOOD, BAD, NEUTRAL = "#1a7f37", "#cf222e", "#6e7781"

# (label, JSON key in totals.current/previous, decimals, better direction, is a percentage)
HEADLINE_ROWS = [
    ("Aktívni používatelia", "activeUsers", 0, "up", False),
    ("Hodiny v appke", "activeHours", 1, "up", False),
    ("Sedenia", "sessions", 0, "up", False),
    ("Priem. dĺžka sedenia (min)", "avgSessionMinutes", 1, None, False),
    ("Aktívne dni (súčet za ľudí)", "activeDays", 0, "up", False),
    ("Nové projekty", "projectsCreated", 0, "up", False),
    ("Upravené projekty", "projectsEdited", 0, "up", False),
    ("Dokončené zákazky", "projectsCompleted", 0, "up", False),
    ("Ponuky (PDF)", "offersGenerated", 0, "up", False),
    ("Odoslané ponuky", "offersSent", 0, "up", False),
    ("Medián hodín do 1. ponuky", "medianHoursToFirstOffer", 1, "down", False),
    ("Priem. minút na projekt", "avgActiveMinutesPerProject", 1, None, False),
    ("Spustenia nástrojov", "toolRuns", 0, "up", False),
    ("Úspešnosť nástrojov", "toolSuccessPct", 1, "up", True),
    ("Chyby na sedenie", "errorsPerSession", 2, "down", False),
    ("AI volania (MCP/REST)", "aiCalls", 0, "up", False),
    ("Úspešnosť AI", "aiSuccessPct", 1, "up", True),
]
LIFECYCLE_LABELS = [("new", "noví"), ("returning", "vracajúci sa"), ("resurrected", "znovu aktívni"), ("dormant", "odpadnutí")]


def fmt(value, digits=0, suffix=""):
    """Slovak number: decimal comma, non-breaking space for thousands; None → —."""
    if value is None:
        return "—"
    text = f"{value:,.{digits}f}".replace(",", NBSP).replace(".", ",")
    return text + suffix


def change(current, previous, pct=False):
    """(text, raw delta) of the change: % for counts, percentage points for percentages."""
    if current is None or previous is None:
        return "—", None
    if pct:
        value = round(current - previous, 1)
        unit = " p. b."
    elif previous == 0:
        return ("nové", 1) if current > 0 else ("= 0 %", 0)
    else:
        value = round((current - previous) / previous * 100.0, 1)
        unit = " %"
    if value == 0:
        return f"= 0{unit}", 0
    arrow = "↑" if value > 0 else "↓"
    number = fmt(abs(value), 1)
    return f"{arrow} {number[:-2] if number.endswith(',0') else number}{unit}", value


def _color(value, better):
    if value is None or not value or better is None:
        return NEUTRAL
    return GOOD if (value > 0) == (better == "up") else BAD


def _change_cell(current, previous, better, pct=False):
    text, value = change(current, previous, pct)
    return Markup('<span style="color:{};white-space:nowrap">{}</span>').format(_color(value, better), text)


def _head(*labels):
    cells = Markup("").join(
        Markup("<th {}>{}</th>").format(Markup(TH.format(align="left" if index == 0 else "right")), label)
        for index, label in enumerate(labels)
    )
    return Markup("<thead><tr>{}</tr></thead><tbody>").format(cells)


def _row(*cells):
    out = Markup("").join(
        Markup("<td {}>{}</td>").format(Markup(TD.format(align="left" if index == 0 else "right", nowrap="" if index == 0 else ";white-space:nowrap")), cell)
        for index, cell in enumerate(cells)
    )
    return Markup("<tr>{}</tr>").format(out)


def _table(head, rows):
    if not rows:
        return Markup('<p style="color:#6e7781">Žiadne údaje.</p>')
    return TABLE + head + Markup("").join(rows) + Markup("</tbody>") + TABLE_END


def _h(text):
    return Markup('<h4 style="margin:16px 0 6px">{}</h4>').format(text)


def value(record, field_name):
    """A stored number, or None when the app sent null (or the column does not apply to the line)."""
    if f"|{field_name}|" in (record.null_fields or "|"):
        return None
    return record[field_name]


def render_report_html(report):
    if report.state == "rejected":
        return Markup('<p style="color:#cf222e"><b>Report bol odmietnutý:</b> {}</p>').format(report.error or "")
    totals = report.totals_json or {}
    if not totals:
        return Markup("")
    current, previous = totals.get("current", {}), totals.get("previous", {})
    parts = [Markup('<div style="max-width:900px">')]
    parts.append(Markup("<p><b>{}</b><br/>Porovnanie s obdobím {} – {}</p>").format(
        report.name, _date(report.previous_date_from), _date(report.previous_date_to)))
    if not report.activity_tracked:
        parts.append(Markup(
            '<p style="background:#fff8c5;padding:6px 8px;border-radius:4px">Hodiny, sedenia a minúty na projekt sa '
            "v tomto období nemerali (sledovanie aktivity v appke ešte nebežalo). Prázdne hodnoty nie sú nula.</p>"))

    rows = []
    for label, key, digits, better, pct in HEADLINE_ROWS:
        suffix = " %" if pct else ""
        rows.append(_row(label, fmt(current.get(key), digits, suffix), fmt(previous.get(key), digits, suffix),
                         _change_cell(current.get(key), previous.get(key), better, pct)))
    rows.append(_row("Aktívne firmy", fmt(totals.get("activeCompanies")), fmt(totals.get("previousActiveCompanies")),
                     _change_cell(totals.get("activeCompanies"), totals.get("previousActiveCompanies"), "up")))
    parts.append(_h("Hlavné čísla (bez interných kont)"))
    parts.append(_table(_head("Ukazovateľ", "Teraz", "Predtým", "Zmena"), rows))

    users = totals.get("userLifecycle", {})
    companies = totals.get("companyLifecycle", {})
    parts.append(Markup('<p style="font-size:13px">DAU {} · WAU {} · MAU {} · Stickiness {}<br/>'
                        "Ľudia: {}<br/>Firmy: {}<br/>Nové firmy: {}, z nich aktivované (projekt + ponuka do 14 dní): {}</p>").format(
        fmt(totals.get("dau"), 1), fmt(totals.get("wau"), 0), fmt(totals.get("mau"), 0), fmt(totals.get("stickinessPct"), 1, " %"),
        " · ".join(f"{label} {fmt(users.get(key))}" for key, label in LIFECYCLE_LABELS),
        " · ".join(f"{label} {fmt(companies.get(key))}" for key, label in LIFECYCLE_LABELS),
        fmt(totals.get("newCompanies")), fmt(totals.get("activatedCompanies"))))

    lines = report.line_ids
    company_lines = lines.filtered(lambda line: line.line_type == "company")
    external = company_lines.filtered(lambda line: not line.internal)
    sort_field = "active_hours" if report.activity_tracked else "active_days"
    top = sorted(external, key=lambda line: (value(line, sort_field) or 0, line.active_days), reverse=True)[:10]
    parts.append(_h("Top firmy"))
    parts.append(_table(
        _head("Firma", "Aktívni", "Hodiny", "Zmena hodín", "Nové projekty", "Ponuky", "Úspešnosť nástrojov", "AI volania"),
        [_row(_company_name(line), fmt(line.active_users), fmt(value(line, "active_hours"), 1),
              _change_cell(value(line, "active_hours"), value(line, "prev_active_hours"), "up"),
              fmt(line.projects_created), fmt(line.offers_generated), fmt(value(line, "tool_success_pct"), 1, " %"),
              fmt(line.ai_calls)) for line in top]))

    tools = lines.filtered(lambda line: line.line_type == "tool")
    top_tools = sorted(tools, key=lambda line: line.runs, reverse=True)[:10]
    parts.append(_h("Najpoužívanejšie nástroje (top 10)"))
    parts.append(_table(_head("Nástroj", "Spustenia", "Úspešnosť", "Predtým", "Zmena"),
                        [_tool_row(line) for line in top_tools]))
    measured = [line for line in tools if line.runs >= 5 and value(line, "success_pct") is not None]
    worst = sorted(measured, key=lambda line: (value(line, "success_pct"), -line.runs))[:5]
    parts.append(_h("Najmenej úspešné nástroje (aspoň 5 spustení)"))
    parts.append(_table(_head("Nástroj", "Spustenia", "Úspešnosť", "Predtým", "Zmena"),
                        [_tool_row(line) for line in worst]))

    ai_tools = sorted(lines.filtered(lambda line: line.line_type == "ai_tool"), key=lambda line: line.runs, reverse=True)[:10]
    parts.append(_h("MCP a REST nástroje (top 10)"))
    parts.append(_table(
        _head("Nástroj", "Kanál", "Volania", "Úspešnosť", "p95 (ms)", "Zmena volaní"),
        [_row(line.name, (line.channel or "").upper(), fmt(line.runs), fmt(value(line, "success_pct"), 1, " %"),
              fmt(value(line, "p95_duration_ms")), _change_cell(line.runs, value(line, "prev_runs"), "up"))
         for line in ai_tools]))

    clients = sorted(lines.filtered(lambda line: line.line_type == "ai_client"), key=lambda line: line.runs, reverse=True)
    parts.append(_h("AI klienti"))
    parts.append(_table(
        _head("Aplikácia", "Volania", "Úspešnosť", "Ľudia", "Firmy", "Zmena volaní"),
        [_row(line.name, fmt(line.runs), fmt(value(line, "success_pct"), 1, " %"), fmt(line.users), fmt(line.companies),
              _change_cell(line.runs, value(line, "prev_runs"), "up")) for line in clients]))

    parts.append(_h("Kohorty (podiel ľudí aktívnych v ďalších týždňoch)"))
    parts.append(_table(
        _head("Prvý týždeň", "Ľudia", *[f"T{index}" for index in range(8)]),
        [_row(_date(cohort.week_start), fmt(cohort.size), *[fmt(value(cohort, f"pct_{index}"), 0, " %") for index in range(8)])
         for cohort in report.cohort_ids]))

    internal_companies = company_lines.filtered("internal")
    internal_users = lines.filtered(lambda line: line.line_type == "user" and line.internal)
    if internal_companies or internal_users:
        parts.append(Markup('<div style="font-size:12px;color:#57606a;margin-top:16px">'))
        parts.append(Markup("<b>Interné a testovacie kontá</b> (nie sú v súčtoch)"))
        parts.append(_table(
            _head("Konto", "Typ", "Aktívne dni", "Hodiny", "Nové projekty"),
            [_row(line.name, "firma" if line.line_type == "company" else "používateľ", fmt(line.active_days),
                  fmt(value(line, "active_hours"), 1), fmt(line.projects_created))
             for line in internal_companies | internal_users]))
        parts.append(Markup("</div>"))
    parts.append(Markup("</div>"))
    return Markup("").join(parts)


def _tool_row(line):
    return _row(line.name, fmt(line.runs), fmt(value(line, "success_pct"), 1, " %"), fmt(value(line, "prev_success_pct"), 1, " %"),
                _change_cell(value(line, "success_pct"), value(line, "prev_success_pct"), "up", pct=True))


def _company_name(line):
    if line.partner_id:
        return line.partner_id.display_name
    return Markup('{} <span style="color:#6e7781">({}, nespárovaná)</span>').format(line.name, line.client_key)


def _date(value):
    return f"{value.day}. {value.month}. {value.year}" if value else "—"


def render_channel_message(report):
    """Short Discuss message: headline numbers with changes and a link to the record."""
    totals = report.totals_json or {}
    current, previous = totals.get("current", {}), totals.get("previous", {})
    label = "Týždenný" if report.period_type == "week" else "Mesačný"

    def item(name, key, digits=0, pct=False):
        now = current.get(key)
        if now is None:
            return f"{name}: nemerané"
        text, _value = change(now, previous.get(key), pct)
        return f"{name}: {fmt(now, digits, ' %' if pct else '')} ({text})"

    items = [
        item("Hodiny v appke", "activeHours", 1),
        item("Aktívni používatelia", "activeUsers"),
        f"Aktívne firmy: {fmt(totals.get('activeCompanies'))}",
        item("Nové projekty", "projectsCreated"),
        item("Ponuky", "offersGenerated"),
        item("Úspešnosť nástrojov", "toolSuccessPct", 1, pct=True),
        item("AI volania", "aiCalls"),
    ]
    return Markup('<p>📊 <b>{} report používania appky</b> – {}</p><p>{}</p><p><a href="/odoo/arcigy.usage.report/{}">Otvoriť report →</a></p>').format(
        label, report.name, " · ".join(items), report.id)
