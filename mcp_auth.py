"""Authentication helpers for the LLM Local Bridge MCP server.

Supports three modes via MCP_AUTH_MODE:
- "oauth"  : Built-in single-owner OAuth 2.1 (Authorization Code + PKCE + DCR + Refresh)
             protected by an owner passphrase login/consent page. Designed for
             Gemini Web custom MCP connectors (gemini.google.com & Gemini Enterprise).
- "bearer" : Simple Bearer token / X-API-Key header check (constant-time).
- "none"   : No authentication (for local-only testing).
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, AnyUrl
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

DEFAULT_ACCESS_TOKEN_TTL = 60 * 60  # 1 hour
DEFAULT_REFRESH_TOKEN_TTL = 60 * 60 * 24 * 30  # 30 days
DEFAULT_AUTH_CODE_TTL = 60 * 5  # 5 minutes
DEFAULT_PENDING_LOGIN_TTL = 60 * 10  # 10 minutes
DEFAULT_SCOPES = ["bridge:tools"]


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _safe_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


@dataclass
class PendingAuthRequest:
    req_id: str
    client_id: str
    client_name: str
    params: AuthorizationParams
    created_at: float = field(default_factory=time.time)


class SingleOwnerOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    """Minimal, self-contained single-owner OAuth 2.1 provider.

    Uses the MCP SDK's built-in /register, /authorize, /token, /revoke and
    /.well-known/* endpoints, and delegates user approval to a passphrase-gated
    HTML consent screen at /oauth/login.
    """

    def __init__(
        self,
        passphrase: str,
        issuer_url: str,
        resource_server_url: str,
        state_file: Optional[Path] = None,
        static_client_id: str = "",
        static_client_secret: str = "",
        static_redirect_uris: Optional[list[str]] = None,
        access_token_ttl: int = DEFAULT_ACCESS_TOKEN_TTL,
        refresh_token_ttl: int = DEFAULT_REFRESH_TOKEN_TTL,
    ) -> None:
        self._passphrase = passphrase
        self._issuer_url = issuer_url.rstrip("/")
        self._resource_server_url = resource_server_url.rstrip("/")
        self._state_file = state_file
        self._access_token_ttl = access_token_ttl
        self._refresh_token_ttl = refresh_token_ttl

        self._clients: dict[str, OAuthClientInformationFull] = {}
        self._pending: dict[str, PendingAuthRequest] = {}
        self._auth_codes: dict[str, AuthorizationCode] = {}
        # Persisted maps keyed by sha256(token) so plaintext tokens are never written to disk
        self._access_tokens: dict[str, dict[str, Any]] = {}
        self._refresh_tokens: dict[str, dict[str, Any]] = {}

        self._load_state()

        if static_client_id:
            uris = static_redirect_uris or [
                "https://vertexaisearch.cloud.google.com/oauth-redirect",
            ]
            self._clients[static_client_id] = OAuthClientInformationFull(
                client_id=static_client_id,
                client_secret=static_client_secret or None,
                client_name="Configured OAuth Client",
                redirect_uris=[AnyUrl(u) for u in uris],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                token_endpoint_auth_method=(
                    "client_secret_post" if static_client_secret else "none"
                ),
                scope=" ".join(DEFAULT_SCOPES),
            )

    # ------------------------------------------------------------------
    # State persistence (clients + hashed access/refresh tokens)
    # ------------------------------------------------------------------
    def _load_state(self) -> None:
        if not self._state_file or not self._state_file.exists():
            return
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8"))
        except Exception:
            return
        now = time.time()
        for cid, cdata in raw.get("clients", {}).items():
            try:
                self._clients[cid] = OAuthClientInformationFull.model_validate(cdata)
            except Exception:
                continue
        for thash, tdata in raw.get("access_tokens", {}).items():
            exp = tdata.get("expires_at")
            if exp is None or exp > now:
                self._access_tokens[thash] = tdata
        for thash, tdata in raw.get("refresh_tokens", {}).items():
            exp = tdata.get("expires_at")
            if exp is None or exp > now:
                self._refresh_tokens[thash] = tdata

    def _save_state(self) -> None:
        if not self._state_file:
            return
        now = time.time()
        self._access_tokens = {
            k: v
            for k, v in self._access_tokens.items()
            if v.get("expires_at") is None or v["expires_at"] > now
        }
        self._refresh_tokens = {
            k: v
            for k, v in self._refresh_tokens.items()
            if v.get("expires_at") is None or v["expires_at"] > now
        }
        payload = {
            "clients": {
                cid: c.model_dump(mode="json") for cid, c in self._clients.items()
            },
            "access_tokens": self._access_tokens,
            "refresh_tokens": self._refresh_tokens,
        }
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_file.with_suffix(self._state_file.suffix + ".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            tmp.replace(self._state_file)
            try:
                os.chmod(self._state_file, 0o600)
            except Exception:
                pass
        except Exception:
            pass

    def _cleanup_ephemeral(self) -> None:
        now = time.time()
        self._pending = {
            k: v
            for k, v in self._pending.items()
            if now - v.created_at < DEFAULT_PENDING_LOGIN_TTL
        }
        self._auth_codes = {
            k: v for k, v in self._auth_codes.items() if v.expires_at > now
        }

    # ------------------------------------------------------------------
    # OAuthAuthorizationServerProvider implementation
    # ------------------------------------------------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            client_info.client_id = f"mcp_{secrets.token_urlsafe(16)}"
        self._clients[client_info.client_id] = client_info
        self._save_state()

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        self._cleanup_ephemeral()
        req_id = secrets.token_urlsafe(24)
        self._pending[req_id] = PendingAuthRequest(
            req_id=req_id,
            client_id=client.client_id or "",
            client_name=client.client_name or client.client_id or "MCP Client",
            params=params,
        )
        query = urlencode({"req_id": req_id})
        return f"{self._issuer_url}/oauth/login?{query}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        self._cleanup_ephemeral()
        code_obj = self._auth_codes.get(authorization_code)
        if not code_obj or code_obj.client_id != client.client_id:
            return None
        return code_obj

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        self._auth_codes.pop(authorization_code.code, None)
        return self._issue_tokens(
            client_id=client.client_id or authorization_code.client_id,
            scopes=authorization_code.scopes,
            resource=authorization_code.resource or self._resource_server_url,
            subject=authorization_code.subject or "owner",
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        thash = _hash_token(refresh_token)
        rec = self._refresh_tokens.get(thash)
        if not rec:
            return None
        if rec.get("client_id") != client.client_id:
            return None
        exp = rec.get("expires_at")
        if exp is not None and exp <= time.time():
            self._refresh_tokens.pop(thash, None)
            self._save_state()
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=rec["client_id"],
            scopes=list(rec.get("scopes", [])),
            expires_at=exp,
            resource=rec.get("resource"),
            subject=rec.get("subject"),
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        old_hash = _hash_token(refresh_token.token)
        if old_hash not in self._refresh_tokens:
            raise TokenError("invalid_grant", "Refresh token is invalid or revoked")
        if scopes and not set(scopes).issubset(set(refresh_token.scopes)):
            raise TokenError(
                "invalid_scope", "Requested scopes exceed original grant"
            )
        # Rotate refresh token on use
        self._refresh_tokens.pop(old_hash, None)
        granted_scopes = scopes or refresh_token.scopes
        return self._issue_tokens(
            client_id=client.client_id or refresh_token.client_id,
            scopes=granted_scopes,
            resource=refresh_token.resource or self._resource_server_url,
            subject=refresh_token.subject or "owner",
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        thash = _hash_token(token)
        rec = self._access_tokens.get(thash)
        if not rec:
            return None
        exp = rec.get("expires_at")
        if exp is not None and exp <= time.time():
            self._access_tokens.pop(thash, None)
            self._save_state()
            return None
        return AccessToken(
            token=token,
            client_id=rec["client_id"],
            scopes=list(rec.get("scopes", [])),
            expires_at=exp,
            resource=rec.get("resource"),
            subject=rec.get("subject"),
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        thash = _hash_token(token.token)
        changed = False
        if thash in self._access_tokens:
            self._access_tokens.pop(thash, None)
            changed = True
        if thash in self._refresh_tokens:
            self._refresh_tokens.pop(thash, None)
            changed = True
        if changed:
            self._save_state()

    def _issue_tokens(
        self,
        client_id: str,
        scopes: list[str],
        resource: Optional[str],
        subject: str,
    ) -> OAuthToken:
        now = int(time.time())
        access_raw = f"mcp_at_{secrets.token_urlsafe(32)}"
        refresh_raw = f"mcp_rt_{secrets.token_urlsafe(32)}"
        granted = scopes or list(DEFAULT_SCOPES)

        self._access_tokens[_hash_token(access_raw)] = {
            "client_id": client_id,
            "scopes": granted,
            "expires_at": now + self._access_token_ttl,
            "resource": resource,
            "subject": subject,
        }
        self._refresh_tokens[_hash_token(refresh_raw)] = {
            "client_id": client_id,
            "scopes": granted,
            "expires_at": now + self._refresh_token_ttl,
            "resource": resource,
            "subject": subject,
        }
        self._save_state()
        return OAuthToken(
            access_token=access_raw,
            token_type="Bearer",
            expires_in=self._access_token_ttl,
            scope=" ".join(granted),
            refresh_token=refresh_raw,
        )

    # ------------------------------------------------------------------
    # Owner passphrase login / consent routes (/oauth/login)
    # ------------------------------------------------------------------
    def _render_login_html(
        self, req: PendingAuthRequest, error_message: str = ""
    ) -> str:
        safe_client = html.escape(req.client_name)
        safe_redirect = html.escape(str(req.params.redirect_uri))
        safe_scopes = html.escape(" ".join(req.params.scopes or DEFAULT_SCOPES))
        safe_req_id = html.escape(req.req_id)
        err_block = (
            f'<div class="error">{html.escape(error_message)}</div>'
            if error_message
            else ""
        )
        return f"""<!doctype html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>LLM Local Bridge — MCP 授權</title>
  <style>
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0f172a; color: #e2e8f0; margin: 0;
      display: flex; align-items: center; justify-content: center; min-height: 100vh;
    }}
    .card {{
      background: #1e293b; border: 1px solid #334155; border-radius: 12px;
      padding: 28px; width: 100%; max-width: 420px; box-shadow: 0 20px 40px rgba(0,0,0,.35);
    }}
    h1 {{ font-size: 1.25rem; margin: 0 0 8px; color: #f8fafc; }}
    p {{ font-size: 0.9rem; color: #94a3b8; line-height: 1.5; margin: 0 0 16px; }}
    .meta {{
      background: #0f172a; border: 1px solid #334155; border-radius: 8px;
      padding: 12px; font-size: 0.82rem; margin-bottom: 18px; word-break: break-all;
    }}
    .meta div {{ margin-bottom: 6px; }}
    .meta div:last-child {{ margin-bottom: 0; }}
    .label {{ color: #64748b; }}
    input[type="password"] {{
      width: 100%; box-sizing: border-box; padding: 10px 12px; border-radius: 8px;
      border: 1px solid #475569; background: #0f172a; color: #f8fafc; font-size: 0.95rem;
      margin-bottom: 14px;
    }}
    .actions {{ display: flex; gap: 10px; }}
    button {{
      flex: 1; padding: 10px 14px; border-radius: 8px; border: none;
      font-weight: 600; cursor: pointer; font-size: 0.92rem;
    }}
    .approve {{ background: #2563eb; color: #fff; }}
    .approve:hover {{ background: #1d4ed8; }}
    .deny {{ background: #334155; color: #e2e8f0; }}
    .deny:hover {{ background: #475569; }}
    .error {{
      background: #7f1d1d; border: 1px solid #dc2626; color: #fecaca;
      padding: 10px 12px; border-radius: 8px; font-size: 0.85rem; margin-bottom: 14px;
    }}
    .warn {{ font-size: 0.78rem; color: #fbbf24; margin-top: 14px; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>授權 MCP Connector</h1>
    <p>外部用戶端正在請求存取你的本機 <strong>LLM Local Bridge</strong> 工具（包含沙盒 Shell、讀寫檔案、Git / GitHub）。</p>
    <div class="meta">
      <div><span class="label">用戶端：</span>{safe_client}</div>
      <div><span class="label">權限範圍：</span>{safe_scopes}</div>
      <div><span class="label">回呼網址：</span>{safe_redirect}</div>
    </div>
    {err_block}
    <form method="post" action="/oauth/login">
      <input type="hidden" name="req_id" value="{safe_req_id}" />
      <label for="passphrase" class="label" style="display:block;font-size:.82rem;margin-bottom:6px;">
        請輸入 Bridge Passphrase（MCP_AUTH_TOKEN 或 SESSION_TOKEN）
      </label>
      <input id="passphrase" name="passphrase" type="password" autocomplete="current-password" placeholder="輸入存取密碼" autofocus />
      <div class="actions">
        <button type="submit" name="decision" value="deny" class="deny">拒絕</button>
        <button type="submit" name="decision" value="approve" class="approve">授權並連線</button>
      </div>
    </form>
    <div class="warn">僅在你本人於 Gemini Web 發起連線時授權。</div>
  </div>
</body>
</html>"""

    async def handle_login_get(self, request: Request) -> Response:
        self._cleanup_ephemeral()
        req_id = request.query_params.get("req_id", "")
        pending = self._pending.get(req_id)
        if not pending:
            return HTMLResponse(
                "<h3>授權請求無效或已過期，請從 Gemini Web 重新發起連線。</h3>",
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )
        return HTMLResponse(
            self._render_login_html(pending),
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "frame-ancestors 'none'",
            },
        )

    async def handle_login_post(self, request: Request) -> Response:
        self._cleanup_ephemeral()
        form = await request.form()
        req_id = str(form.get("req_id", ""))
        decision = str(form.get("decision", "deny"))
        passphrase = str(form.get("passphrase", ""))

        pending = self._pending.get(req_id)
        if not pending:
            return HTMLResponse(
                "<h3>授權請求無效或已過期，請從 Gemini Web 重新發起連線。</h3>",
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )

        if decision != "approve":
            self._pending.pop(req_id, None)
            err_url = construct_redirect_uri(
                str(pending.params.redirect_uri),
                error="access_denied",
                error_description="User denied authorization",
                state=pending.params.state,
            )
            return RedirectResponse(
                url=err_url, status_code=302, headers={"Cache-Control": "no-store"}
            )

        if not _safe_eq(passphrase, self._passphrase):
            return HTMLResponse(
                self._render_login_html(pending, "Passphrase 不正確，請再試一次。"),
                status_code=401,
                headers={
                    "Cache-Control": "no-store",
                    "X-Frame-Options": "DENY",
                    "Content-Security-Policy": "frame-ancestors 'none'",
                },
            )

        # Single-use pending request consumed
        self._pending.pop(req_id, None)
        code_value = f"mcp_ac_{secrets.token_urlsafe(32)}"
        scopes = pending.params.scopes or list(DEFAULT_SCOPES)
        self._auth_codes[code_value] = AuthorizationCode(
            code=code_value,
            scopes=scopes,
            expires_at=time.time() + DEFAULT_AUTH_CODE_TTL,
            client_id=pending.client_id,
            code_challenge=pending.params.code_challenge,
            redirect_uri=pending.params.redirect_uri,
            redirect_uri_provided_explicitly=pending.params.redirect_uri_provided_explicitly,
            resource=pending.params.resource or self._resource_server_url,
            subject="owner",
        )
        redirect_url = construct_redirect_uri(
            str(pending.params.redirect_uri),
            code=code_value,
            state=pending.params.state,
            iss=f"{self._issuer_url}/",
        )
        return RedirectResponse(
            url=redirect_url, status_code=302, headers={"Cache-Control": "no-store"}
        )

    def build_auth_settings(self) -> AuthSettings:
        return AuthSettings(
            issuer_url=AnyHttpUrl(self._issuer_url),
            resource_server_url=AnyHttpUrl(self._resource_server_url),
            client_registration_options=ClientRegistrationOptions(
                enabled=True,
                valid_scopes=DEFAULT_SCOPES,
                default_scopes=DEFAULT_SCOPES,
            ),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=None,
            validate_token_resource=False,
        )

    def extra_routes(self) -> list[Route]:
        return [
            Route("/oauth/login", endpoint=self.handle_login_get, methods=["GET"]),
            Route("/oauth/login", endpoint=self.handle_login_post, methods=["POST"]),
        ]


class BearerTokenMiddleware(BaseHTTPMiddleware):
    """Lightweight Bearer / X-API-Key middleware for bearer auth mode."""

    def __init__(
        self,
        app: Any,
        expected_token: str,
        public_paths: Optional[set[str]] = None,
        public_prefixes: Optional[tuple[str, ...]] = None,
    ) -> None:
        super().__init__(app)
        self._expected_token = expected_token
        self._public_paths = public_paths or {"/health"}
        self._public_prefixes = public_prefixes or ()

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        path = request.url.path
        if (
            request.method == "OPTIONS"
            or path in self._public_paths
            or any(path.startswith(p) for p in self._public_prefixes)
        ):
            return await call_next(request)

        auth_header = request.headers.get("authorization", "")
        token = ""
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
        elif request.headers.get("x-api-key"):
            token = request.headers.get("x-api-key", "").strip()

        if not token or not _safe_eq(token, self._expected_token):
            return JSONResponse(
                {
                    "error": "unauthorized",
                    "message": "Missing or invalid Bearer token (or X-API-Key header).",
                },
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return await call_next(request)
