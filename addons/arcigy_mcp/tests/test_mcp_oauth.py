import base64
import hashlib
import json
import re
import secrets
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from odoo.tests import HttpCase, new_test_user, tagged
from odoo.tools import config

CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"


@tagged("post_install", "-at_install")
class TestMcpOAuth(HttpCase):
    """Claude adds the connector: discovery, registration, Odoo sign-in, consent, PKCE, tokens and the MCP calls."""

    def setUp(self):
        super().setUp()
        self.env.ref("base.user_admin").write({"group_ids": [(4, self.env.ref("arcigy_mcp.group_mcp_user").id)]})

    def post_json(self, path, payload, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        return self.url_open(path, data=json.dumps(payload), headers=headers)

    def register(self, redirect=CLAUDE_CALLBACK):
        response = self.post_json("/mcp/oauth/register", {"client_name": "Claude", "redirect_uris": [redirect],
                                                          "token_endpoint_auth_method": "none"})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["client_id"]

    def pkce(self):
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        return verifier, challenge

    def authorize(self, client_id, challenge, redirect=CLAUDE_CALLBACK):
        query = ("/mcp/oauth/authorize?response_type=code&client_id=%s&redirect_uri=%s&code_challenge=%s"
                 "&code_challenge_method=S256&state=xyz&resource=%s/mcp" % (client_id, redirect, challenge, self.base_url()))
        page = self.url_open(query, allow_redirects=False)
        return query, page

    def consent(self, client_id, challenge, redirect=CLAUDE_CALLBACK, decision="allow"):
        _query, page = self.authorize(client_id, challenge, redirect)
        self.assertEqual(page.status_code, 200, page.text[:500])
        self.assertIn("Povoliť Claude prístup", page.text)
        form = {name: value for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', page.text)}
        form["decision"] = decision
        return self.url_open("/mcp/oauth/authorize", data=form, allow_redirects=False)

    def tokens_for_admin(self):
        client_id = self.register()
        verifier, challenge = self.pkce()
        self.authenticate("admin", "admin")
        answer = self.consent(client_id, challenge)
        self.assertIn(answer.status_code, (302, 303))
        location = urlsplit(answer.headers["Location"])
        params = parse_qs(location.query)
        self.assertEqual(f"{location.scheme}://{location.netloc}{location.path}", CLAUDE_CALLBACK)
        self.assertEqual(params["state"], ["xyz"])
        code = params["code"][0]
        self.url_open("/web/session/logout", allow_redirects=False)
        bad = self.url_open("/mcp/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": client_id,
                                                      "redirect_uri": CLAUDE_CALLBACK, "code_verifier": "x" * 50})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.json()["error"], "invalid_grant")
        # the wrong verifier used the code up; a fresh one is needed
        self.authenticate("admin", "admin")
        answer = self.consent(client_id, challenge)
        code = parse_qs(urlsplit(answer.headers["Location"]).query)["code"][0]
        response = self.url_open("/mcp/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": client_id,
                                                           "redirect_uri": CLAUDE_CALLBACK, "code_verifier": verifier})
        self.assertEqual(response.status_code, 200, response.text)
        return client_id, response.json()

    def mcp(self, token, method, params=None, msg_id=1):
        return self.post_json("/mcp", {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}}, token=token)

    def test_discovery_and_unauthenticated_mcp(self):
        resource = self.url_open("/.well-known/oauth-protected-resource/mcp").json()
        self.assertEqual(resource["resource"], self.base_url() + "/mcp")
        server = self.url_open("/.well-known/oauth-authorization-server").json()
        self.assertEqual(server["code_challenge_methods_supported"], ["S256"])
        self.assertTrue(server["registration_endpoint"].endswith("/mcp/oauth/register"))
        response = self.post_json("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(response.status_code, 401)
        self.assertIn("resource_metadata=", response.headers["WWW-Authenticate"])

    def test_addresses_are_https_behind_caprover(self):
        """CapRover forwards only the protocol; Claude refuses an http:// resource or sign-in address."""
        headers = {"X-Forwarded-Proto": "https"}
        https_base = self.base_url().replace("http://", "https://")
        with patch.dict(config.options, {"proxy_mode": True}):
            resource = self.url_open("/.well-known/oauth-protected-resource/mcp", headers=headers).json()
            server = self.url_open("/.well-known/oauth-authorization-server", headers=headers).json()
            response = self.url_open("/mcp", data="{}", headers={**headers, "Content-Type": "application/json"})
        self.assertEqual(resource["resource"], https_base + "/mcp")
        self.assertEqual(resource["authorization_servers"], [https_base])
        self.assertEqual(server["issuer"], https_base)
        self.assertEqual(server["token_endpoint"], https_base + "/mcp/oauth/token")
        self.assertEqual(response.status_code, 401)
        challenge = response.headers["WWW-Authenticate"]
        self.assertIn('resource_metadata="%s/.well-known/' % https_base, challenge)
        self.assertTrue(challenge.isascii(), "HTTP headers must stay ASCII")

    def test_registration_accepts_only_claude_and_loopback(self):
        self.register()
        self.register("http://localhost:53682/callback")
        response = self.post_json("/mcp/oauth/register", {"redirect_uris": ["https://evil.test/cb"]})
        self.assertEqual(response.status_code, 400)

    def test_sign_in_is_required_and_the_group_decides(self):
        client_id = self.register()
        _verifier, challenge = self.pkce()
        _query, page = self.authorize(client_id, challenge)
        self.assertIn(page.status_code, (302, 303))
        self.assertIn("/web/login", page.headers["Location"])
        new_test_user(self.env, "mcp_nogroup", password="mcp_nogroup_pw", groups="base.group_user")
        self.authenticate("mcp_nogroup", "mcp_nogroup_pw")
        _query, page = self.authorize(client_id, challenge)
        self.assertEqual(page.status_code, 403)

    def test_deny_returns_access_denied(self):
        client_id = self.register()
        _verifier, challenge = self.pkce()
        self.authenticate("admin", "admin")
        answer = self.consent(client_id, challenge, decision="deny")
        self.assertEqual(parse_qs(urlsplit(answer.headers["Location"]).query)["error"], ["access_denied"])

    def test_full_flow_tools_refresh_rotation_and_revocation(self):
        client_id, tokens = self.tokens_for_admin()
        access = tokens["access_token"]
        init = self.mcp(access, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                               "clientInfo": {"name": "test", "version": "1"}}).json()
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        notified = self.post_json("/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, token=access)
        self.assertEqual(notified.status_code, 202)
        tools = self.mcp(access, "tools/list").json()["result"]["tools"]
        self.assertIn("odoo_potvrd", [t["name"] for t in tools])
        call = self.mcp(access, "tools/call", {"name": "odoo_hladaj", "arguments": {
            "model": "res.users", "domena": [["login", "=", "admin"]], "polia": ["name"]}}).json()
        self.assertFalse(call["result"]["isError"], call)
        self.assertEqual(json.loads(call["result"]["content"][0]["text"])["pocet_spolu"], 1)
        log = self.env["arcigy.mcp.log"].search([("tool", "=", "odoo_hladaj")], limit=1)
        self.assertEqual(log.user_id, self.env.ref("base.user_admin"))

        refreshed = self.url_open("/mcp/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                                            "refresh_token": tokens["refresh_token"]})
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        new = refreshed.json()
        self.assertNotEqual(new["refresh_token"], tokens["refresh_token"])
        self.assertEqual(self.mcp(access, "ping").status_code, 401, "The old access token ends with the rotation.")
        self.assertEqual(self.mcp(new["access_token"], "ping").status_code, 200)
        # A stolen old refresh token used again revokes the whole connection.
        reuse = self.url_open("/mcp/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                                        "refresh_token": tokens["refresh_token"]})
        self.assertEqual(reuse.json()["error"], "invalid_grant")
        self.assertEqual(self.mcp(new["access_token"], "ping").status_code, 401)

    def test_owner_can_revoke_a_connection(self):
        _client_id, tokens = self.tokens_for_admin()
        connection = self.env["arcigy.mcp.token"].search([("revoked", "=", False)], limit=1)
        connection.with_user(self.env.ref("base.user_admin")).action_revoke()
        self.assertEqual(self.mcp(tokens["access_token"], "ping").status_code, 401)
