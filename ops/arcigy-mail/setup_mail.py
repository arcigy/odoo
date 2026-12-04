"""Idempotent outgoing mail setup for the Arcigy Odoo: invoices go out from our own domain.

Run inside `odoo shell`:

    ARCIGY_MAIL_CONFIG=/tmp/mail.json ARCIGY_MAIL_SMTP_PASSWORD_FILE=/tmp/smtp.key \
      /entrypoint.sh odoo shell -c <conf> -d <db> --no-http < setup_mail.py

The config (see config.example.json) holds no secret. The SMTP password (the provider's API
key) is read from the file named by ARCIGY_MAIL_SMTP_PASSWORD_FILE and is never printed. Without
that variable an existing server keeps its password. Every step only changes what is missing or
different, so re-running is safe. "commit": false (the default) rolls everything back.
"""
import json
import os

from odoo.exceptions import UserError

config = json.load(open(os.environ["ARCIGY_MAIL_CONFIG"], encoding="utf-8"))
password_file = os.environ.get("ARCIGY_MAIL_SMTP_PASSWORD_FILE")


def log(message):
    print("[mail-setup]", message)


def ensure_values(record, values, label, secret=()):
    changed = {name: value for name, value in values.items() if value is not None and record[name] != value}
    if changed:
        record.write(changed)
        shown = [name if name not in secret else f"{name} (hidden)" for name in sorted(changed)]
        log(f"{label}: updated {', '.join(shown)}")
    return record


# 1. Nothing old may leave the moment a working server appears: the mail cron sends every
#    'outgoing' mail. Failed mails ('exception') are never retried by the cron.
queued = env["mail.mail"].sudo().search([("state", "=", "outgoing")])
if queued and not config.get("send_queued_mail", False):
    for mail in queued[:20]:
        log(f"queued mail {mail.id}: {mail.subject!r} to {mail.email_to or mail.recipient_ids.mapped('email')}")
    raise SystemExit(
        f"{len(queued)} mail(s) wait in the outgoing queue and would be sent as soon as the server works. "
        'Check them, then cancel them or set "send_queued_mail": true.'
    )
log(f"outgoing queue: empty ({env['mail.mail'].sudo().search_count([('state', '=', 'exception')])} old failed mails stay unsent)")

# 2. The outgoing mail server.
server_config = dict(config["server"])
Server = env["ir.mail_server"].sudo().with_context(active_test=False)
server = Server.search([("name", "=", server_config["name"])], limit=1)
if not server and server_config.get("previous_names"):
    server = Server.search([("name", "in", server_config["previous_names"])], limit=1)
    if server:
        log(f"mail server {server.name!r}: renamed to {server_config['name']!r}")
        server.name = server_config["name"]
values = {
    "smtp_host": server_config["smtp_host"],
    "smtp_port": server_config["smtp_port"],
    "smtp_encryption": server_config["smtp_encryption"],
    "smtp_authentication": "login",
    "smtp_user": server_config["smtp_user"],
    "from_filter": server_config["from_filter"],
    "sequence": server_config.get("sequence", 1),
    "active": True,
}
if password_file:
    with open(password_file, encoding="utf-8") as handle:
        values["smtp_pass"] = handle.read().strip()
    if not values["smtp_pass"]:
        raise SystemExit(f"{password_file} is empty")
if not server:
    if "smtp_pass" not in values:
        raise SystemExit("A new server needs its password: set ARCIGY_MAIL_SMTP_PASSWORD_FILE")
    server = Server.create({"name": server_config["name"], **values})
    log(f"mail server {server.name!r}: created ({server.smtp_host}:{server.smtp_port}, {server.smtp_encryption}, from {server.from_filter})")
else:
    ensure_values(server, values, f"mail server {server.name!r}", secret=("smtp_pass",))

others = Server.search([("id", "!=", server.id), ("active", "=", True)])
for other in others:
    log(f"note: another active mail server stays as it is: {other.name!r} ({other.smtp_host}, from {other.from_filter or 'any'})")

# 3. The sender. The invoice templates use the salesperson's e-mail, then the company e-mail;
#    our users have none, so the company e-mail is the From of invoice mails.
company = env.company
if config.get("company_email"):
    ensure_values(company, {"email": config["company_email"]}, f"company {company.name}")

# 4. The alias domain of the company. Its default_from replaces every From the server's
#    from_filter does not allow (the display name stays), and its catchall is the Reply-To.
#    So mail can leave from a sending subdomain while replies go to a routed address.
alias_config = config.get("alias_domain")
if alias_config:
    AliasDomain = env["mail.alias.domain"].sudo()
    alias_domain = AliasDomain.search([("name", "=", alias_config["name"])], limit=1)
    alias_values = {key: alias_config[key] for key in ("catchall_alias", "bounce_alias", "default_from") if alias_config.get(key)}
    if not alias_domain:
        alias_domain = AliasDomain.create({"name": alias_config["name"], **alias_values})
        log(f"alias domain {alias_domain.name}: created (default from {alias_domain.default_from_email}, replies to {alias_domain.catchall_email})")
    else:
        ensure_values(alias_domain, alias_values, f"alias domain {alias_domain.name}")
    if company.alias_domain_id != alias_domain:
        if company.alias_domain_id:
            log(f"company {company.name}: alias domain {company.alias_domain_id.name} replaced")
        company.alias_domain_id = alias_domain
        log(f"company {company.name}: alias domain {alias_domain.name}")
    if not env["ir.mail_server"]._match_from_filter(alias_domain.default_from_email, server.from_filter):
        raise SystemExit(f"default from {alias_domain.default_from_email} does not match the server filter {server.from_filter}")

# 5. Optional: the periodic digest only goes to internal bot users, it would only bounce.
if config.get("digest_active") is not None:
    wanted = "activated" if config["digest_active"] else "deactivated"
    for digest in env["digest.digest"].sudo().search([("state", "!=", wanted)]):
        digest.state = wanted
        log(f"digest {digest.name!r}: {wanted}")

# 6. Log in to the server and check that it accepts our sender. No e-mail is sent.
if config.get("test_connection", True):
    try:
        server.test_smtp_connection()
        log("connection test: the server accepted the login and the sender")
    except UserError as error:
        env.cr.rollback()
        raise SystemExit(f"connection test failed, nothing saved: {error}") from error

if config.get("commit", False):
    env.cr.commit()
    env.registry.clear_cache()
    env.registry.signal_changes()
    log("committed")
else:
    env.cr.rollback()
    log('dry run: rolled back (set "commit": true to apply)')
