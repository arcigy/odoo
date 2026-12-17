"""Remote MCP endpoint (Streamable HTTP, JSON responses) and the OAuth 2.1 server Claude signs in with.

Discovery: /.well-known/oauth-protected-resource[/mcp] (RFC 9728) and /.well-known/oauth-authorization-server
(RFC 8414). Clients register dynamically (RFC 7591), sign in with the normal Odoo login (password + 2FA) and approve
on a consent page; codes need PKCE S256. The MCP endpoint answers JSON-RPC on POST /mcp with a Bearer token.
"""
import json
import logging
from urllib.parse import quote, urlencode, urlsplit, urlunsplit, parse_qsl

from werkzeug.exceptions import BadRequest

from odoo import http
from odoo.exceptions import UserError
from odoo.http import request
from odoo.tools import config

_logger = logging.getLogger(__name__)

PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
SERVER_INFO = {"name": "arcigy-odoo", "title": "Arcigy Odoo", "version": "19.0.1.0.0"}
MAX_BODY = 25 * 1024 * 1024


def _base_url():
    """Public address of this Odoo. CapRover's nginx sends X-Forwarded-Proto but no X-Forwarded-Host, and Odoo applies
    ProxyFix only with the latter, so host_url alone says http:// and Claude refuses the connector."""
    base = request.httprequest.host_url.rstrip("/")
    proto = request.httprequest.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    if config["proxy_mode"] and proto == "https" and base.startswith("http://"):
        return "https://" + base[len("http://"):]
    return base


def _json(data, status=200, headers=None):
    response = request.make_json_response(data, status=status, headers=headers)
    response.headers["Cache-Control"] = "no-store"
    return response


def _oauth_error(error, description, status=400):
    return _json({"error": error, "error_description": description}, status=status)


def _with_query(uri, **params):
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True) + [(k, v) for k, v in params.items() if v is not None]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


class ArcigyMcpController(http.Controller):

    # ------------------------------------------------------------------ discovery
    def _resource_metadata(self):
        base = _base_url()
        return {
            "resource": base + "/mcp",
            "authorization_servers": [base],
            "scopes_supported": ["odoo"],
            "bearer_methods_supported": ["header"],
            "resource_name": "Arcigy Odoo",
        }

    @http.route(["/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"],
                type="http", auth="none", methods=["GET"], csrf=False, sitemap=False)
    def protected_resource(self, **_kw):
        return _json(self._resource_metadata())

    @http.route(["/.well-known/oauth-authorization-server", "/.well-known/oauth-authorization-server/mcp"],
                type="http", auth="none", methods=["GET"], csrf=False, sitemap=False)
    def authorization_server(self, **_kw):
        base = _base_url()
        return _json({
            "issuer": base,
            "authorization_endpoint": base + "/mcp/oauth/authorize",
            "token_endpoint": base + "/mcp/oauth/token",
            "registration_endpoint": base + "/mcp/oauth/register",
            "revocation_endpoint": base + "/mcp/oauth/revoke",
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": ["odoo"],
            "authorization_response_iss_parameter_supported": True,
            "client_id_metadata_document_supported": False,
        })

    # ------------------------------------------------------------------ OAuth
    @http.route("/mcp/oauth/register", type="http", auth="public", methods=["POST"], csrf=False, sitemap=False)
    def register(self, **_kw):
        try:
            metadata = json.loads(request.httprequest.get_data(as_text=True) or "{}")
            if not isinstance(metadata, dict):
                raise ValueError
        except ValueError:
            return _oauth_error("invalid_client_metadata", "body must be a JSON object")
        try:
            result = request.env["arcigy.mcp.client"].sudo().register(metadata)
        except UserError as error:
            message = str(error.args[0] if error.args else error)
            code = "invalid_redirect_uri" if "redirect" in message else "invalid_client_metadata"
            return _oauth_error(code, message)
        return _json(result, status=201)

    def _authorize_params(self, params):
        """Validate the request; returns (client, values, error_text). Errors before a trusted redirect are shown, not sent."""
        client = request.env["arcigy.mcp.client"].sudo().search([("client_id", "=", params.get("client_id") or "")], limit=1)
        if not client:
            return None, None, "Neznáma aplikácia (client_id). Pridajte connector v Claude znova."
        from ..models.mcp_oauth import redirect_matches
        redirect_uri = params.get("redirect_uri") or ""
        if not redirect_matches(client.redirect_list(), redirect_uri):
            return None, None, "Návratová adresa nepatrí tejto aplikácii."
        values = {
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "state": params.get("state") or "",
            "code_challenge": params.get("code_challenge") or "",
            "code_challenge_method": params.get("code_challenge_method") or "",
            "resource": params.get("resource") or "",
            "scope": params.get("scope") or "",
            "response_type": params.get("response_type") or "",
        }
        return client, values, None

    def _redirect_error(self, values, error, description):
        return request.redirect(_with_query(values["redirect_uri"], error=error, error_description=description,
                                            state=values["state"] or None, iss=_base_url()), local=False)

    def _render_page(self, template, values, status=200):
        response = request.render(template, values)
        response.status_code = status
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        return response

    @http.route("/mcp/oauth/authorize", type="http", auth="public", methods=["GET"], csrf=False, sitemap=False)
    def authorize(self, **params):
        client, values, problem = self._authorize_params(params)
        if problem:
            return self._render_page("arcigy_mcp.oauth_error", {"message": problem}, status=400)
        if values["response_type"] != "code":
            return self._redirect_error(values, "unsupported_response_type", "only code is supported")
        if values["code_challenge_method"] != "S256" or not values["code_challenge"]:
            return self._redirect_error(values, "invalid_request", "PKCE with S256 is required")
        if values["resource"] and values["resource"].rstrip("/") not in (_base_url() + "/mcp", _base_url()):
            return self._redirect_error(values, "invalid_target", "unknown resource")
        user = request.env.user
        if not request.session.uid or user._is_public():
            target = request.httprequest.full_path
            return request.redirect("/web/login?redirect=" + quote(target, safe=""))
        if not user.has_group("arcigy_mcp.group_mcp_user"):
            return self._render_page("arcigy_mcp.oauth_error", {
                "message": "Konto %s nemá povolené pripájať Claude (skupina Claude MCP). Povoliť ho môže vlastník." % user.name,
            }, status=403)
        return self._render_page("arcigy_mcp.oauth_consent", {
            "client": client, "values": values, "user": user,
            "redirect_host": urlsplit(values["redirect_uri"]).netloc,
        })

    @http.route("/mcp/oauth/authorize", type="http", auth="user", methods=["POST"], csrf=True, sitemap=False)
    def authorize_submit(self, **params):
        client, values, problem = self._authorize_params(params)
        if problem:
            return self._render_page("arcigy_mcp.oauth_error", {"message": problem}, status=400)
        if values["code_challenge_method"] != "S256" or not values["code_challenge"]:
            return self._redirect_error(values, "invalid_request", "PKCE with S256 is required")
        user = request.env.user
        if not user.has_group("arcigy_mcp.group_mcp_user"):
            return self._render_page("arcigy_mcp.oauth_error", {"message": "Konto nemá povolené pripájať Claude."}, status=403)
        if params.get("decision") != "allow":
            return self._redirect_error(values, "access_denied", "the user denied access")
        code = request.env["arcigy.mcp.code"].sudo().issue(
            client, user, values["redirect_uri"], values["code_challenge"], values["resource"])
        return request.redirect(_with_query(values["redirect_uri"], code=code, state=values["state"] or None,
                                            iss=_base_url()), local=False)

    @http.route("/mcp/oauth/token", type="http", auth="public", methods=["POST"], csrf=False, sitemap=False)
    def token(self, **params):
        grant = params.get("grant_type")
        Token = request.env["arcigy.mcp.token"].sudo()
        if grant == "authorization_code":
            tokens, error = Token.exchange_code(params.get("client_id"), params.get("code"),
                                                params.get("redirect_uri"), params.get("code_verifier"))
        elif grant == "refresh_token":
            tokens, error = Token.refresh(params.get("client_id"), params.get("refresh_token"))
        else:
            return _oauth_error("unsupported_grant_type", "authorization_code or refresh_token")
        if error:
            return _oauth_error(error, "the code or refresh token is invalid, expired or already used")
        return _json(tokens)

    @http.route("/mcp/oauth/revoke", type="http", auth="public", methods=["POST"], csrf=False, sitemap=False)
    def revoke(self, **params):
        if params.get("token"):
            request.env["arcigy.mcp.token"].sudo().revoke_secret(params["token"])
        return _json({})

    # ------------------------------------------------------------------ MCP
    def _unauthorized(self, description="Sign in to Odoo is required."):
        header = 'Bearer resource_metadata="%s/.well-known/oauth-protected-resource/mcp", error="invalid_token", ' \
                 'error_description="%s"' % (_base_url(), description.replace('"', "'"))
        return _json({"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": description}},
                     status=401, headers=[("WWW-Authenticate", header)])

    @http.route("/mcp", type="http", auth="public", methods=["GET", "POST", "DELETE"], csrf=False, sitemap=False,
                save_session=False)
    def mcp(self, **_kw):
        http_request = request.httprequest
        auth = http_request.headers.get("Authorization", "")
        token_value = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        token = request.env["arcigy.mcp.token"].sudo().authenticate(token_value)
        if not token:
            return self._unauthorized()
        if http_request.method != "POST":
            return _json({"error": "use POST (no SSE stream on this server)"}, status=405, headers=[("Allow", "POST")])
        if (http_request.content_length or 0) > MAX_BODY:
            return _json({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "request too large"}}, status=413)
        try:
            message = json.loads(http_request.get_data(as_text=True) or "null")
        except ValueError:
            return _json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status=400)

        user = token.user_id
        request.update_env(user=user.id)
        request.update_env(context=dict(request.env["res.users"].context_get(), arcigy_mcp=True))
        service = request.env["arcigy.mcp.service"]

        if isinstance(message, list):
            replies = [r for r in (self._handle(service, token, m) for m in message) if r is not None]
            return _json(replies) if replies else request.make_response("", status=202)
        reply = self._handle(service, token, message)
        if reply is None:
            return request.make_response("", status=202)
        return _json(reply)

    def _handle(self, service, token, message):
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
        method = message.get("method")
        msg_id = message.get("id")
        if method is None:  # a response from the client: nothing to do
            return None
        if msg_id is None:  # notification
            return None
        params = message.get("params") or {}
        try:
            if method == "initialize":
                asked = params.get("protocolVersion")
                result = {
                    "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[1],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                    "instructions": _instructions(),
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": service.tool_definitions()}
            elif method == "tools/call":
                name = params.get("name")
                arguments = params.get("arguments") or {}
                if name == "odoo_potvrd":
                    result = service.confirm(arguments.get("kod"), token=token)
                else:
                    result = service.call_tool(name, arguments, token=token)
            elif method in ("resources/list", "prompts/list"):
                result = {method.split("/")[0]: []}
            else:
                return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": "method not found: %s" % method}}
        except BadRequest as error:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": str(error)}}
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _instructions():
    from ..models.mcp_service import INSTRUCTIONS
    return INSTRUCTIONS
