"""OAuth 2.1 for the Claude connector: clients (dynamic registration), one-time codes with PKCE, tokens.

Only hashes of codes and tokens are stored. A token acts as the Odoo user who approved it, with that user's rights.
"""
import base64
import hashlib
import hmac
import re
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from odoo import api, fields, models
from odoo.exceptions import UserError

ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=30)
CODE_TTL = timedelta(minutes=5)
MAX_CLIENTS = 200
# Claude web/mobile/Desktop come back here; Claude Code uses a loopback address on any port (RFC 8252).
ALLOWED_REDIRECTS = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
}
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}
TOKEN_PREFIX = "amcp_"


def hash_secret(value):
    return hashlib.sha256((value or "").encode()).hexdigest()


def new_secret(prefix=""):
    return prefix + secrets.token_urlsafe(32)


def pkce_ok(verifier, challenge):
    if not verifier or not challenge or not re.fullmatch(r"[A-Za-z0-9\-._~]{43,128}", verifier):
        return False
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return hmac.compare_digest(digest, challenge)


def redirect_allowed(uri):
    if uri in ALLOWED_REDIRECTS:
        return True
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    return parts.scheme == "http" and (parts.hostname or "") in LOOPBACK_HOSTS and not parts.fragment


def redirect_matches(registered, uri):
    """Exact match; a loopback redirect may differ only in the port (Claude Code picks a free one)."""
    if uri in registered:
        return True
    try:
        asked = urlsplit(uri)
    except ValueError:
        return False
    if asked.scheme != "http" or (asked.hostname or "") not in LOOPBACK_HOSTS:
        return False
    for known in registered:
        known_parts = urlsplit(known)
        if (known_parts.scheme, known_parts.hostname, known_parts.path) == (asked.scheme, asked.hostname, asked.path):
            return True
    return False


class ArcigyMcpClient(models.Model):
    _name = "arcigy.mcp.client"
    _description = "Claude MCP – registrovaná aplikácia"
    _order = "id desc"

    name = fields.Char(string="Aplikácia", required=True)
    client_id = fields.Char(required=True, index=True, copy=False, readonly=True)
    redirect_uris = fields.Text(string="Návratové adresy", required=True, readonly=True)
    token_ids = fields.One2many("arcigy.mcp.token", "client_id", string="Tokeny")

    _client_id_unique = models.Constraint("UNIQUE(client_id)", "Client ID must be unique.")

    def redirect_list(self):
        self.ensure_one()
        return [line for line in (self.redirect_uris or "").splitlines() if line]

    @api.model
    def register(self, metadata):
        """RFC 7591 dynamic client registration (public clients with PKCE only)."""
        uris = metadata.get("redirect_uris")
        if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
            raise UserError("redirect_uris is required")
        bad = [u for u in uris if not redirect_allowed(u)]
        if bad:
            raise UserError("redirect_uri not allowed: %s" % bad[0][:200])
        method = metadata.get("token_endpoint_auth_method") or "none"
        if method != "none":
            raise UserError("only public clients (token_endpoint_auth_method=none) are supported")
        if self.sudo().search_count([]) >= MAX_CLIENTS:
            self.sudo()._drop_unused_clients(force=True)
            if self.sudo().search_count([]) >= MAX_CLIENTS:
                raise UserError("too many registered clients")
        name = str(metadata.get("client_name") or "Claude")[:120]
        client = self.sudo().create({
            "name": name,
            "client_id": "mcp-" + secrets.token_urlsafe(18),
            "redirect_uris": "\n".join(uris),
        })
        return {
            "client_id": client.client_id,
            "client_id_issued_at": int(client.create_date.timestamp()),
            "client_name": client.name,
            "redirect_uris": uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }

    def _drop_unused_clients(self, force=False):
        cutoff = fields.Datetime.now() - (timedelta(hours=1) if force else timedelta(days=30))
        unused = self.search([("create_date", "<", cutoff), ("token_ids", "=", False)])
        unused.unlink()


class ArcigyMcpCode(models.Model):
    _name = "arcigy.mcp.code"
    _description = "Claude MCP – jednorazový kód"

    code_hash = fields.Char(required=True, index=True)
    client_id = fields.Many2one("arcigy.mcp.client", required=True, ondelete="cascade")
    user_id = fields.Many2one("res.users", required=True, ondelete="cascade")
    redirect_uri = fields.Char(required=True)
    code_challenge = fields.Char(required=True)
    resource = fields.Char()
    expires_at = fields.Datetime(required=True)
    used = fields.Boolean()

    @api.model
    def issue(self, client, user, redirect_uri, code_challenge, resource=None):
        code = new_secret()
        self.sudo().create({
            "code_hash": hash_secret(code),
            "client_id": client.id,
            "user_id": user.id,
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "resource": resource or False,
            "expires_at": fields.Datetime.now() + CODE_TTL,
        })
        return code


class ArcigyMcpToken(models.Model):
    _name = "arcigy.mcp.token"
    _description = "Claude MCP – pripojenie"
    _order = "id desc"
    _rec_name = "client_name"

    user_id = fields.Many2one("res.users", string="Používateľ", required=True, readonly=True, ondelete="cascade", index=True)
    client_id = fields.Many2one("arcigy.mcp.client", string="Registrovaná aplikácia", required=True, readonly=True, ondelete="cascade")
    client_name = fields.Char(related="client_id.name", string="Aplikácia")
    access_hash = fields.Char(index=True, readonly=True, copy=False)
    refresh_hash = fields.Char(index=True, readonly=True, copy=False)
    access_expires_at = fields.Datetime(readonly=True)
    refresh_expires_at = fields.Datetime(string="Platí do", readonly=True)
    family = fields.Char(index=True, readonly=True, copy=False)
    rotated = fields.Boolean(readonly=True, copy=False)
    revoked = fields.Boolean(string="Odvolané", readonly=True, copy=False)
    last_used_at = fields.Datetime(string="Naposledy použité", readonly=True)
    state = fields.Selection(
        [("active", "Aktívne"), ("expired", "Vypršané"), ("revoked", "Odvolané")],
        string="Stav", compute="_compute_state")

    def _compute_state(self):
        now = fields.Datetime.now()
        for token in self:
            if token.revoked:
                token.state = "revoked"
            elif token.rotated or not token.refresh_expires_at or token.refresh_expires_at < now:
                token.state = "expired"
            else:
                token.state = "active"

    def _issue(self, client, user, family=None):
        access, refresh = new_secret(TOKEN_PREFIX), new_secret(TOKEN_PREFIX + "r_")
        now = fields.Datetime.now()
        self.sudo().create({
            "user_id": user.id,
            "client_id": client.id,
            "access_hash": hash_secret(access),
            "refresh_hash": hash_secret(refresh),
            "access_expires_at": now + ACCESS_TTL,
            "refresh_expires_at": now + REFRESH_TTL,
            "family": family or secrets.token_hex(16),
            "last_used_at": now,
        })
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": int(ACCESS_TTL.total_seconds()),
            "refresh_token": refresh,
            "scope": "odoo",
        }

    @api.model
    def exchange_code(self, client_id, code, redirect_uri, verifier):
        """Authorization code + PKCE -> tokens. Returns (tokens, error)."""
        client = self.env["arcigy.mcp.client"].sudo().search([("client_id", "=", client_id or "")], limit=1)
        record = self.env["arcigy.mcp.code"].sudo().search([("code_hash", "=", hash_secret(code))], limit=1)
        if not client or not record or record.client_id != client:
            return None, "invalid_grant"
        if record.used:
            # A code used twice: everything issued from it is revoked (RFC 6749 4.1.2).
            self.sudo().search([("client_id", "=", client.id), ("user_id", "=", record.user_id.id),
                                ("create_date", ">=", record.create_date)]).write({"revoked": True})
            return None, "invalid_grant"
        record.used = True
        if record.expires_at < fields.Datetime.now() or record.redirect_uri != redirect_uri:
            return None, "invalid_grant"
        if not pkce_ok(verifier, record.code_challenge):
            return None, "invalid_grant"
        user = record.user_id
        if not user.active or not user.has_group("arcigy_mcp.group_mcp_user"):
            return None, "invalid_grant"
        return self._issue(client, user), None

    @api.model
    def refresh(self, client_id, refresh_token):
        """Rotating refresh tokens; a reused (already rotated) refresh token revokes the whole family."""
        token = self.sudo().search([("refresh_hash", "=", hash_secret(refresh_token))], limit=1)
        if not token or token.client_id.client_id != (client_id or token.client_id.client_id):
            return None, "invalid_grant"
        if token.rotated or token.revoked:
            self.sudo().search([("family", "=", token.family)]).write({"revoked": True})
            return None, "invalid_grant"
        if token.refresh_expires_at < fields.Datetime.now():
            return None, "invalid_grant"
        user = token.user_id
        if not user.active or not user.has_group("arcigy_mcp.group_mcp_user"):
            return None, "invalid_grant"
        token.write({"rotated": True, "access_expires_at": fields.Datetime.now()})
        return self._issue(token.client_id, user, family=token.family), None

    @api.model
    def authenticate(self, access_token):
        """Valid access token -> token record (sudo), else empty."""
        if not access_token or not access_token.startswith(TOKEN_PREFIX):
            return self.browse()
        token = self.sudo().search([("access_hash", "=", hash_secret(access_token))], limit=1)
        now = fields.Datetime.now()
        if not token or token.revoked or token.rotated or token.access_expires_at < now:
            return self.browse()
        user = token.user_id
        if not user.active or not user.has_group("arcigy_mcp.group_mcp_user"):
            return self.browse()
        if not token.last_used_at or token.last_used_at < now - timedelta(minutes=5):
            token.last_used_at = now
        return token

    @api.model
    def revoke_secret(self, value):
        digest = hash_secret(value)
        token = self.sudo().search(["|", ("access_hash", "=", digest), ("refresh_hash", "=", digest)], limit=1)
        if token:
            self.sudo().search([("family", "=", token.family)]).write({"revoked": True})

    def action_revoke(self):
        for token in self:
            if token.user_id != self.env.user and not self.env.user.has_group("base.group_system"):
                raise UserError("Odvolať môžete len svoje pripojenia.")
        self.sudo().search([("family", "in", self.mapped("family"))]).write({"revoked": True})
        return True

    @api.model
    def _cron_cleanup(self):
        now = fields.Datetime.now()
        self.env["arcigy.mcp.code"].sudo().search([("expires_at", "<", now - timedelta(days=1))]).unlink()
        old = self.sudo().search([("refresh_expires_at", "<", now - timedelta(days=7))])
        old.unlink()
        self.env["arcigy.mcp.client"].sudo()._drop_unused_clients()
        self.env["arcigy.mcp.pending"].sudo().search([("create_date", "<", now - timedelta(days=30))]).unlink()
        self.env["arcigy.mcp.log"].sudo().search([("create_date", "<", now - timedelta(days=365))]).unlink()
