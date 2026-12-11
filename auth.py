"""Optional dashboard login: one password, then a signed 90-day cookie.

Same model as the MagdiNet dashboard. DASHBOARD_PASSWORD unset = no login (dev,
tests); set (>= 10 chars) = every request needs the cookie, except /login and
requests from the container's own loopback (the compose healthcheck and
scripts/check_dashboard_content.py).

The cookie signing key mixes a random secret kept in data/cache/.session_secret
(the only writable path) with the password, so changing either logs every
browser out.
"""
import hashlib
import hmac
import logging
import os
import secrets
import socket
import threading
import time
import urllib.parse
from pathlib import Path

from flask import Response, jsonify, redirect, request

log = logging.getLogger("auth")

COOKIE = "pilot_session"
TTL = 90 * 86400
FAIL_LIMIT = 10
FAIL_WINDOW = 900
FAIL_MAX_KEYS = 1024
MIN_PASSWORD = 10
SECRET_FILE = Path(__file__).resolve().parent / "data" / "cache" / ".session_secret"

LOGIN_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>Login</title>
<style>
body{font-family:system-ui,sans-serif;display:flex;min-height:100vh;margin:0;align-items:center;justify-content:center;background:#0d1117;color:#e6edf3}
form{display:flex;flex-direction:column;gap:12px;width:min(320px,calc(100vw - 32px))}
input,button{font:inherit;padding:10px 12px;border-radius:6px;border:1px solid #30363d;box-sizing:border-box;background:#161b22;color:inherit}
button{cursor:pointer}
.err{color:#f85149;margin:0}
.hid{position:absolute;opacity:0;pointer-events:none;height:0;padding:0;border:0}
</style></head><body>
<form method="post" action="/_dash-update-component">
<input class="hid" type="text" name="username" value="pilot" autocomplete="username" tabindex="-1" aria-hidden="true">
<input type="password" name="password" placeholder="Password" autocomplete="current-password" required autofocus>
<!--ERR--><button type="submit">Log in</button>
</form></body></html>"""


class Auth:
    def __init__(self, password: str, secret: str, trusted_hosts=("nginx-proxy-manager",)):
        if len(password) < MIN_PASSWORD:
            raise RuntimeError(f"DASHBOARD_PASSWORD must contain at least {MIN_PASSWORD} characters")
        self.password = password
        self.secret = secret
        self.trusted_hosts = list(trusted_hosts)
        self._failures: dict = {}
        self._lock = threading.Lock()
        self._proxy_cache: tuple = (0.0, frozenset())

    # --- session cookie -------------------------------------------------
    def _sig(self, exp: int) -> str:
        key = hmac.new(self.secret.encode(), self.password.encode(), hashlib.sha256).digest()
        return hmac.new(key, f"v1.{exp}".encode(), hashlib.sha256).hexdigest()

    def make_session(self) -> str:
        exp = int(time.time()) + TTL
        return f"{exp}.{self._sig(exp)}"

    def valid_session(self, value) -> bool:
        exp_s, _, sig = (value or "")[:128].partition(".")
        if not (exp_s.isascii() and exp_s.isdigit()) or int(exp_s) < time.time():
            return False
        return hmac.compare_digest(sig.encode(), self._sig(int(exp_s)).encode())

    # --- client address (for the failure limiter only) -------------------
    def _proxy_ips(self) -> frozenset:
        built, ips = self._proxy_cache
        if time.time() - built < 30:
            return ips
        found = set()
        for name in self.trusted_hosts:
            try:
                found.update(info[4][0] for info in socket.getaddrinfo(name, None))
            except OSError:
                pass
        self._proxy_cache = (time.time(), frozenset(found))
        return self._proxy_cache[1]

    def client(self) -> str:
        # NPM appends the real peer as the LAST X-Forwarded-For entry; believe it
        # only when the TCP peer is the proxy itself.
        peer = request.remote_addr or ""
        if peer in self._proxy_ips():
            fwd = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
            if fwd:
                return fwd
        return peer

    @staticmethod
    def is_loopback() -> bool:
        return request.remote_addr in ("127.0.0.1", "::1") and "X-Forwarded-For" not in request.headers

    # --- request handling -------------------------------------------------
    def guard(self):
        if request.path == "/login" or self.is_loopback() or self.valid_session(request.cookies.get(COOKIE)):
            return None
        # NPM host 16 only lets GET /, and POST /_dash-update-component, through to the app (everything
        # else is 404 there), so the login page lives at "/" and its form posts to the callback path.
        # Dash's own callbacks are JSON; a urlencoded form POST is unambiguously the login form.
        if request.path == "/" and request.method in ("GET", "HEAD"):
            return self._page()
        if request.method == "POST" and request.path == "/_dash-update-component" \
                and request.mimetype == "application/x-www-form-urlencoded":
            return self.login()
        return jsonify({"error": "login required"}), 401

    def _page(self, error: str = "", status: int = 200) -> Response:
        html = LOGIN_HTML.replace("<!--ERR-->", f'<p class="err">{error}</p>' if error else "")
        resp = Response(html, status=status, mimetype="text/html")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def login(self):
        if request.method == "GET":
            if self.valid_session(request.cookies.get(COOKIE)):
                return redirect("/", code=303)
            return self._page()
        client = self.client()
        now = time.time()
        with self._lock:
            if len(self._failures) > FAIL_MAX_KEYS:
                for k in [k for k, v in self._failures.items() if not any(now - t < FAIL_WINDOW for t in v)]:
                    del self._failures[k]
            recent = [t for t in self._failures.get(client, []) if now - t < FAIL_WINDOW]
            self._failures[client] = recent
            blocked = len(recent) >= FAIL_LIMIT
        if blocked:
            return self._page("Too many attempts, try again later.", 429)
        body = request.get_data(cache=False)
        if len(body) > 4096:
            return self._page("Bad request.", 413)
        provided = urllib.parse.parse_qs(body.decode("utf-8", "replace")).get("password", [""])[0]
        if not secrets.compare_digest(provided.encode(), self.password.encode()):
            with self._lock:
                self._failures.setdefault(client, []).append(now)
            log.warning("login failed from %s", "".join(c if 32 <= ord(c) < 127 else "?" for c in client)[:60])
            time.sleep(1)
            return self._page("Wrong password.", 401)
        with self._lock:
            self._failures.pop(client, None)
        resp = redirect("/", code=303)
        resp.set_cookie(COOKIE, self.make_session(), max_age=TTL, path="/", httponly=True, samesite="Lax",
                        secure=request.headers.get("X-Forwarded-Proto") == "https")
        return resp


def _load_secret(path: Path = SECRET_FILE) -> str:
    try:
        return path.read_text().strip() or _new_secret(path)
    except FileNotFoundError:
        return _new_secret(path)


def _new_secret(path: Path) -> str:
    secret = secrets.token_hex(32)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(secret)
    except OSError as exc:
        log.warning("cannot persist session secret (%s); logins will not survive a restart", exc)
    return secret


def install(server, password=None, secret_path: Path = SECRET_FILE):
    """Attach the login to a Flask server. No password configured = no-op."""
    password = os.environ.get("DASHBOARD_PASSWORD", "") if password is None else password
    if not password:
        log.warning("DASHBOARD_PASSWORD not set: dashboard is OPEN")
        return None
    hosts = [h.strip() for h in os.environ.get("TRUSTED_PROXY_HOSTS", "nginx-proxy-manager").split(",") if h.strip()]
    a = Auth(password, _load_secret(secret_path), hosts)
    server.before_request(a.guard)
    server.add_url_rule("/login", "pilot_login", a.login, methods=["GET", "POST"])
    return a
