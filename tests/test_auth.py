"""Offline tests for the dashboard login: tiny Flask app, no Dash, no network."""
import time

import pytest
from flask import Flask

import auth

PW = "correct-horse-battery"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    srv = Flask(__name__)

    @srv.route("/")
    def index():
        return "dash-index"

    @srv.route("/_dash-update-component", methods=["POST"])
    def cb():
        return "secret-data"

    a = auth.install(srv, password=PW, secret_path=tmp_path / "secret")
    a._proxy_cache = (time.time() + 1e9, frozenset({"10.0.0.2"}))  # pretend NPM is 10.0.0.2
    c = srv.test_client()
    c.a = a
    return c


def login(c, pw=PW, **kw):
    return c.post("/login", data={"password": pw}, headers={"X-Forwarded-Proto": "https"}, **kw)


def test_unset_password_installs_nothing(tmp_path):
    srv = Flask(__name__)
    assert auth.install(srv, password="", secret_path=tmp_path / "s") is None
    assert not srv.before_request_funcs


def test_short_password_refused(tmp_path):
    with pytest.raises(RuntimeError):
        auth.install(Flask(__name__), password="short", secret_path=tmp_path / "s")


def test_unauthenticated_blocked(client):
    r = client.get("/", environ_base={"REMOTE_ADDR": "10.0.0.2"}, headers={"X-Forwarded-For": "8.8.8.8"})
    assert r.status_code == 200 and b"dash-index" not in r.data and b'type="password"' in r.data
    r = client.post("/_dash-update-component", environ_base={"REMOTE_ADDR": "10.0.0.2"},
                    headers={"X-Forwarded-For": "8.8.8.8"})
    assert r.status_code == 401 and b"secret-data" not in r.data


def test_login_wrong_and_right(client):
    r = login(client, "wrong-password-1")
    assert r.status_code == 401 and "Set-Cookie" not in r.headers
    r = login(client)
    assert r.status_code == 303
    cookie = r.headers["Set-Cookie"]
    assert "pilot_session=" in cookie and "HttpOnly" in cookie and "Secure" in cookie and "SameSite=Lax" in cookie
    assert "Max-Age=7776000" in cookie
    assert client.get("/", headers={"X-Forwarded-For": "8.8.8.8"}).data == b"dash-index"
    assert client.post("/_dash-update-component", headers={"X-Forwarded-For": "8.8.8.8"}).data == b"secret-data"


def test_forged_and_expired_cookies_rejected(client):
    a = client.a
    exp = int(time.time()) + 100
    for bad in ("", "x", f"{exp}.deadbeef", f"{int(time.time()) - 5}.{a._sig(int(time.time()) - 5)}", "9" * 300):
        client.set_cookie("pilot_session", bad)
        assert b"dash-index" not in client.get("/", headers={"X-Forwarded-For": "1.1.1.1"}).data


def test_password_change_invalidates_cookie(client, tmp_path):
    token = client.a.make_session()
    other = auth.Auth("another-long-password", client.a.secret)
    assert not other.valid_session(token)
    assert client.a.valid_session(token)


def test_loopback_exempt_but_not_when_proxied(client):
    assert client.get("/", environ_base={"REMOTE_ADDR": "127.0.0.1"}).data == b"dash-index"
    r = client.get("/", environ_base={"REMOTE_ADDR": "127.0.0.1"}, headers={"X-Forwarded-For": "8.8.8.8"})
    assert b"dash-index" not in r.data


def test_failure_limiter_per_real_client(client):
    env = {"REMOTE_ADDR": "10.0.0.2"}
    for _ in range(auth.FAIL_LIMIT):
        assert client.post("/login", data={"password": "nope-nope-nope"}, environ_base=env,
                           headers={"X-Forwarded-For": "6.6.6.6"}).status_code == 401
    r = client.post("/login", data={"password": PW}, environ_base=env, headers={"X-Forwarded-For": "6.6.6.6"})
    assert r.status_code == 429  # even the right password is refused while locked
    r = client.post("/login", data={"password": PW}, environ_base=env, headers={"X-Forwarded-For": "7.7.7.7"})
    assert r.status_code == 303  # another client is unaffected


def test_forwarded_header_ignored_when_peer_is_not_the_proxy(client):
    env = {"REMOTE_ADDR": "10.9.9.9"}  # some other container
    for i in range(auth.FAIL_LIMIT):
        client.post("/login", data={"password": "nope-nope-nope"}, environ_base=env,
                    headers={"X-Forwarded-For": f"1.1.1.{i}"})
    r = client.post("/login", data={"password": PW}, environ_base=env, headers={"X-Forwarded-For": "2.2.2.2"})
    assert r.status_code == 429


def test_oversized_body_rejected(client):
    assert client.post("/login", data={"password": "a" * 5000}).status_code == 413


def test_secret_persists_and_is_private(tmp_path):
    p = tmp_path / "secret"
    first = auth._load_secret(p)
    assert auth._load_secret(p) == first
    assert oct(p.stat().st_mode & 0o777) == "0o600"


def test_login_form_works_through_the_only_post_path_npm_allows(client):
    h = {"X-Forwarded-For": "8.8.8.8", "X-Forwarded-Proto": "https"}
    url = "/_dash-update-component"
    r = client.post(url, data={"password": "wrong-password-1"}, headers=h)
    assert r.status_code == 401 and b"secret-data" not in r.data
    r = client.post(url, data={"password": PW}, headers=h)
    assert r.status_code == 303 and "pilot_session=" in r.headers["Set-Cookie"]
    assert client.post(url, json={"x": 1}, headers=h).data == b"secret-data"


def test_json_callback_without_cookie_is_not_a_login(client):
    r = client.post("/_dash-update-component", json={"password": PW}, headers={"X-Forwarded-For": "8.8.8.8"})
    assert r.status_code == 401 and "Set-Cookie" not in r.headers
