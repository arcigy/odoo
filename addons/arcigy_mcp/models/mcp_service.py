"""The tools Claude uses on Odoo. Everything runs as the signed-in user, with that user's rights.

Sensitive actions (posting an invoice, anything that sends an e-mail or message outside the company, deleting or
archiving, settings and users) are never done directly: the tool returns a preview and a code, and only
``odoo_potvrd`` with that code, after the owner's explicit yes, runs it. Besides the static rules below, every
unconfirmed write runs inside a savepoint with outgoing mail held; if it would e-mail someone outside the company or
change which invoices are posted, it is rolled back and becomes a confirmation request too.
"""
import base64
import json
import logging
import re
import time
from datetime import date, datetime

from dateutil.relativedelta import relativedelta
from markupsafe import Markup, escape

from odoo import api, fields, models
from odoo.exceptions import AccessError, MissingError, UserError, ValidationError
from odoo.service.model import get_public_method
from odoo.tools import html2plaintext

from .mcp_log import short_json

_logger = logging.getLogger(__name__)

MAX_LIMIT = 200
MAX_IDS = 100
MAX_OUTPUT = 90000
MAX_TEXT_FIELD = 3000
MAX_BINARY_READ = 4 * 1024 * 1024
MAX_UPLOAD = 15 * 1024 * 1024

# Never reachable through MCP: the connector's own tokens and the users' keys and second factors.
BLOCKED_MODELS = {
    "arcigy.mcp.client", "arcigy.mcp.code", "arcigy.mcp.token", "arcigy.mcp.pending",
    "res.users.apikeys", "res.users.apikeys.description", "res.users.identitycheck",
    "auth_totp.device", "auth.passkey.key", "res.device", "res.device.log", "res.users.deletion",
}
# Settings, users and rights, accounting entries, mail machinery: create/write/actions wait for the owner.
SENSITIVE_PREFIXES = (
    "ir.", "res.users", "res.groups", "res.company", "res.config", "res.lang", "res.currency", "base.",
    "account.move", "account.payment", "account.journal", "account.account", "account.tax", "account.fiscal",
    "account.bank", "account.reconcile", "account.full.reconcile", "account.partial.reconcile",
    "res.partner.bank", "payment.", "mail.mail", "mail.message", "mail.template", "mail.compose", "mail.alias",
    "mail.followers", "fetchmail.", "mailing.", "sms.", "digest.", "iap.", "auth_", "web_tour.",
    "arcigy.invoice.archive", "arcigy.mcp.",
)
SENSITIVE_METHOD = re.compile(
    r"(send|sent|post|mail|queue|schedule|invite|unlink|archive|active|password|install|upgrade|"
    r"cancel|draft|reverse|refund|reconcile|payment|delete|purge|impersonate|signup|grant|revoke|"
    r"share|publish|portal|sms|whatsapp|validate)", re.I)
NEVER_METHODS = {
    "sudo", "with_user", "with_context", "with_env", "with_company", "with_prefetch", "browse", "exists",
    "ensure_one", "write", "create", "read", "search", "search_read", "search_count", "search_fetch", "name_search",
    "export_data", "load", "copy_data", "fields_get", "read_group", "web_save", "web_read", "web_search_read",
    "invalidate_recordset", "invalidate_model", "flush_model", "flush_recordset", "init", "toggle_active",
}
SECRET_FIELD = re.compile(
    r"(passw|secret|token|api_?key|apikey|private_?key|smtp_pass|totp|signup_|acc_number|sanitized_acc|iban|"
    r"access_key|credential|_hash$|^hash)", re.I)
SKIP_DEFAULT_FIELDS = {
    "message_ids", "website_message_ids", "message_follower_ids", "message_partner_ids", "activity_ids",
    "rating_ids", "message_attachment_count", "access_url", "access_warning", "__last_update",
}
SAFE_PARAM_PREFIXES = ("web.base.url", "mail.catchall.domain", "mail.default.from", "base_setup.", "crm.", "project.", "account.", "hr.")
CONTEXT_KEYS = re.compile(r"^(default_[a-z0-9_]+|active_id|active_ids|active_model)$")

# What the owner sees as areas of his Odoo; models that are not installed are skipped.
AREAS = [
    ("Klienti a kontakty", ["res.partner"]),
    ("CRM – príležitosti a leady", ["crm.lead", "crm.stage", "crm.team", "crm.tag"]),
    ("Faktúry a účtovníctvo", ["account.move", "account.move.line", "account.payment", "account.journal",
                               "account.account", "account.tax", "arcigy.invoice.archive"]),
    ("Discuss, správy a aktivity", ["discuss.channel", "mail.message", "mail.activity"]),
    ("Projekty a úlohy (aj bug reporty z appky a Rozhodnutia vlastníka)",
     ["project.project", "project.task", "project.task.type", "project.tags"]),
    ("Kalendár", ["calendar.event"]),
    ("Zamestnanci a výdavky", ["hr.employee", "hr.department", "hr.expense", "hr.expense.sheet"]),
    ("E-mail kampane", ["mailing.mailing", "mailing.list", "mailing.contact"]),
    ("Arcigy klienti – metriky a používanie appky",
     ["arcigy.client.metric.monthly", "arcigy.client.user.monthly", "arcigy.usage.report"]),
    ("SaaS prehľad (develop/main)", ["saas.environment", "saas.incident", "saas.alert", "saas.release",
                                     "saas.tenant", "saas.implementation.plan.item"]),
    ("Otázky z Claude chatov", ["arcigy.claude.ask"]),
    ("Geotherm", ["geotherm.chatbot.session", "geotherm.pricebook.product"]),
    ("Produkty", ["product.template", "product.product"]),
    ("Prílohy", ["ir.attachment"]),
    ("Denník Claude MCP", ["arcigy.mcp.log"]),
]


class ToolError(Exception):
    """A plain message for Claude (bad input, missing record)."""


class NeedsConfirmation(Exception):
    def __init__(self, reason, preview):
        super().__init__(reason)
        self.reason = reason
        self.preview = preview


def _obj(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


S_MODEL = {"type": "string", "description": "Technický názov modelu, napr. res.partner, crm.lead, project.task, account.move."}
S_IDS = {"type": "array", "items": {"type": "integer"}, "description": "ID záznamov."}
S_VALUES = {"type": "object", "description": "Hodnoty polí: many2one = id, many2many/one2many = zoznam príkazov Odoo, "
                                             "napr. [[6, 0, [ids]]] alebo [[0, 0, {…}]]."}
S_CONTEXT = {"type": "object", "description": "Voliteľný kontext pre sprievodcov: len kľúče default_*, active_id, active_ids, active_model."}

TOOLS = [
    {
        "name": "odoo_prehlad",
        "title": "Prehľad Odoo: oblasti, modely, polia a tlačidlá",
        "description": "Bez parametrov: oblasti firemného Odoo s hlavnými modelmi a počtom záznamov. "
                       "S 'model': polia modelu (typ, väzba, povinné) a tlačidlá z formulára, ktoré vie spustiť odoo_akcia. "
                       "S 'hladaj_model': nájde technický názov modelu podľa textu (napr. 'výdavok').",
        "inputSchema": _obj({
            "model": S_MODEL,
            "hladaj_model": {"type": "string", "description": "Text na hľadanie modelu podľa názvu."},
        }),
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "odoo_hladaj",
        "title": "Hľadať záznamy v Odoo",
        "description": "Hľadá záznamy ľubovoľného modelu (doména Odoo), vráti vybrané polia, alebo len počet, "
                       "alebo súčty po skupinách. Príklad domény: [[\"is_company\",\"=\",true],[\"name\",\"ilike\",\"delfi\"]].",
        "inputSchema": _obj({
            "model": S_MODEL,
            "domena": {"type": "array", "description": "Doména Odoo; prázdna = všetko.", "default": []},
            "polia": {"type": "array", "items": {"type": "string"}, "description": "Polia na vrátenie; bez nich polia zo zoznamu."},
            "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": MAX_LIMIT},
            "offset": {"type": "integer", "default": 0, "minimum": 0},
            "poradie": {"type": "string", "description": "Napr. 'create_date desc'."},
            "len_pocet": {"type": "boolean", "default": False},
            "zoskupit": {"type": "array", "items": {"type": "string"}, "description": "Zoskupiť podľa polí, napr. ['stage_id'] alebo ['invoice_date:month']."},
            "sucty": {"type": "array", "items": {"type": "string"}, "description": "Pri zoskupení: napr. ['amount_total:sum']."},
        }, ["model"]),
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "odoo_citaj",
        "title": "Čítať záznamy s históriou a prílohami",
        "description": "Prečíta záznamy podľa ID (bez 'polia' tie, ktoré vidno vo formulári). Voliteľne pridá poslednú históriu "
                       "(správy, poznámky, zmeny), otvorené aktivity a zoznam príloh.",
        "inputSchema": _obj({
            "model": S_MODEL, "ids": S_IDS,
            "polia": {"type": "array", "items": {"type": "string"}},
            "historia": {"type": "integer", "default": 0, "minimum": 0, "maximum": 50, "description": "Koľko posledných správ histórie pridať."},
            "prilohy": {"type": "boolean", "default": False},
        }, ["model", "ids"]),
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "odoo_vytvor",
        "title": "Vytvoriť záznam",
        "description": "Vytvorí záznam (napr. kontakt, príležitosť, úlohu, udalosť v kalendári, sprievodcu). "
                       "Pri nastaveniach, používateľoch, účtovných záznamoch alebo ak by z toho išiel e-mail von, "
                       "vráti náhľad a kód na potvrdenie. Faktúry klientom Arcigy vytváraj cez arcigy_faktura.",
        "inputSchema": _obj({"model": S_MODEL, "hodnoty": S_VALUES, "kontext": S_CONTEXT}, ["model", "hodnoty"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    {
        "name": "odoo_uprav",
        "title": "Upraviť záznamy",
        "description": "Zmení polia záznamov. Archivácia (active=false), nastavenia, používatelia a účtovné záznamy "
                       "čakajú na potvrdenie vlastníka (vráti náhľad a kód).",
        "inputSchema": _obj({"model": S_MODEL, "ids": S_IDS, "hodnoty": S_VALUES, "kontext": S_CONTEXT}, ["model", "ids", "hodnoty"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    {
        "name": "odoo_akcia",
        "title": "Spustiť tlačidlo / metódu na zázname",
        "description": "Spustí verejnú metódu (tlačidlo formulára) na záznamoch, napr. crm.lead action_set_won, alebo "
                       "potvrdenie sprievodcu. Mazanie (unlink), archivácia, posielanie, zaúčtovanie a nastavenia "
                       "vrátia náhľad a kód na potvrdenie. Názvy tlačidiel ukáže odoo_prehlad s 'model'.",
        "inputSchema": _obj({
            "model": S_MODEL, "ids": S_IDS,
            "metoda": {"type": "string"},
            "parametre": {"type": "object", "description": "Voliteľné pomenované parametre metódy."},
            "kontext": S_CONTEXT,
        }, ["model", "ids", "metoda"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
    {
        "name": "odoo_poznamka",
        "title": "Interná poznámka alebo aktivita na zázname",
        "description": "Pridá do histórie záznamu internú poznámku (nikto mimo firmy ju nedostane) a/alebo naplánuje "
                       "aktivitu (úlohu s termínom) pre používateľa. Text môže mať **tučné** a odrážky '- '.",
        "inputSchema": _obj({
            "model": S_MODEL, "id": {"type": "integer"},
            "text": {"type": "string"},
            "aktivita": _obj({
                "nazov": {"type": "string"},
                "termin": {"type": "string", "description": "RRRR-MM-DD"},
                "pouzivatel_id": {"type": "integer", "description": "Komu; predvolene ty."},
                "typ": {"type": "string", "description": "XML id typu aktivity, predvolene mail.mail_activity_data_todo."},
            }, ["nazov"]),
        }, ["model", "id"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    {
        "name": "odoo_kanal",
        "title": "Discuss: čítať alebo písať do interného kanála",
        "description": "Bez 'kanal': zoznam kanálov. S 'kanal' bez 'text': posledné správy. S 'text': pošle správu "
                       "do interného kanála (napr. financie, predaj, podpora). Kanál s ľuďmi mimo firmy čaká na potvrdenie.",
        "inputSchema": _obj({
            "kanal": {"type": "string", "description": "Názov alebo ID kanála."},
            "text": {"type": "string"},
            "pocet": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
        }),
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    {
        "name": "odoo_priloha",
        "title": "Prílohy: prečítať alebo nahrať",
        "description": "akcia='citaj': obsah prílohy podľa ID (obrázok sa ukáže, text ako text, ostatné base64). "
                       "akcia='nahraj': priloží súbor (base64) k záznamu.",
        "inputSchema": _obj({
            "akcia": {"type": "string", "enum": ["citaj", "nahraj"]},
            "priloha_id": {"type": "integer"},
            "model": S_MODEL, "id": {"type": "integer"},
            "nazov": {"type": "string"},
            "obsah_base64": {"type": "string"},
            "mimetype": {"type": "string"},
        }, ["akcia"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    {
        "name": "arcigy_klient",
        "title": "Arcigy klient: prehľad",
        "description": "Bez 'klient': všetci klienti Arcigy s MRR a dlhmi. S 'klient' (názov alebo ID): zmluva, MRR, "
                       "automatická fakturácia, dlhy, posledné faktúry, používanie appky, otvorené hlásenia a aktivity.",
        "inputSchema": _obj({"klient": {"type": "string"}}),
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "arcigy_faktura",
        "title": "Arcigy faktúra: návrh, zaúčtovanie, poslanie",
        "description": "akcia='navrh': návrh faktúry klientovi cez sprievodcu Vystaviť faktúru (pravidlo 1 faktúra za mesiac, "
                       "mesiac 'RRRR-MM', voliteľne jednorazovy_poplatok). akcia='zauctuj': zaúčtuje návrh (spotrebuje ďalšie "
                       "číslo v rade) – vždy cez potvrdenie. akcia='posli': pošle zaúčtovanú faktúru klientovi schválenou "
                       "šablónou Arcigy s PDF – vždy cez potvrdenie.",
        "inputSchema": _obj({
            "akcia": {"type": "string", "enum": ["navrh", "zauctuj", "posli"]},
            "klient_id": {"type": "integer"},
            "mesiac": {"type": "string", "description": "RRRR-MM, za ktorý mesiac je mesačný poplatok."},
            "mesacny_poplatok": {"type": "boolean", "default": True},
            "suma_mesacne": {"type": "number", "description": "Inak MRR z karty klienta."},
            "jednorazovy_poplatok": {"type": "number", "description": "Suma jednorazového poplatku, ak ho fakturovať."},
            "datum_vystavenia": {"type": "string", "description": "RRRR-MM-DD, predvolene dnes."},
            "faktura_id": {"type": "integer"},
        }, ["akcia"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
    {
        "name": "odoo_potvrd",
        "title": "Vykonať potvrdenú citlivú akciu",
        "description": "Vykoná akciu, ktorú iný nástroj pripravil s kódom na potvrdenie. Volaj LEN potom, čo si vlastníkovi "
                       "ukázal náhľad a on v tomto chate výslovne napísal áno. Kód platí 30 minút a raz.",
        "inputSchema": _obj({"kod": {"type": "string"}}, ["kod"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
]

INSTRUCTIONS = (
    "Firemné Odoo Arcigy (Odoo 19). Konáš pod kontom používateľa, ktorý connector povolil, s jeho právami; "
    "každé volanie sa zapisuje do denníka Claude MCP v Odoo. Píš po slovensky a stručne.\n"
    "- Najprv odoo_prehlad (oblasti) alebo odoo_prehlad s model (polia, tlačidlá), potom odoo_hladaj / odoo_citaj.\n"
    "- Citlivé akcie (zaúčtovanie faktúry, e-mail alebo správa mimo firmy, mazanie a archivácia, nastavenia, používatelia "
    "a práva) vrátia 'potrebne_potvrdenie' s náhľadom a kódom. Náhľad ukáž vlastníkovi a odoo_potvrd zavolaj až po jeho "
    "výslovnom áno v chate; bez neho nikdy.\n"
    "- Faktúry klientom Arcigy len cez arcigy_faktura: klient má za mesiac jednu faktúru, čísla idú bez medzier, "
    "e-mail k faktúre má schválený text. Faktúru v produkcii nikdy nezaúčtuj ani nepošli bez áno.\n"
    "- Bug reporty a želania z Arcigy appky sú úlohy (project.task) v projekte 'Arcigy Kitchen Feedback' (typ v poli "
    "arcigy_kind, klient v arcigy_partner_id); Rozhodnutia vlastníka sú úlohy v projekte 'Rozhodnutia vlastníka' "
    "(Hotovo = áno); agenti píšu do kanálov Discuss (#financie, #predaj, #podpora…).\n"
    "- Heslá, kľúče, tokeny a čísla účtov MCP nevracia; nežiadaj ich a nepíš ich do chatu."
)


class ArcigyMcpService(models.AbstractModel):
    _name = "arcigy.mcp.service"
    _description = "Claude MCP – nástroje"

    # ------------------------------------------------------------------ entry point
    @api.model
    def tool_definitions(self):
        return TOOLS

    @api.model
    def call_tool(self, name, arguments, token=None):
        """Run one tool; returns the MCP CallToolResult. Never raises for tool problems."""
        started = time.monotonic()
        arguments = arguments if isinstance(arguments, dict) else {}
        handler = getattr(self, "_tool_%s" % name, None) if name in {t["name"] for t in TOOLS} else None
        log = {
            "user_id": self.env.uid, "tool": name, "arguments": self._log_arguments(arguments),
            "client_name": token.client_id.name if token else False,
            "model_name": arguments.get("model") or False,
            "record_ids": self._record_ref(arguments),
        }
        is_error = False
        content = None
        try:
            if not handler:
                raise ToolError("Neznámy nástroj %s." % name)
            payload = self._run(name, handler, arguments, confirmed=False)
            if isinstance(payload, list):  # ready MCP content (images)
                content, payload = payload, {"obsah": "%d položiek" % len(payload)}
            status = "ok"
        except NeedsConfirmation as need:
            pending = self.env["arcigy.mcp.pending"].open_request(name, arguments, need.preview, need.reason)
            payload = {
                "potrebne_potvrdenie": True,
                "kod": pending.code,
                "dovod": need.reason,
                "nahlad": need.preview,
                "pokyn": "Ukáž vlastníkovi náhľad. Až keď v chate výslovne napíše áno, zavolaj odoo_potvrd s kódom %s. "
                         "Kód platí 30 minút." % pending.code,
            }
            status = "pending"
        except (ToolError, UserError, ValidationError, AccessError, MissingError, ValueError, KeyError, TypeError) as error:
            payload = {"chyba": self._error_text(error)}
            status, is_error = "error", True
        except Exception as error:  # noqa: BLE001 – a broken call must still answer Claude and be journaled
            _logger.exception("Claude MCP tool %s failed", name)
            payload = {"chyba": "Interná chyba Odoo: %s" % self._error_text(error)}
            status, is_error = "error", True
        log.update(status=status, result=payload, duration_ms=int((time.monotonic() - started) * 1000))
        self.env["arcigy.mcp.log"].write_entry(log)
        return {"content": content or [{"type": "text", "text": self._dump(payload)}], "isError": is_error}

    def _run(self, name, handler, arguments, confirmed):
        """Each call in its own savepoint; unconfirmed writes are checked for e-mails out and posted invoices."""
        service = self if confirmed else self.with_context(arcigy_mcp_hold_mail=True)
        with self.env.cr.savepoint():
            before = self._snapshot() if not confirmed else None
            result = handler.__get__(service)(arguments, confirmed=confirmed)
            if before is not None:
                self._check_side_effects(before, name, arguments)
        return result

    @api.model
    def confirm(self, code, token=None):
        """odoo_potvrd: run a prepared sensitive action once, as the user who prepared it."""
        started = time.monotonic()
        pending, problem = self.env["arcigy.mcp.pending"].find_open(code)
        log = {"user_id": self.env.uid, "tool": "odoo_potvrd", "arguments": {"kod": code},
               "client_name": token.client_id.name if token else False}
        if problem:
            log.update(status="error", result={"chyba": problem})
            self.env["arcigy.mcp.log"].write_entry(log)
            return {"content": [{"type": "text", "text": self._dump({"chyba": problem})}], "isError": True}
        arguments = json.loads(pending.arguments)
        handler = getattr(self, "_tool_%s" % pending.tool)
        log.update(model_name=arguments.get("model") or False, record_ids=self._record_ref(arguments))
        try:
            payload = self._run(pending.tool, handler, arguments, confirmed=True)
            pending.write({"state": "done", "result": short_json(payload)})
            status, is_error = "confirmed", False
            payload = {"vykonane": True, "akcia": pending.preview, "vysledok": payload}
        except (ToolError, UserError, ValidationError, AccessError, MissingError, ValueError, KeyError, TypeError) as error:
            payload = {"chyba": self._error_text(error)}
            pending.write({"state": "failed", "result": payload["chyba"]})
            status, is_error = "error", True
        log.update(status=status, result=payload, duration_ms=int((time.monotonic() - started) * 1000))
        self.env["arcigy.mcp.log"].write_entry(log)
        return {"content": [{"type": "text", "text": self._dump(payload)}], "isError": is_error}

    def _tool_odoo_potvrd(self, args, confirmed=False):  # dispatched by the controller to confirm()
        raise ToolError("odoo_potvrd sa spúšťa cez confirm().")

    # ------------------------------------------------------------------ helpers
    def _record_ref(self, arguments):
        ref = arguments.get("ids") or arguments.get("id") or arguments.get("faktura_id") or arguments.get("klient_id")
        return short_json(ref, 200) if ref else False

    def _error_text(self, error):
        if isinstance(error, (UserError, ValidationError, AccessError, MissingError)):
            text = error.args[0] if error.args else str(error)
        else:
            text = str(error)
        return str(text)[:1500]

    def _dump(self, payload):
        text = json.dumps(payload, ensure_ascii=False, default=str, indent=1)
        if len(text) > MAX_OUTPUT:
            text = text[:MAX_OUTPUT] + "\n… (skrátené; zúž hľadanie, polia alebo limit)"
        return text

    def _log_arguments(self, arguments):
        clean = dict(arguments)
        if "obsah_base64" in clean:
            clean["obsah_base64"] = "<%d znakov>" % len(clean["obsah_base64"] or "")
        return clean

    def _model(self, name, write=False):
        if not isinstance(name, str) or not name:
            raise ToolError("Chýba model.")
        if name in BLOCKED_MODELS:
            raise ToolError("Model %s nie je cez MCP dostupný (tokeny, kľúče, prihlásenia)." % name)
        if name not in self.env:
            raise ToolError("Model %s v tomto Odoo neexistuje. Pozri odoo_prehlad (hladaj_model)." % name)
        model = self.env[name]
        if model._abstract:
            raise ToolError("Model %s je abstraktný." % name)
        model.check_access("write" if write else "read")
        return model

    def _records(self, model, ids):
        if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
            raise ToolError("ids musí byť zoznam čísel.")
        if len(ids) > MAX_IDS:
            raise ToolError("Najviac %d záznamov naraz." % MAX_IDS)
        records = model.browse(ids).exists()
        missing = set(ids) - set(records.ids)
        if missing:
            raise ToolError("Záznamy %s modelu %s neexistujú." % (sorted(missing), model._name))
        return records

    def _context(self, context):
        if not context:
            return {}
        if not isinstance(context, dict):
            raise ToolError("kontext musí byť objekt.")
        bad = [key for key in context if not CONTEXT_KEYS.match(key)]
        if bad:
            raise ToolError("Kontext smie mať len default_*, active_id, active_ids, active_model (nie %s)." % ", ".join(bad))
        return context

    def _is_sensitive_model(self, name):
        return name.startswith(SENSITIVE_PREFIXES)

    def _names(self, records, limit=10):
        names = ", ".join("%s (id %s)" % (r.display_name, r.id) for r in records[:limit])
        return names + (" … a ďalších %d" % (len(records) - limit) if len(records) > limit else "")

    # ------------------------------------------------------------------ value cleaning
    def _mask_iban(self, value):
        text = re.sub(r"\s", "", str(value or ""))
        return (text[:2] + "…" + text[-4:]) if len(text) > 6 else "***"

    def _clean_records(self, model, rows):
        fields_info = model._fields
        for row in rows:
            for fname in list(row):
                field = fields_info.get(fname)
                if field is None:
                    continue
                row[fname] = self._clean_value(model, fname, field, row[fname], row)
        if model._name == "res.partner.bank":
            for row in rows:
                if "display_name" in row:
                    row["display_name"] = self._mask_iban(row["display_name"])
        return rows

    def _clean_value(self, model, fname, field, value, row=None):
        if model._name == "ir.config_parameter" and fname == "value":
            key = (row or {}).get("key") or ""
            if SECRET_FIELD.search(key) or not key.startswith(SAFE_PARAM_PREFIXES):
                return "***"
        if SECRET_FIELD.search(fname):
            return "***" if value else value
        if field.type == "binary":
            return ("<binárne pole%s; obsah cez odoo_priloha>" % (", %s" % value if isinstance(value, str) and len(value) < 40 else "")) if value else False
        if field.type == "many2one" and isinstance(value, (list, tuple)) and len(value) == 2:
            if field.comodel_name == "res.partner.bank":
                return [value[0], self._mask_iban(value[1])]
            return [value[0], value[1]]
        if field.type in ("one2many", "many2many") and isinstance(value, list) and len(value) > 50:
            return value[:50] + ["… ďalších %d" % (len(value) - 50)]
        if field.type == "html" and value:
            text = html2plaintext(value)
            return text if len(text) <= MAX_TEXT_FIELD else text[:MAX_TEXT_FIELD] + " …"
        if field.type == "text" and isinstance(value, str) and len(value) > MAX_TEXT_FIELD:
            return value[:MAX_TEXT_FIELD] + " …"
        if isinstance(value, (datetime, date)):
            return fields.Datetime.to_string(value) if isinstance(value, datetime) else fields.Date.to_string(value)
        if isinstance(value, Markup):
            return html2plaintext(value)
        return value

    def _view_fields(self, model, view_type):
        try:
            info = model.get_views([(False, view_type)])
        except Exception:  # noqa: BLE001 – a model without views falls back to stored fields
            info = {}
        models_info = (info or {}).get("models", {}).get(model._name)
        names = []
        if isinstance(models_info, dict):
            names = list(models_info.get("fields", models_info).keys())
        names = [n for n in names if n in model._fields and n not in SKIP_DEFAULT_FIELDS
                 and model._fields[n].type != "binary" and not n.startswith(("message_", "activity_"))]
        if not names:
            names = [n for n, f in model._fields.items() if f.store and f.type not in ("binary", "one2many")
                     and n not in SKIP_DEFAULT_FIELDS and not n.startswith(("message_", "activity_"))][:40]
        if "display_name" not in names:
            names.insert(0, "display_name")
        return names

    def _check_fields(self, model, names):
        if names is None:
            return None
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ToolError("polia musí byť zoznam názvov.")
        unknown = [n for n in names if n not in model._fields]
        if unknown:
            raise ToolError("Model %s nemá polia %s. Pozri odoo_prehlad s model." % (model._name, ", ".join(unknown)))
        return names

    def _jsonable(self, value, depth=0):
        if depth > 4:
            return str(value)[:200]
        if isinstance(value, models.BaseModel):
            return {"model": value._name, "ids": value.ids[:MAX_IDS],
                    "nazvy": [r.display_name for r in value[:20]]}
        if isinstance(value, dict):
            if str(value.get("type", "")).startswith("ir.actions"):
                keep = {k: value[k] for k in ("type", "name", "res_model", "res_id", "view_mode", "target", "domain",
                                              "context", "url", "tag", "params") if k in value}
                keep = json.loads(json.dumps(keep, default=str))
                if value.get("type") == "ir.actions.act_window" and value.get("target") == "new":
                    keep["pokyn"] = ("Tlačidlo otvorilo sprievodcu %s. Vytvor ho cez odoo_vytvor (kontext podľa "
                                     "'context' – len default_*/active_*) a potom spusti jeho tlačidlo cez odoo_akcia."
                                     % value.get("res_model"))
                return keep
            return {str(k): self._jsonable(v, depth + 1) for k, v in list(value.items())[:100]}
        if isinstance(value, (list, tuple)):
            return [self._jsonable(v, depth + 1) for v in list(value)[:200]]
        if isinstance(value, Markup):
            return html2plaintext(value)
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        if isinstance(value, (bytes, bytearray)):
            return "<%d bajtov>" % len(value)
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        return str(value)[:500]

    def _html(self, text):
        """Plain text with **bold** and '- ' bullets -> safe HTML."""
        lines = (text or "").strip().splitlines()
        out, bullets = [], []

        def inline(line):
            escaped = str(escape(line))
            return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)

        def flush():
            if bullets:
                out.append("<ul>%s</ul>" % "".join("<li>%s</li>" % inline(b) for b in bullets))
                bullets.clear()

        for line in lines:
            if line.lstrip().startswith(("- ", "• ")):
                bullets.append(line.lstrip()[2:])
                continue
            flush()
            if line.strip():
                out.append("<p>%s</p>" % inline(line))
        flush()
        return Markup("".join(out))

    # ------------------------------------------------------------------ side-effect guard
    def _snapshot(self):
        self.env.flush_all()
        cr = self.env.cr
        cr.execute("SELECT COALESCE(MAX(id), 0) FROM mail_mail")
        mail_max = cr.fetchone()[0]
        cr.execute("SELECT COUNT(*) FILTER (WHERE state = 'posted'), COALESCE(MAX(id), 0) FROM account_move")
        posted, move_max = cr.fetchone()
        mailing = None
        if "mailing.mailing" in self.env:
            cr.execute("SELECT COUNT(*) FROM mailing_mailing WHERE state IN ('in_queue', 'sending', 'done')")
            mailing = cr.fetchone()[0]
        return {"mail": mail_max, "posted": posted, "move_max": move_max, "mailing": mailing}

    def _check_side_effects(self, before, name, arguments):
        after = self._snapshot()
        reasons, details = [], []
        if after["posted"] != before["posted"]:
            reasons.append("mení zaúčtované faktúry/účtovné doklady (čísla v rade)")
        if after["mailing"] is not None and before["mailing"] is not None and after["mailing"] != before["mailing"]:
            reasons.append("spúšťa rozosielanie e-mailovej kampane")
        if after["mail"] > before["mail"]:
            mails = self.env["mail.mail"].sudo().search([("id", ">", before["mail"])])
            outside = set()
            for mail in mails:
                for partner in mail.recipient_ids:
                    if not partner.user_ids.filtered(lambda u: not u.share):
                        outside.add(partner.email or partner.display_name)
                for raw in (mail.email_to, mail.email_cc):
                    if raw:
                        outside.add(raw)
            if outside:
                reasons.append("pošle e-mail mimo firmy")
                details.append("Príjemcovia mimo firmy: %s" % ", ".join(sorted(outside))[:600])
                subjects = sorted({m.subject for m in mails if m.subject})
                if subjects:
                    details.append("Predmet: %s" % "; ".join(subjects)[:300])
        if reasons:
            preview = "%s %s – %s." % (name, short_json(self._log_arguments(arguments), 600), "; ".join(reasons))
            if details:
                preview += "\n" + "\n".join(details)
            raise NeedsConfirmation("Akcia " + " a ".join(reasons), preview)

    # ------------------------------------------------------------------ tools
    def _tool_odoo_prehlad(self, args, confirmed=False):
        name = args.get("model")
        if args.get("hladaj_model"):
            text = args["hladaj_model"]
            found = self.env["ir.model"].search(
                ["|", ("model", "ilike", text), ("name", "ilike", text), ("transient", "=", False)], limit=30)
            return {"modely": [{"model": m.model, "nazov": m.name} for m in found if m.model not in BLOCKED_MODELS]}
        if not name:
            areas = []
            for title, names in AREAS:
                items = []
                for model_name in names:
                    if model_name not in self.env:
                        continue
                    model = self.env[model_name]
                    if not model.has_access("read"):
                        continue
                    items.append({"model": model_name, "nazov": model._description, "pocet": model.search_count([])})
                if items:
                    areas.append({"oblast": title, "modely": items})
            apps = self.env["ir.module.module"].sudo().search([("state", "=", "installed"), ("application", "=", True)])
            return {"pouzivatel": self.env.user.name, "aplikacie": sorted(apps.mapped("shortdesc")), "oblasti": areas,
                    "tip": "Ďalšie modely nájdeš cez hladaj_model; polia a tlačidlá cez model."}
        model = self._model(name)
        described = model.fields_get(attributes=["string", "type", "relation", "required", "readonly", "selection", "help"])
        fields_out = {}
        for fname, info in sorted(described.items()):
            if fname in SKIP_DEFAULT_FIELDS:
                continue
            item = {"nazov": info.get("string"), "typ": info.get("type")}
            if info.get("relation"):
                item["vazba"] = info["relation"]
            if info.get("required"):
                item["povinne"] = True
            if info.get("readonly"):
                item["len_citat"] = True
            if info.get("selection") and isinstance(info["selection"], list):
                item["moznosti"] = [s[0] for s in info["selection"][:30]]
            if SECRET_FIELD.search(fname):
                item["skryte"] = True
            fields_out[fname] = item
        buttons = []
        try:
            arch = model.get_views([(False, "form")])["views"]["form"]["arch"]
            for match in re.finditer(r"<button\b[^>]*>", arch):
                tag = match.group(0)
                btype = re.search(r'type="([^"]+)"', tag)
                bname = re.search(r'name="([^"]+)"', tag)
                label = re.search(r'string="([^"]+)"', tag)
                if btype and bname and btype.group(1) == "object":
                    buttons.append({"metoda": bname.group(1), "tlacidlo": label.group(1) if label else ""})
        except Exception:  # noqa: BLE001
            pass
        seen, unique = set(), []
        for button in buttons:
            if button["metoda"] not in seen:
                seen.add(button["metoda"])
                unique.append(button)
        return {"model": name, "nazov": model._description, "polia": fields_out, "tlacidla": unique,
                "citlive": self._is_sensitive_model(name)}

    def _tool_odoo_hladaj(self, args, confirmed=False):
        model = self._model(args.get("model"))
        domain = args.get("domena") or []
        if not isinstance(domain, list):
            raise ToolError("domena musí byť zoznam (doména Odoo).")
        limit = min(max(int(args.get("limit") or 20), 1), MAX_LIMIT)
        offset = max(int(args.get("offset") or 0), 0)
        order = args.get("poradie") or None
        if order and not re.fullmatch(r"[a-z0-9_.]+( (asc|desc))?(, ?[a-z0-9_.]+( (asc|desc))?)*", order, re.I):
            raise ToolError("poradie: napr. 'create_date desc'.")
        if args.get("zoskupit"):
            groupby = args["zoskupit"]
            aggregates = args.get("sucty") or []
            if not isinstance(groupby, list) or not isinstance(aggregates, list):
                raise ToolError("zoskupit a sucty sú zoznamy.")
            groups = model.formatted_read_group(domain, groupby=groupby, aggregates=["__count", *aggregates], limit=limit)
            rows = []
            for group in groups:
                row = {}
                for key, value in group.items():
                    if key == "__extra_domain":
                        continue
                    if isinstance(value, (list, tuple)) and len(value) == 2 and isinstance(value[0], int):
                        value = [value[0], str(value[1])]
                    row[key] = self._jsonable(value)
                rows.append(row)
            return {"model": model._name, "skupiny": rows}
        total = model.search_count(domain)
        if args.get("len_pocet"):
            return {"model": model._name, "pocet": total}
        names = self._check_fields(model, args.get("polia")) or self._view_fields(model, "list")[:15]
        records = model.search(domain, limit=limit, offset=offset, order=order)
        rows = self._clean_records(model, records.read([n for n in names if n != "id"]))
        return {"model": model._name, "pocet_spolu": total, "vratene": len(rows), "offset": offset, "zaznamy": rows}

    def _tool_odoo_citaj(self, args, confirmed=False):
        model = self._model(args.get("model"))
        records = self._records(model, args.get("ids"))
        names = self._check_fields(model, args.get("polia")) or self._view_fields(model, "form")
        rows = self._clean_records(model, records.read([n for n in names if n != "id"]))
        history = min(int(args.get("historia") or 0), 50)
        if history or args.get("prilohy"):
            by_id = {row["id"]: row for row in rows}
            for record in records:
                row = by_id[record.id]
                if history and "message_ids" in record._fields:
                    messages = self.env["mail.message"].search(
                        [("model", "=", model._name), ("res_id", "=", record.id)], limit=history, order="id desc")
                    row["historia"] = [{
                        "id": m.id, "datum": fields.Datetime.to_string(m.date), "autor": m.author_id.display_name,
                        "typ": m.message_type, "interne": m.subtype_id.internal if m.subtype_id else None,
                        "text": (html2plaintext(m.body or "") or "")[:1500],
                        "zmeny": [{"pole": t.field_id.field_description, "z": t.old_value_char, "na": t.new_value_char}
                                  for t in m.sudo().tracking_value_ids][:10],
                    } for m in messages]
                if history and "activity_ids" in record._fields:
                    row["aktivity"] = [{"id": a.id, "typ": a.activity_type_id.name, "nazov": a.summary,
                                        "termin": fields.Date.to_string(a.date_deadline), "pre": a.user_id.name}
                                       for a in record.activity_ids]
                if args.get("prilohy"):
                    attachments = self.env["ir.attachment"].search(
                        [("res_model", "=", model._name), ("res_id", "=", record.id)], limit=50)
                    row["prilohy"] = [{"id": a.id, "nazov": a.name, "mimetype": a.mimetype, "velkost": a.file_size}
                                      for a in attachments]
        return {"model": model._name, "zaznamy": rows}

    def _tool_odoo_vytvor(self, args, confirmed=False):
        name = args.get("model")
        model = self._model(name)
        values = args.get("hodnoty")
        if not isinstance(values, dict) or not values:
            raise ToolError("hodnoty musia byť objekt s poľami.")
        self._check_fields(model, list(values))
        context = self._context(args.get("kontext"))
        if not confirmed:
            if name == "account.move" and values.get("move_type", self.env.context.get("default_move_type")) in ("out_invoice", "out_refund"):
                raise ToolError("Faktúry klientom vytváraj cez arcigy_faktura (sprievodca, pravidlo 1 faktúra za mesiac).")
            if self._is_sensitive_model(name):
                raise NeedsConfirmation(
                    "Vytvorenie záznamu v citlivej časti (nastavenia, používatelia, účtovníctvo alebo e-maily)",
                    "Vytvoriť %s (%s) s hodnotami %s" % (model._description, name, short_json(values, 1500)))
        model.check_access("create")
        record = model.with_context(**context).create(values)
        return {"vytvorene": {"model": name, "id": record.id, "nazov": record.display_name}}

    def _tool_odoo_uprav(self, args, confirmed=False):
        name = args.get("model")
        model = self._model(name, write=True)
        records = self._records(model, args.get("ids"))
        values = args.get("hodnoty")
        if not isinstance(values, dict) or not values:
            raise ToolError("hodnoty musia byť objekt s poľami.")
        self._check_fields(model, list(values))
        context = self._context(args.get("kontext"))
        if not confirmed:
            reason = None
            if self._is_sensitive_model(name):
                reason = "Zmena v citlivej časti (nastavenia, používatelia, účtovníctvo alebo e-maily)"
            elif "active" in values and not values["active"]:
                reason = "Archivácia záznamov"
            if reason:
                raise NeedsConfirmation(reason, "Upraviť %s: %s → %s" % (
                    model._description, self._names(records), short_json(values, 1500)))
        records.with_context(**context).write(values)
        return {"upravene": {"model": name, "ids": records.ids, "nazvy": [r.display_name for r in records[:20]]}}

    def _tool_odoo_akcia(self, args, confirmed=False):
        name = args.get("model")
        model = self._model(name)
        method = args.get("metoda")
        if not isinstance(method, str) or not method:
            raise ToolError("Chýba metoda.")
        if method in NEVER_METHODS:
            raise ToolError("Metódu %s cez odoo_akcia nespúšťaj; na zmeny je odoo_uprav / odoo_vytvor, na čítanie odoo_hladaj." % method)
        ids = args.get("ids") or []
        records = self._records(model, ids) if ids else model
        params = args.get("parametre") or {}
        if not isinstance(params, dict):
            raise ToolError("parametre musia byť objekt.")
        context = self._context(args.get("kontext"))
        if method != "unlink":
            get_public_method(records, method)
        if not confirmed:
            reason = None
            if method == "unlink":
                reason = "Zmazanie záznamov (nedá sa vrátiť)"
            elif SENSITIVE_METHOD.search(method):
                reason = "Akcia, ktorá môže posielať správy von, mazať, archivovať, rušiť alebo meniť účtovníctvo"
            elif self._is_sensitive_model(name):
                reason = "Akcia v citlivej časti (nastavenia, používatelia, účtovníctvo alebo e-maily)"
            if reason:
                target = self._names(records) if ids else "(celý model)"
                raise NeedsConfirmation(reason, "Spustiť %s na %s: %s%s" % (
                    method, model._description, target, (" s parametrami %s" % short_json(params, 600)) if params else ""))
        records = records.with_context(**context)
        if method == "unlink":
            count = len(records)
            records.unlink()
            return {"zmazane": count, "model": name}
        result = getattr(records, method)(**params)
        return {"model": name, "metoda": method, "vysledok": self._jsonable(result)}

    def _tool_odoo_poznamka(self, args, confirmed=False):
        model = self._model(args.get("model"))
        record = self._records(model, [args.get("id")] if isinstance(args.get("id"), int) else None)
        if "message_ids" not in record._fields:
            raise ToolError("Model %s nemá históriu (chatter)." % model._name)
        out = {}
        if args.get("text"):
            message = record.message_post(body=self._html(args["text"]), message_type="comment",
                                          subtype_xmlid="mail.mt_note")
            out["poznamka_id"] = message.id
        activity = args.get("aktivita")
        if activity:
            if "activity_ids" not in record._fields:
                raise ToolError("Model %s nemá aktivity." % model._name)
            deadline = activity.get("termin")
            if deadline:
                try:
                    deadline = fields.Date.to_date(deadline)
                except ValueError:
                    raise ToolError("termin: RRRR-MM-DD")
            created = record.activity_schedule(
                activity.get("typ") or "mail.mail_activity_data_todo",
                date_deadline=deadline or fields.Date.context_today(self),
                summary=activity["nazov"],
                user_id=activity.get("pouzivatel_id") or self.env.uid,
            )
            out["aktivita_id"] = created.id
        if not out:
            raise ToolError("Zadaj text alebo aktivitu.")
        return out

    def _channel(self, value):
        Channel = self.env["discuss.channel"]
        domain = [("channel_type", "=", "channel")]
        if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
            channel = Channel.search(domain + [("id", "=", int(value))], limit=1)
        else:
            text = str(value).lstrip("#").strip()
            channel = Channel.search(domain + [("name", "=ilike", text)], limit=1) or \
                Channel.search(domain + [("name", "ilike", text)], limit=2)
            if len(channel) > 1:
                raise ToolError("Viac kanálov zodpovedá '%s': %s" % (text, ", ".join(channel.mapped("name"))))
        if not channel:
            raise ToolError("Kanál %s nenájdený (alebo nie si jeho členom)." % value)
        return channel

    def _tool_odoo_kanal(self, args, confirmed=False):
        if not args.get("kanal"):
            channels = self.env["discuss.channel"].search([("channel_type", "=", "channel")], limit=100)
            return {"kanaly": [{"id": c.id, "nazov": c.name, "popis": c.description or ""} for c in channels]}
        channel = self._channel(args["kanal"])
        if not args.get("text"):
            count = min(int(args.get("pocet") or 20), 100)
            messages = self.env["mail.message"].search(
                [("model", "=", "discuss.channel"), ("res_id", "=", channel.id), ("message_type", "!=", "notification")],
                limit=count, order="id desc")
            return {"kanal": channel.name, "spravy": [{
                "id": m.id, "datum": fields.Datetime.to_string(m.date), "autor": m.author_id.display_name,
                "text": (html2plaintext(m.body or "") or "")[:2000],
                "prilohy": [{"id": a.id, "nazov": a.name} for a in m.attachment_ids],
            } for m in messages]}
        outside = channel.sudo().channel_member_ids.partner_id.filtered(
            lambda p: not p.user_ids.filtered(lambda u: not u.share))
        if outside and not confirmed:
            raise NeedsConfirmation("Kanál má členov mimo firmy",
                                    "Poslať do #%s (členovia mimo firmy: %s):\n%s" % (
                                        channel.name, ", ".join(outside.mapped("display_name"))[:300], args["text"][:1500]))
        message = channel.message_post(body=self._html(args["text"]), message_type="comment",
                                       subtype_xmlid="mail.mt_comment")
        return {"odoslane": {"kanal": channel.name, "sprava_id": message.id}}

    def _tool_odoo_priloha(self, args, confirmed=False):
        action = args.get("akcia")
        Attachment = self.env["ir.attachment"]
        if action == "citaj":
            attachment = self._records(self._model("ir.attachment"),
                                       [args.get("priloha_id")] if isinstance(args.get("priloha_id"), int) else None)
            if attachment.res_model in BLOCKED_MODELS:
                raise ToolError("Príloha patrí k neprístupnému modelu.")
            if attachment.type == "url":
                return {"nazov": attachment.name, "url": attachment.url}
            raw = attachment.raw or b""
            if len(raw) > MAX_BINARY_READ:
                raise ToolError("Príloha má %d kB, najviac sa dá prečítať %d kB." % (len(raw) // 1024, MAX_BINARY_READ // 1024))
            mimetype = attachment.mimetype or "application/octet-stream"
            header = {"type": "text", "text": self._dump({"id": attachment.id, "nazov": attachment.name,
                                                          "mimetype": mimetype, "velkost": len(raw)})}
            if mimetype.startswith("image/") and mimetype != "image/svg+xml":
                return [header, {"type": "image", "data": base64.b64encode(raw).decode(), "mimeType": mimetype}]
            if mimetype.startswith("text/") or mimetype in ("application/json", "application/xml", "image/svg+xml", "text/csv"):
                return [header, {"type": "text", "text": raw.decode("utf-8", "replace")[:MAX_OUTPUT]}]
            return [header, {"type": "resource", "resource": {
                "uri": "odoo://ir.attachment/%d" % attachment.id, "mimeType": mimetype,
                "blob": base64.b64encode(raw).decode()}}]
        if action == "nahraj":
            model = self._model(args.get("model"), write=True)
            record = self._records(model, [args.get("id")] if isinstance(args.get("id"), int) else None)
            if not args.get("nazov") or not args.get("obsah_base64"):
                raise ToolError("Zadaj nazov a obsah_base64.")
            try:
                raw = base64.b64decode(args["obsah_base64"], validate=True)
            except ValueError:
                raise ToolError("obsah_base64 nie je platný base64.")
            if len(raw) > MAX_UPLOAD:
                raise ToolError("Súbor je väčší ako %d MB." % (MAX_UPLOAD // 1024 // 1024))
            values = {"name": args["nazov"][:200], "raw": raw, "res_model": model._name, "res_id": record.id}
            if args.get("mimetype"):
                values["mimetype"] = args["mimetype"]
            attachment = Attachment.create(values)
            return {"nahrane": {"priloha_id": attachment.id, "nazov": attachment.name, "k": record.display_name}}
        raise ToolError("akcia je 'citaj' alebo 'nahraj'.")

    # ------------------------------------------------------------------ Arcigy clients and invoices
    def _client_fields(self, partner, names):
        names = [n for n in names if n in partner._fields]
        row = partner.read(names)[0]
        row.pop("id", None)
        return self._clean_records(partner, [row])[0]

    def _find_client(self, value):
        Partner = self.env["res.partner"]
        base = [("is_company", "=", True), ("arcigy_client_key", "!=", False)]
        if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
            client = Partner.search(base + [("id", "=", int(value))], limit=1)
        else:
            client = Partner.search(base + [("name", "ilike", value)], limit=5)
        if not client:
            raise ToolError("Klient Arcigy '%s' nenájdený (firma s kľúčom klienta)." % value)
        if len(client) > 1:
            raise ToolError("Viac klientov: %s" % self._names(client))
        return client

    def _tool_arcigy_klient(self, args, confirmed=False):
        summary_fields = ["arcigy_client_stage", "arcigy_mrr", "arcigy_amount_due", "arcigy_amount_overdue",
                          "arcigy_next_due_date", "arcigy_auto_invoice", "arcigy_auto_invoice_from"]
        if not args.get("klient"):
            clients = self.env["res.partner"].search([("is_company", "=", True), ("arcigy_client_key", "!=", False)], limit=200)
            return {"klienti": [{"id": c.id, "nazov": c.name, **self._client_fields(c, summary_fields)} for c in clients]}
        client = self._find_client(args["klient"])
        detail_fields = summary_fields + [
            "arcigy_client_key", "arcigy_mvp_start_date", "arcigy_billing_start_date", "arcigy_oldest_overdue_days",
            "arcigy_last_payment_date", "arcigy_setup_fee", "arcigy_setup_fee_invoiced", "arcigy_setup_fee_remaining",
            "arcigy_last_invoiced_month", "arcigy_auto_invoice_error", "arcigy_data_as_of", "arcigy_users_total",
            "arcigy_users_active_30d", "arcigy_offers_generated_4w", "arcigy_offers_sent_4w", "arcigy_offers_trend_pct",
            "arcigy_report_count", "arcigy_open_report_count", "arcigy_open_price_error_count", "user_id",
            "email", "phone", "vat", "website", "street", "city", "country_id",
        ]
        out = {"id": client.id, "nazov": client.name, **self._client_fields(client, detail_fields)}
        out["kontakty"] = [{"id": c.id, "meno": c.name, "email": c.email, "telefon": c.phone, "funkcia": c.function,
                            "typ": c.type} for c in client.child_ids[:30]]
        invoices = self.env["account.move"].search(
            [("partner_id", "child_of", client.id), ("move_type", "in", ("out_invoice", "out_refund"))],
            limit=12, order="invoice_date desc, id desc")
        out["faktury"] = [{
            "id": m.id, "cislo": m.name, "typ": m.move_type, "datum": fields.Date.to_string(m.invoice_date),
            "splatnost": fields.Date.to_string(m.invoice_date_due), "suma": m.amount_total, "mena": m.currency_id.name,
            "stav": m.state, "uhrada": m.payment_state, "odoslana": m.is_move_sent,
            "mesiac": fields.Date.to_string(m.arcigy_monthly_period) if "arcigy_monthly_period" in m._fields else None,
        } for m in invoices]
        out["aktivity"] = [{"id": a.id, "nazov": a.summary or a.activity_type_id.name,
                            "termin": fields.Date.to_string(a.date_deadline), "pre": a.user_id.name}
                           for a in client.activity_ids]
        if "project.task" in self.env and "arcigy_partner_id" in self.env["project.task"]._fields:
            tasks = self.env["project.task"].search([("arcigy_partner_id", "=", client.id), ("is_closed", "=", False)],
                                                    limit=15, order="id desc")
            out["otvorene_hlasenia"] = [{"id": t.id, "nazov": t.name, "faza": t.stage_id.name} for t in tasks]
        return out

    def _invoice(self, invoice_id):
        if not isinstance(invoice_id, int):
            raise ToolError("Zadaj faktura_id.")
        invoice = self.env["account.move"].browse(invoice_id).exists()
        if not invoice or invoice.move_type not in ("out_invoice", "out_refund"):
            raise ToolError("Faktúra %s neexistuje." % invoice_id)
        return invoice

    def _invoice_text(self, invoice):
        lines = "; ".join("%s × %s = %s" % ((l.name or "").splitlines()[0][:80], l.quantity, l.price_subtotal)
                          for l in invoice.invoice_line_ids[:10])
        return "%s pre %s, %s %s (bez DPH %s), dátum %s, splatnosť %s. Položky: %s" % (
            invoice.name if invoice.name and invoice.name != "/" else "Návrh (id %s)" % invoice.id,
            invoice.partner_id.display_name, invoice.amount_total, invoice.currency_id.name, invoice.amount_untaxed,
            invoice.invoice_date or "dnes", invoice.invoice_date_due or "-", lines)

    def _tool_arcigy_faktura(self, args, confirmed=False):
        action = args.get("akcia")
        if action == "navrh":
            client = self._find_client(args.get("klient_id")) if args.get("klient_id") else None
            if not client:
                raise ToolError("Zadaj klient_id (arcigy_klient ukáže ID).")
            values = {"partner_id": client.id}
            if args.get("datum_vystavenia"):
                values["invoice_date"] = fields.Date.to_date(args["datum_vystavenia"])
            monthly = args.get("mesacny_poplatok", True)
            values["include_monthly"] = bool(monthly)
            if monthly:
                if args.get("mesiac"):
                    if not re.fullmatch(r"\d{4}-\d{2}", args["mesiac"]):
                        raise ToolError("mesiac: RRRR-MM")
                    start = fields.Date.to_date(args["mesiac"] + "-01")
                    values.update(period_start=start, period_end=start + relativedelta(months=1, days=-1))
                if args.get("suma_mesacne"):
                    values["monthly_amount"] = float(args["suma_mesacne"])
            if args.get("jednorazovy_poplatok"):
                values.update(include_setup=True, setup_amount=float(args["jednorazovy_poplatok"]))
            else:
                values["include_setup"] = False
            wizard = self.env["arcigy.client.invoice.wizard"].create(values)
            action_result = wizard.action_create_invoice()
            if action_result.get("res_id"):
                invoices = self.env["account.move"].browse(action_result["res_id"])
            else:
                invoices = self.env["account.move"].search(action_result.get("domain") or [("id", "=", 0)])
            return {"navrhy": [{"faktura_id": m.id, "popis": self._invoice_text(m)} for m in invoices],
                    "dalsi_krok": "Návrh nemá číslo. Zaúčtovanie (arcigy_faktura zauctuj) a poslanie (posli) "
                                  "pôjdu až po potvrdení vlastníka."}
        if action == "zauctuj":
            invoice = self._invoice(args.get("faktura_id"))
            if invoice.state != "draft":
                raise ToolError("Faktúra %s už nie je návrh (stav %s)." % (invoice.name, invoice.state))
            if not confirmed:
                raise NeedsConfirmation("Zaúčtovanie faktúry spotrebuje ďalšie číslo v rade (vrátiť sa dá už len dobropisom)",
                                        "Zaúčtovať: " + self._invoice_text(invoice))
            invoice.action_post()
            return {"zauctovana": {"faktura_id": invoice.id, "cislo": invoice.name, "suma": invoice.amount_total}}
        if action == "posli":
            invoice = self._invoice(args.get("faktura_id"))
            if invoice.state != "posted":
                raise ToolError("Poslať sa dá len zaúčtovaná faktúra.")
            recipient = invoice.partner_id
            emails = recipient.email or "(kontakt nemá e-mail)"
            if not confirmed:
                raise NeedsConfirmation(
                    "E-mail klientovi s faktúrou",
                    "Poslať e-mailom (schválená šablóna Arcigy, PDF v prílohe) na %s <%s>: %s%s" % (
                        recipient.display_name, emails, self._invoice_text(invoice),
                        " – POZOR: faktúra už bola raz odoslaná." if invoice.is_move_sent else ""))
            if not recipient.email:
                raise ToolError("Kontakt %s nemá e-mail." % recipient.display_name)
            self.env["account.move.send"]._generate_and_send_invoices(invoice, sending_methods=["email"])
            return {"odoslana": {"faktura_id": invoice.id, "cislo": invoice.name, "komu": recipient.email}}
        raise ToolError("akcia je navrh, zauctuj alebo posli.")
