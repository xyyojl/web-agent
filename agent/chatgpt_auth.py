"""Sign in with ChatGPT for the local Web Agent CLI."""

import argparse
import base64
import hashlib
import json
import os
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Full, Queue
import secrets
import sys
from tempfile import NamedTemporaryFile
from threading import Thread
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4
import webbrowser

import httpx
import jwt
from dotenv import load_dotenv
from filelock import FileLock, Timeout as LockTimeout

from agent.exceptions import LLMProviderStopped

API_ROOT = "https://api.openai.com/v1"
USAGE_URL = "https://chatgpt.com/settings/usage"
_ISSUER = "https://auth.openai.com"
_AUTHORIZE = f"{_ISSUER}/api/accounts/authorize"
_TOKEN = f"{_ISSUER}/api/accounts/oauth/token"
_JWKS = f"{_ISSUER}/.well-known/jwks.json"
_NEW_CLIENT = "dynamic_agent_client"
_PLAN_SCOPE = "chatgpt.tokens.use.direct"
_SCOPES = f"openid profile email offline_access resource.invoke {_PLAN_SCOPE}"
_CALLBACK = "/auth/callback"
_AUTH_TIMEOUT = 15


def _profile_name() -> str:
    return os.getenv("WEBAGENT_CHATGPT_PROFILE", "default").strip() or "default"


@contextmanager
def _locked_store():
    root = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
    directory = root / "web-agent" / "chatgpt"
    path = directory / "sessions.json"
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix" and directory.stat().st_mode & 0o077:
            raise LLMProviderStopped(f"ChatGPT 凭据目录需要仅所有者权限（0700）：{directory}")
        with FileLock(directory / "sessions.lock", timeout=45, mode=0o600):
            if path.exists():
                if os.name == "posix" and path.stat().st_mode & 0o077:
                    raise LLMProviderStopped(f"ChatGPT 凭据文件需要仅所有者权限（0600）：{path}")
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data.get("host_id"), str) or not isinstance(data.get("profiles"), dict):
                    raise ValueError("invalid store")
            else:
                data = {"host_id": f"urn:uuid:{uuid4()}", "profiles": {}}
            yield path, data
    except (OSError, ValueError, AttributeError, LockTimeout):
        raise LLMProviderStopped(f"无法读取或更新 ChatGPT 凭据：{path}") from None


def _save(path: Path, data: dict) -> None:
    # NamedTemporaryFile creates the file with owner-only permissions on Unix.
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _oauth_token(form: dict[str, str]) -> dict:
    response = httpx.post(_TOKEN, data={**form, "resource": API_ROOT}, timeout=_AUTH_TIMEOUT)
    if response.status_code >= 500 or response.status_code in (408, 429):
        response.raise_for_status()
    if response.status_code != 200:
        raise LLMProviderStopped("ChatGPT 登录或续期失败，请重新运行 python -m agent.chatgpt_auth login")
    payload = response.json()
    if not isinstance(payload, dict):
        raise LLMProviderStopped("ChatGPT 返回了无效的 OAuth 凭据")
    return payload


def _credentials(payload: dict, prior_scopes: str = "") -> dict:
    scope = payload.get("scope", prior_scopes)
    expires_in = payload.get("expires_in")
    access_token = payload.get("access_token")
    refresh_token = payload.get("refresh_token")
    if not isinstance(scope, str) or _PLAN_SCOPE not in scope.split():
        raise LLMProviderStopped("该 ChatGPT 登录未授权使用套餐额度")
    if (
        not isinstance(access_token, str) or not access_token
        or not isinstance(refresh_token, str) or not refresh_token
        or type(expires_in) is not int or expires_in <= 0
        or str(payload.get("token_type")).lower() != "bearer"
    ):
        raise LLMProviderStopped("ChatGPT OAuth 凭据缺少必要字段")
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "scope": scope,
        "expires_at": time.time() + expires_in,
    }


def _verify_identity(id_token: str, client_id: str, nonce: str) -> dict:
    header = jwt.get_unverified_header(id_token)
    key_id = header.get("kid")
    if header.get("alg") != "RS256" or not isinstance(key_id, str) or not key_id:
        raise LLMProviderStopped("ChatGPT 身份令牌缺少有效的签名信息")

    # Use the same TLS trust and proxy settings as the OAuth token exchange.
    try:
        response = httpx.get(_JWKS, timeout=_AUTH_TIMEOUT)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise LLMProviderStopped(
            f"获取 ChatGPT 签名公钥失败（HTTP {exc.response.status_code}），请重新运行 login。"
        ) from None
    except httpx.RequestError as exc:
        raise LLMProviderStopped(
            f"无法连接 ChatGPT 公钥端点（{type(exc).__name__}）。"
            "请检查到 auth.openai.com 的网络、代理或 CA 配置，再重新运行 login。"
        ) from None

    try:
        keys = jwt.PyJWKSet.from_dict(response.json()).keys
    except (AttributeError, ValueError, jwt.PyJWTError):
        raise LLMProviderStopped("ChatGPT 公钥端点返回了无效的密钥集，请重新运行 login。") from None
    matching_keys = [
        key for key in keys
        if key.key_id == key_id and key.algorithm_name == "RS256"
        and key.public_key_use in (None, "sig")
    ]
    if len(matching_keys) != 1:
        raise LLMProviderStopped("未找到与本次 ChatGPT 登录匹配的签名公钥，请重新运行 login。")

    claims = jwt.decode(
        id_token, matching_keys[0].key, algorithms=["RS256"], issuer=_ISSUER, audience=client_id,
        options={"require": ["iss", "aud", "sub", "exp", "iat", "nonce"]}, leeway=5,
    )
    if not isinstance(claims["nonce"], str) or not secrets.compare_digest(
        claims["nonce"].encode(), nonce.encode(),
    ):
        raise LLMProviderStopped("ChatGPT 登录的身份校验失败")
    if not isinstance(claims["sub"], str) or not claims["sub"].strip():
        raise LLMProviderStopped("ChatGPT 登录未返回有效身份")
    return claims


def _authorize(parameters: dict[str, str]) -> tuple[dict[str, list[str]], str]:
    callbacks: Queue[dict[str, list[str]]] = Queue(maxsize=1)

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path != _CALLBACK or query.get("state") != [parameters["state"]]:
                self.send_error(400)
                return
            try:
                callbacks.put_nowait(query)
            except Full:
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b"Web Agent received the sign-in response. Return to the terminal.")

        def log_message(self, format: str, *args: object) -> None:
            pass  # The callback URL carries the OAuth authorization code.

    with ThreadingHTTPServer(("127.0.0.1", 0), CallbackHandler) as server:
        redirect_uri = f"http://127.0.0.1:{server.server_port}{_CALLBACK}"
        url = f"{_AUTHORIZE}?{urlencode({**parameters, 'redirect_uri': redirect_uri})}"
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            print("Continue with ChatGPT。请在浏览器中完成登录和套餐额度授权。", flush=True)
            if not webbrowser.open(url):
                print(f"请在本机浏览器中打开此登录链接：\n{url}", flush=True)
            return callbacks.get(timeout=180), redirect_uri
        except Empty:
            raise LLMProviderStopped("ChatGPT 登录已超时，请重新运行 login") from None
        finally:
            server.shutdown()
            worker.join()


def login() -> None:
    profile = _profile_name()
    with _locked_store() as (path, data):
        host_id = data["host_id"]
        previous = data["profiles"].get(profile, {})
        if not path.exists():
            _save(path, data)

    verifier = secrets.token_urlsafe(48)
    nonce = secrets.token_urlsafe(32)
    client_id = previous.get("client_id", _NEW_CLIENT)
    parameters = {
        "client_id": client_id,
        "ext_agent_host_id": host_id,
        "response_type": "code",
        "scope": _SCOPES,
        "resource": API_ROOT,
        "state": secrets.token_urlsafe(32),
        "nonce": nonce,
        "code_challenge_method": "S256",
        "code_challenge": base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).decode().rstrip("="),
    }
    if client_id == _NEW_CLIENT:
        parameters["agent_name_hint"] = "Web Agent"
    elif previous.get("needs_consent"):
        parameters["prompt"] = "consent"
    callback, redirect_uri = _authorize(parameters)
    if "error" in callback or len(callback.get("code", [])) != 1:
        raise LLMProviderStopped("ChatGPT 登录未完成")
    issued_ids = callback.get("client_id", [])
    if client_id == _NEW_CLIENT:
        if len(issued_ids) != 1 or not issued_ids[0].startswith("oaiapp_"):
            raise LLMProviderStopped("ChatGPT 未返回新的客户端 ID")
        client_id = issued_ids[0]
        with _locked_store() as (path, data):
            if profile in data["profiles"]:
                raise LLMProviderStopped("此 ChatGPT 配置已被另一登录更新，请重新运行 login")
            data["profiles"][profile] = {"client_id": client_id}
            _save(path, data)
    elif issued_ids and issued_ids != [client_id]:
        raise LLMProviderStopped("ChatGPT 返回了不同的客户端 ID")

    payload = _oauth_token({
        "grant_type": "authorization_code", "client_id": client_id,
        "code": callback["code"][0], "code_verifier": verifier, "redirect_uri": redirect_uri,
    })
    if not isinstance(payload.get("id_token"), str):
        raise LLMProviderStopped("ChatGPT 登录未返回身份令牌")
    claims = _verify_identity(payload["id_token"], client_id, nonce)
    with _locked_store() as (path, data):
        current = data["profiles"].get(profile, {})
        if current.get("client_id", client_id) != client_id or current.get("subject", claims["sub"]) != claims["sub"]:
            raise LLMProviderStopped("此配置名称已绑定其他 ChatGPT 登录，请使用新的 WEBAGENT_CHATGPT_PROFILE")
        scope = payload.get("scope")
        if not isinstance(scope, str) or _PLAN_SCOPE not in scope.split():
            data["profiles"][profile] = {
                "client_id": client_id, "subject": claims["sub"], "needs_consent": True,
            }
            _save(path, data)
            raise LLMProviderStopped("该 ChatGPT 登录未授权使用套餐额度，请重新运行 login")
        data["profiles"][profile] = {
            "client_id": client_id,
            "subject": claims["sub"],
            "email": claims.get("email"),
            **_credentials(payload),
        }
        _save(path, data)
    print(f"ChatGPT 套餐额度已授权。配置：{profile}，账号：{claims.get('email') or claims['sub']}")


def access_token() -> str:
    with _locked_store() as (path, data):
        session = data["profiles"].get(_profile_name(), {})
        token = session.get("access_token")
        if not token or session.get("needs_consent") or _PLAN_SCOPE not in session.get("scope", "").split():
            raise LLMProviderStopped("请先运行 uv run python -m agent.chatgpt_auth login 授权 ChatGPT 套餐")
        if session["expires_at"] > time.time() + 60:
            return token
        payload = _oauth_token({
            "grant_type": "refresh_token", "client_id": session["client_id"],
            "refresh_token": session["refresh_token"],
        })
        session.update(_credentials(payload, session["scope"]))
        _save(path, data)
        return session["access_token"]


def _logout() -> None:
    with _locked_store() as (path, data):
        session = data["profiles"].get(_profile_name(), {})
        if not session.get("refresh_token"):
            print("此配置尚未登录 ChatGPT。")
            return
        revoked = False
        try:
            document = httpx.get(f"{_ISSUER}/.well-known/openid-configuration", timeout=_AUTH_TIMEOUT)
            document.raise_for_status()
            endpoint = httpx.URL(document.json()["revocation_endpoint"])
            if endpoint.scheme == "https" and endpoint.host == "auth.openai.com":
                response = httpx.post(endpoint, data={
                    "token": session["refresh_token"], "token_type_hint": "refresh_token",
                    "client_id": session["client_id"],
                }, timeout=_AUTH_TIMEOUT)
                revoked = response.status_code == 200
        except (httpx.HTTPError, KeyError, ValueError, TypeError):
            pass
        for key in ("access_token", "refresh_token", "scope", "expires_at"):
            session.pop(key, None)
        _save(path, data)
    print("已清除本地 ChatGPT 凭据。")
    if not revoked:
        print(f"远端撤销未确认。可在 ChatGPT 设置中断开 Web Agent：{USAGE_URL}")


def _list_models() -> None:
    response = httpx.get(
        f"{API_ROOT}/models", headers={"Authorization": f"Bearer {access_token()}"},
        timeout=_AUTH_TIMEOUT,
    )
    response.raise_for_status()
    models = [model for model in response.json()["models"] if model["visibility"] == "list"]
    if not models:
        raise LLMProviderStopped("此 ChatGPT 连接没有可用模型")
    for model in models:
        print(f"{model['slug']}\t{model['display_name']}")


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="管理 Web Agent 的 ChatGPT 套餐连接")
    parser.add_argument("command", choices=("login", "models", "logout"))
    args = parser.parse_args()
    try:
        {"login": login, "models": _list_models, "logout": _logout}[args.command]()
    except LLMProviderStopped as exc:
        print(exc.message, file=sys.stderr)
        return 1
    except (httpx.HTTPError, jwt.PyJWTError, KeyError, ValueError, OSError) as exc:
        print(f"ChatGPT 连接操作失败（{type(exc).__name__}）", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
