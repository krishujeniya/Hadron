"""Cloudflare Python Worker entrypoint for Hadron.

Routes hot-path endpoints (/health/live, CORS preflight, and /api/v1/auth/*)
directly with Python stdlib + Cloudflare bindings so they execute well inside
the Workers Free plan CPU budget (10 ms/request) without importing FastAPI,
SQLAlchemy, LangGraph, or LLM SDKs.

All other routes fall through lazily to the FastAPI ASGI application.
State is stored in the shared `HadronState` SQLite Durable Object via direct
cross-worker binding (`env.HADRON_STATE`), with HTTPS fallback when
`HADRON_STATE_URL` + `STATE_API_KEY` are configured.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import sys
import time
import urllib.parse
from typing import Any

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _here)
_repo_root = os.path.abspath(os.path.join(_here, os.pardir, os.pardir))
if not os.path.isdir(os.path.join(_here, "backend")) and os.path.isdir(
    os.path.join(_repo_root, "backend")
):
    sys.path.insert(0, _repo_root)

from js import Headers as JsHeaders
from js import Object as JsObject
from js import Request as JsRequest
from js import Response as JsResponse
from js import fetch as js_fetch
from pyodide.ffi import to_js
from workers import WorkerEntrypoint

_ENTRYPOINT = None

_DEFAULT_ALLOWED_ORIGINS = {
    "https://hadron.dev",
    "https://www.hadron.dev",
    "https://hadron.pages.dev",
    "https://hadron-pr.pages.dev",
    "https://hadron-frontend.pages.dev",
    "https://hadron.krishujeniya.workers.dev",
    "https://krishujeniya.dev",
    "https://www.krishujeniya.dev",
    "https://krishujeniya.github.io",
}

_DEV_ORIGINS = {
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
}

_OAUTH_STATE_TTL = 600
_SESSION_TTL = 86400 * 7
_COOKIE_HEADERS = {
    "Access-Control-Allow-Headers": (
        "Authorization, Content-Type, X-API-Key, X-CSRF-Token, X-Request-ID, X-OAuth-State, Accept"
    ),
    "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, PATCH, OPTIONS",
    "Access-Control-Expose-Headers": "X-Request-ID, X-Hadron-Session, X-CSRF-Token",
    "Access-Control-Max-Age": "86400",
}
_KNOWN_ENV_KEYS = {
    "APP_ENV",
    "LOG_LEVEL",
    "CORS_ORIGINS",
    "GITHUB_WEBHOOK_SECRET",
    "GITHUB_TOKEN",
    "GITHUB_CLIENT_ID",
    "GITHUB_CLIENT_SECRET",
    "GITHUB_API_BASE_URL",
    "REDIS_URL",
    "QDRANT_URL",
    "QDRANT_API_KEY",
    "OPENAI_API_KEY",
    "OPENAI_API_BASE_URL",
    "OPENAI_EMBEDDING_MODEL",
    "OPENAI_EMBEDDING_DIMENSIONS",
    "ANTHROPIC_API_KEY",
    "NVIDIA_API_KEY",
    "NVIDIA_BASE_URL",
    "NVIDIA_MODEL",
    "GEMINI_API_KEY",
    "API_KEY",
    "SECURITY_PROVIDER",
    "SECURITY_MODEL",
    "QUALITY_MODEL",
    "TEST_MODEL",
    "DOCS_MODEL",
    "DB_POOL_SIZE",
    "DB_MAX_OVERFLOW",
    "MAX_CONCURRENT_REVIEWS",
    "REVIEW_BODY_MAX_CHARACTERS",
    "WORKFLOW_TIMEOUT_SECONDS",
    "AGENT_TIMEOUT_SECONDS",
    "MAX_CONCURRENT_AGENTS",
    "TRUSTED_PROXIES",
    "REQUIRE_WORKER_FOR_READINESS",
    "STATE_BACKEND",
    "HADRON_STATE_URL",
    "STATE_API_KEY",
}


def _env_str(env: Any, key: str, default: str = "") -> str:
    try:
        value = getattr(env, key, None)
    except Exception:  # noqa: BLE001
        return default
    return value if isinstance(value, str) and value else default


def _bootstrap(env: Any) -> None:
    """Copy worker bindings/secrets into os.environ for pydantic-settings."""
    try:
        keys = list(JsObject.keys(env))
    except Exception:  # noqa: BLE001
        keys = []

    for key in set(keys) | _KNOWN_ENV_KEYS:
        value = _env_str(env, key)
        if value:
            os.environ[key] = value

    hyperdrive = getattr(env, "HYPERDRIVE", None)
    if hyperdrive is not None:
        os.environ["DATABASE_URL"] = hyperdrive.connectionString
    tiger = getattr(env, "HYPERDRIVE_TIGER", None)
    if tiger is not None:
        os.environ["TIGER_DATABASE_URL"] = tiger.connectionString


def _is_dev(env: Any) -> bool:
    return _env_str(env, "APP_ENV", "production").lower() in ("dev", "development", "local")


def _allowed_origins(env: Any) -> set[str]:
    origins = set(_DEFAULT_ALLOWED_ORIGINS)
    raw = _env_str(env, "CORS_ORIGINS")
    for item in raw.split(","):
        cleaned = item.strip().rstrip("/")
        if cleaned and cleaned != "*":
            origins.add(cleaned)
    if _is_dev(env):
        origins.update(_DEV_ORIGINS)
    return origins


def _validate_redirect_uri(redirect_uri: str | None, env: Any) -> str | None:
    if not redirect_uri:
        return None
    parsed = urllib.parse.urlparse(redirect_uri)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if (
        parsed.username
        or parsed.password
        or parsed.fragment
        or parsed.scheme not in ("http", "https")
        or origin not in _allowed_origins(env)
    ):
        return None
    return redirect_uri


def _parse_cookies(cookie_header: str | None) -> dict[str, str]:
    cookies: dict[str, str] = {}
    if not cookie_header:
        return cookies
    for part in cookie_header.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            cookies[k.strip()] = v.strip()
    return cookies


def _req_header(request: Any, name: str) -> str:
    try:
        value = request.headers.get(name)
        return value if isinstance(value, str) else ""
    except Exception:  # noqa: BLE001
        return ""


def _build_headers(
    request: Any,
    env: Any,
    extra: list[tuple[str, str]] | None = None,
    content_type: str | None = "application/json",
) -> Any:
    headers = JsHeaders.new()
    if content_type:
        headers.set("content-type", content_type)
    headers.set("cache-control", "no-store")
    headers.set("x-content-type-options", "nosniff")
    headers.set("referrer-policy", "strict-origin-when-cross-origin")

    origin = _req_header(request, "origin").rstrip("/")
    if origin and origin in _allowed_origins(env):
        headers.set("access-control-allow-origin", origin)
        headers.set("access-control-allow-credentials", "true")
        headers.set("vary", "Origin")
        for k, v in _COOKIE_HEADERS.items():
            headers.set(k, v)

    for k, v in extra or []:
        headers.append(k, v)
    return headers


def _json_response(
    request: Any,
    env: Any,
    payload: Any,
    status: int = 200,
    extra_headers: list[tuple[str, str]] | None = None,
) -> Any:
    headers = _build_headers(request, env, extra=extra_headers)
    init = to_js({"status": status, "headers": headers}, dict_converter=JsObject.fromEntries)
    return JsResponse.new(json.dumps(payload), init)


def _format_cookie(
    name: str,
    value: str,
    max_age: int,
    *,
    httponly: bool,
    secure: bool,
    samesite: str = "Lax",
) -> str:
    parts = [f"{name}={value}", "Path=/", f"Max-Age={max_age}", f"SameSite={samesite}"]
    if httponly:
        parts.append("HttpOnly")
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


async def _state_rpc(env: Any, op: str, **params: Any) -> Any:
    body = json.dumps({"op": op, "params": params})
    headers = {"content-type": "application/json"}

    ns = getattr(env, "HADRON_STATE", None)
    if ns is not None:
        stub = ns.get(ns.idFromName("global"))
        init = to_js(
            {"method": "POST", "headers": headers, "body": body},
            dict_converter=JsObject.fromEntries,
        )
        resp = await stub.fetch(JsRequest.new("https://hadron-state/rpc", init))
        if int(resp.status) != 200:
            err_text = str(await resp.text())[:200]
            raise RuntimeError(f"state DO rpc '{op}' returned {resp.status}: {err_text}")
        return json.loads(str(await resp.text())).get("result")

    base_url = _env_str(env, "HADRON_STATE_URL").rstrip("/")
    api_key = _env_str(env, "STATE_API_KEY")
    if not base_url or not api_key:
        raise RuntimeError(
            f"state backend unavailable (has_do={ns is not None}, has_key={bool(api_key)})"
        )
    headers["X-Hadron-State-Key"] = api_key
    init = to_js(
        {"method": "POST", "headers": headers, "body": body},
        dict_converter=JsObject.fromEntries,
    )
    resp = await js_fetch(JsRequest.new(f"{base_url}/rpc", init))
    if int(resp.status) != 200:
        raise RuntimeError(f"state HTTP rpc '{op}' returned {resp.status}")
    return json.loads(str(await resp.text())).get("result")


async def _external_fetch(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: str | None = None,
) -> tuple[int, str]:
    js_headers = JsHeaders.new()
    for k, v in (headers or {}).items():
        js_headers.set(k, v)
    opts: dict[str, Any] = {"method": method, "headers": js_headers}
    if body is not None:
        opts["body"] = body
    init = to_js(opts, dict_converter=JsObject.fromEntries)
    resp = await js_fetch(JsRequest.new(url, init))
    return int(resp.status), str(await resp.text())


async def _create_session(
    env: Any,
    user_id: str,
    provider_token: str,
    ttl_seconds: int = _SESSION_TTL,
) -> dict[str, Any]:
    now = time.time()
    session = {
        "session_id": secrets.token_urlsafe(32),
        "user_id": user_id,
        "role": "reviewer",
        "account": user_id,
        "provider_token": provider_token,
        "csrf_token": secrets.token_urlsafe(32),
        "created_at": now,
        "expires_at": now + ttl_seconds,
    }
    await _state_rpc(
        env,
        "setex",
        key=f"hadron:session:{session['session_id']}",
        ttl=ttl_seconds,
        value=json.dumps(session),
    )
    return session


async def _extract_session(request: Any, env: Any) -> dict[str, Any] | None:
    auth_header = _req_header(request, "authorization")
    session_id = ""
    if auth_header.lower().startswith("bearer "):
        session_id = auth_header[7:].strip()
    if not session_id:
        cookies = _parse_cookies(_req_header(request, "cookie"))
        session_id = cookies.get("hadron_session", "")
    if not session_id:
        return None
    raw = await _state_rpc(env, "get", key=f"hadron:session:{session_id}")
    if not raw:
        return None
    session = json.loads(raw)
    if float(session.get("expires_at", 0)) < time.time():
        return None
    return session


def _account_profile(
    login: str,
    *,
    name: str | None = None,
    avatar_url: str | None = None,
    html_url: str | None = None,
    bio: str | None = None,
    public_repos: int = 0,
    user_type: str = "User",
    auth_method: str = "oauth",
    session_token: str | None = None,
    csrf_token: str | None = None,
) -> dict[str, Any]:
    return {
        "login": login,
        "name": name or login,
        "avatar_url": avatar_url or f"https://github.com/{login}.png",
        "html_url": html_url or f"https://github.com/{login}",
        "bio": bio,
        "public_repos": public_repos,
        "type": user_type,
        "authenticated": True,
        "auth_method": auth_method,
        "token": None,
        "session_token": session_token,
        "csrf_token": csrf_token,
    }


def _session_cookies(session: dict[str, Any], secure: bool) -> list[tuple[str, str]]:
    samesite = "None" if secure else "Lax"
    return [
        (
            "Set-Cookie",
            _format_cookie(
                "hadron_session",
                session["session_id"],
                _SESSION_TTL,
                httponly=True,
                secure=secure,
                samesite=samesite,
            ),
        ),
        (
            "Set-Cookie",
            _format_cookie(
                "hadron_csrf",
                session["csrf_token"],
                _SESSION_TTL,
                httponly=False,
                secure=secure,
                samesite=samesite,
            ),
        ),
        ("X-Hadron-Session", session["session_id"]),
        ("X-CSRF-Token", session["csrf_token"]),
    ]


async def _handle_edge_route(request: Any, env: Any) -> Any | None:
    parsed = urllib.parse.urlparse(str(request.url))
    path = parsed.path
    method = str(request.method).upper()
    query = urllib.parse.parse_qs(parsed.query)
    secure = not _is_dev(env)

    if method == "OPTIONS":
        headers = _build_headers(request, env, content_type=None)
        init = to_js({"status": 204, "headers": headers}, dict_converter=JsObject.fromEntries)
        return JsResponse.new(None, init)

    if path == "/health/live" and method == "GET":
        return _json_response(
            request, env, {"status": "ok", "service": "hadron", "runtime": "cloudflare-workers"}
        )

    if path == "/api/v1/auth/github/login" and method == "GET":
        client_id = _env_str(env, "GITHUB_CLIENT_ID")
        if not client_id:
            return _json_response(
                request, env, {"oauth_available": False, "authorize_url": None, "client_id": None}
            )
        raw_redirect = query.get("redirect_uri", [None])[0]
        validated_redirect = None
        if raw_redirect:
            validated_redirect = _validate_redirect_uri(raw_redirect, env)
            if not validated_redirect:
                return _json_response(
                    request, env, {"detail": "Disallowed redirect_uri host."}, status=400
                )

        state = secrets.token_urlsafe(32)
        state_record = {
            "expires_at": time.time() + _OAUTH_STATE_TTL,
            "data": {"redirect_uri": validated_redirect},
            "consumed_at": None,
        }
        try:
            await _state_rpc(
                env,
                "setex",
                key=f"hadron:oauth_state:{state}",
                ttl=_OAUTH_STATE_TTL,
                value=json.dumps(state_record),
            )
        except Exception as exc:  # noqa: BLE001
            print(f"oauth_login state error: {type(exc).__name__}: {exc}", flush=True)
            return _json_response(
                request, env, {"detail": "Sign-in service unavailable. Please retry."}, status=503
            )

        url = (
            f"https://github.com/login/oauth/authorize"
            f"?client_id={urllib.parse.quote(client_id, safe='')}&scope=read:user,repo&state={state}"
        )
        if validated_redirect:
            url += f"&redirect_uri={urllib.parse.quote(validated_redirect, safe='')}"

        cookie = _format_cookie(
            "hadron_oauth_state",
            state,
            _OAUTH_STATE_TTL,
            httponly=True,
            secure=secure,
            samesite="Lax",
        )
        return _json_response(
            request,
            env,
            {"oauth_available": True, "authorize_url": url, "client_id": client_id, "state": state},
            extra_headers=[("Set-Cookie", cookie)],
        )

    if path == "/api/v1/auth/github/callback" and method == "POST":
        client_id = _env_str(env, "GITHUB_CLIENT_ID")
        client_secret = _env_str(env, "GITHUB_CLIENT_SECRET")
        if not client_id or not client_secret:
            return _json_response(
                request,
                env,
                {"detail": "GitHub OAuth client credentials are not configured on the server."},
                status=400,
            )

        try:
            payload = json.loads(await request.text() or "{}")
        except Exception:  # noqa: BLE001
            return _json_response(request, env, {"detail": "Invalid JSON body."}, status=400)

        code = str(payload.get("code") or "").strip()
        state = str(payload.get("state") or "").strip()
        if not code or not state:
            return _json_response(
                request,
                env,
                {"detail": "Missing OAuth code or state parameter (CSRF verification failed)."},
                status=403,
            )

        cookies = _parse_cookies(_req_header(request, "cookie"))
        browser_state = cookies.get("hadron_oauth_state") or _req_header(request, "x-oauth-state")
        if not browser_state or not hmac.compare_digest(browser_state, state):
            return _json_response(
                request,
                env,
                {"detail": "OAuth state does not match the initiating browser."},
                status=403,
            )

        try:
            raw_state = await _state_rpc(env, "getdel", key=f"hadron:oauth_state:{state}")
        except Exception as exc:  # noqa: BLE001
            print(f"oauth_callback state error: {type(exc).__name__}: {exc}", flush=True)
            return _json_response(
                request, env, {"detail": "Sign-in service unavailable. Please retry."}, status=503
            )
        state_item = json.loads(raw_state) if raw_state else None
        if not state_item or float(state_item.get("expires_at", 0)) < time.time():
            return _json_response(
                request,
                env,
                {"detail": "Invalid or expired OAuth state parameter (CSRF verification failed)."},
                status=403,
            )
        state_data = state_item.get("data") or {}

        form: dict[str, str] = {
            "client_id": client_id.strip(),
            "client_secret": client_secret.strip(),
            "code": code,
        }
        if state_data.get("redirect_uri"):
            form["redirect_uri"] = str(state_data["redirect_uri"])

        status_code, body_text = await _external_fetch(
            "https://github.com/login/oauth/access_token",
            method="POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "Hadron-PR-Review",
            },
            body=urllib.parse.urlencode(form),
        )
        token_data: dict[str, Any] = {}
        if body_text:
            try:
                token_data = json.loads(body_text)
            except Exception:  # noqa: BLE001
                parsed_form = urllib.parse.parse_qs(body_text)
                token_data = {k: v[0] for k, v in parsed_form.items() if v}
        access_token = token_data.get("access_token")
        if not access_token:
            err_code = str(token_data.get("error") or "").strip()
            err_desc = str(token_data.get("error_description") or "").strip()
            print(
                f"oauth_token_exchange_failed status={status_code} error={err_code or 'none'} "
                f"has_desc={bool(err_desc)} body_len={len(body_text)}",
                flush=True,
            )
            detail = (
                err_desc
                or (f"GitHub OAuth error: {err_code}" if err_code else None)
                or f"Failed to retrieve access token from GitHub (HTTP {status_code})"
            )
            return _json_response(request, env, {"detail": detail}, status=401)

        api_base = _env_str(env, "GITHUB_API_BASE_URL", "https://api.github.com").rstrip("/")
        user_status, user_text = await _external_fetch(
            f"{api_base}/user",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "AI-PR-Review-Agent",
            },
        )
        if user_status != 200:
            return _json_response(
                request,
                env,
                {"detail": "Failed to fetch user profile from GitHub"},
                status=user_status,
            )
        user = json.loads(user_text)

        try:
            session = await _create_session(env, user["login"], access_token)
        except Exception:  # noqa: BLE001
            return _json_response(
                request, env, {"detail": "Session service unavailable. Please retry."}, status=503
            )

        clear_state = (
            "Set-Cookie",
            _format_cookie(
                "hadron_oauth_state", "", 0, httponly=True, secure=secure, samesite="Lax"
            ),
        )
        return _json_response(
            request,
            env,
            _account_profile(
                user["login"],
                name=user.get("name"),
                avatar_url=user.get("avatar_url"),
                html_url=user.get("html_url"),
                bio=user.get("bio"),
                public_repos=int(user.get("public_repos") or 0),
                user_type=user.get("type") or "User",
                auth_method="oauth",
                session_token=session["session_id"],
                csrf_token=session["csrf_token"],
            ),
            extra_headers=[clear_state, *_session_cookies(session, secure)],
        )

    if path == "/api/v1/auth/me" and method == "GET":
        try:
            session = await _extract_session(request, env)
        except Exception:  # noqa: BLE001
            return _json_response(
                request, env, {"detail": "Session service unavailable. Please retry."}, status=503
            )
        if not session:
            return _json_response(request, env, {"detail": "Authentication required."}, status=401)
        login = session["user_id"]
        role = session.get("role", "reviewer")
        return _json_response(
            request,
            env,
            _account_profile(
                login,
                bio=f"Authenticated via session as {role}",
                auth_method="session",
                session_token=session["session_id"],
            ),
        )

    if path == "/api/v1/auth/logout" and method == "POST":
        try:
            session = await _extract_session(request, env)
            if session:
                await _state_rpc(env, "delete", key=f"hadron:session:{session['session_id']}")
        except Exception:  # noqa: BLE001
            return _json_response(
                request,
                env,
                {"detail": "Session revocation unavailable. Please retry."},
                status=503,
            )
        clear = [
            ("Set-Cookie", _format_cookie("hadron_session", "", 0, httponly=True, secure=secure)),
            ("Set-Cookie", _format_cookie("hadron_csrf", "", 0, httponly=False, secure=secure)),
            ("Set-Cookie", _format_cookie("hadron_token", "", 0, httponly=True, secure=secure)),
        ]
        return _json_response(
            request,
            env,
            {"status": "logged_out", "message": "Session invalidated successfully."},
            extra_headers=clear,
        )

    if path == "/api/v1/auth/connect" and method == "POST":
        try:
            payload = json.loads(await request.text() or "{}")
        except Exception:  # noqa: BLE001
            return _json_response(request, env, {"detail": "Invalid JSON body."}, status=400)
        account_name = str(payload.get("account") or "").strip()
        token = str(payload.get("token") or "").strip()
        if not account_name:
            return _json_response(
                request, env, {"detail": "Account username cannot be empty"}, status=400
            )
        if not token or token in ("ghp_test", "ghp_development_token_placeholder"):
            return _json_response(
                request,
                env,
                {"detail": "Sign in with GitHub or provide a valid personal access token."},
                status=401,
            )
        api_base = _env_str(env, "GITHUB_API_BASE_URL", "https://api.github.com").rstrip("/")
        user_status, user_text = await _external_fetch(
            f"{api_base}/user",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "AI-PR-Review-Agent",
            },
        )
        if user_status != 200:
            return _json_response(
                request,
                env,
                {"detail": "GitHub token verification failed. Check your token and try again."},
                status=401,
            )
        user = json.loads(user_text)
        login = user.get("login") or account_name
        try:
            session = await _create_session(env, login, token)
        except Exception:  # noqa: BLE001
            return _json_response(
                request, env, {"detail": "Session service unavailable. Please retry."}, status=503
            )
        return _json_response(
            request,
            env,
            _account_profile(
                login,
                name=user.get("name"),
                avatar_url=user.get("avatar_url"),
                html_url=user.get("html_url"),
                bio=user.get("bio"),
                public_repos=int(user.get("public_repos") or 0),
                user_type=user.get("type") or "User",
                auth_method="token",
                session_token=session["session_id"],
                csrf_token=session["csrf_token"],
            ),
            extra_headers=_session_cookies(session, secure),
        )

    if path == "/api/v1/auth/repos" and method == "GET":
        try:
            session = await _extract_session(request, env)
        except Exception:  # noqa: BLE001
            return _json_response(
                request, env, {"detail": "Session service unavailable. Please retry."}, status=503
            )
        if not session:
            return _json_response(request, env, {"detail": "Authentication required."}, status=401)
        account = str(query.get("account", [""])[0]).strip()
        if not account:
            return _json_response(
                request, env, {"detail": "Missing account query parameter."}, status=400
            )
        authorized_account = str(session.get("account") or session.get("user_id") or "")
        if session.get("role") != "admin" and account.lower() != authorized_account.lower():
            return _json_response(
                request,
                env,
                {"detail": "Cannot list repositories for another workspace."},
                status=403,
            )
        provider_token = session.get("provider_token") or ""
        req_headers = {"Accept": "application/vnd.github+json", "User-Agent": "AI-PR-Review-Agent"}
        if provider_token and provider_token not in (
            "ghp_test",
            "ghp_development_token_placeholder",
        ):
            req_headers["Authorization"] = f"Bearer {provider_token}"
        api_base = _env_str(env, "GITHUB_API_BASE_URL", "https://api.github.com").rstrip("/")
        gh_status, gh_text = await _external_fetch(
            f"{api_base}/users/{urllib.parse.quote(account, safe='')}/repos?per_page=100&sort=updated",
            headers=req_headers,
        )
        if gh_status != 200:
            return _json_response(request, env, [])
        raw_repos = json.loads(gh_text)
        repos = [
            {
                "id": r.get("id", idx + 1),
                "name": r.get("name", ""),
                "full_name": r.get("full_name", f"{account}/{r.get('name', '')}"),
                "description": r.get("description"),
                "html_url": r.get("html_url", f"https://github.com/{account}/{r.get('name', '')}"),
                "default_branch": r.get("default_branch", "main"),
                "open_issues_count": r.get("open_issues_count", 0),
                "stargazers_count": r.get("stargazers_count", 0),
                "private": bool(r.get("private", False)),
                "updated_at": r.get("updated_at"),
                "status": "connected" if "Authorization" in req_headers else "discovered",
                "review_count": 0,
                "last_review_at": None,
            }
            for idx, r in enumerate(raw_repos)
        ]
        return _json_response(request, env, repos)

    return None


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        edge_response = await _handle_edge_route(request, self.env)
        if edge_response is not None:
            return edge_response

        global _ENTRYPOINT
        if _ENTRYPOINT is None:
            _bootstrap(self.env)
            from workers import asgi
            from backend.main import app

            _ENTRYPOINT = asgi.entrypoint(app)
        return await _ENTRYPOINT.fetch(self, request)

    async def queue(self, batch, env, ctx):
        """Cloudflare Queues consumer: runs review/ingest jobs off the HTTP path."""
        _bootstrap(env)
        from backend.job_queue.cf_consumer import handle_queue_batch

        await handle_queue_batch(batch)

    async def scheduled(self, controller, env, ctx):
        """Cron trigger: keepalive heartbeat + queue-health logging."""
        _bootstrap(env)
        from backend.job_queue.cf_consumer import run_scheduled_maintenance

        await run_scheduled_maintenance(controller)
