"""Security-focused behaviour of the gateway."""

import httpx
import pytest

from infergate.app import create_app
from infergate.config import Env, parse_config
from infergate.providers.openai_compat import OpenAICompatProvider
from tests.conftest import BASE_CONFIG, Gateway

UPSTREAM_CONFIG = """
[gateway]
retry_backoff_ms = 0
[[providers]]
name = "up"
type = "openai"
base_url = "http://upstream.invalid/v1"
[[models]]
alias = "m"
targets = [{provider = "up", model = "real"}]
"""


def upstream_gateway(tmp_path, handler):
    from fastapi.testclient import TestClient

    cfg = parse_config(UPSTREAM_CONFIG)
    prov = OpenAICompatProvider(
        "up", "http://upstream.invalid/v1", "sk-secret", transport=httpx.MockTransport(handler)
    )
    env = Env(database_url=f"sqlite:///{tmp_path / 'u.db'}", admin_key="adm", _env_file=None)
    app = create_app(cfg, env, {"up": prov})
    _, secret = app.state.keys.create("t")
    return TestClient(app), {"Authorization": f"Bearer {secret}"}, {"X-Admin-Key": "adm"}


BODY = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}


def test_upstream_error_bodies_never_reach_clients_but_are_logged(tmp_path):
    client, auth, admin = upstream_gateway(
        tmp_path, lambda r: httpx.Response(500, text="org-SECRET-123 leaked stack trace")
    )
    r = client.post("/v1/chat/completions", json=BODY, headers=auth)
    assert r.status_code == 502 and "SECRET" not in r.text and "upstream.invalid" not in r.text
    log = client.get("/admin/logs", headers=admin).json()[0]
    assert "org-SECRET-123" in log["error"]  # operators can still debug


def test_upstream_credentials_are_never_exposed(tmp_path):
    client, auth, admin = upstream_gateway(
        tmp_path, lambda r: httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
    )
    r = client.post("/v1/chat/completions", json=BODY, headers=auth)
    assert r.status_code == 200 and "sk-secret" not in r.text and "sk-secret" not in str(r.headers)
    assert "sk-secret" not in client.get("/admin/overview", headers=admin).text


def test_stream_failure_after_first_chunk_is_reported_in_band_without_upstream_detail(tmp_path):
    def handler(request):
        body = b'data: {"choices":[{"delta":{"content":"hel"}}]}\n\ndata: {broken SECRET\n\n'
        return httpx.Response(200, content=body)

    client, auth, _ = upstream_gateway(tmp_path, handler)
    r = client.post("/v1/chat/completions", json={**BODY, "stream": True}, headers=auth)
    assert r.status_code == 200 and "hel" in r.text and "failed mid-stream" in r.text
    assert "SECRET" not in r.text and "[DONE]" not in r.text


def test_admin_key_is_not_a_client_key_and_vice_versa(gw):
    assert (
        gw.client.post(
            "/v1/chat/completions",
            json={"model": "smart", "messages": [{"role": "user", "content": "x"}]},
            headers={"Authorization": "Bearer adm"},
        ).status_code
        == 401
    )
    assert gw.client.get("/admin/keys", headers={"X-Admin-Key": gw.secret}).status_code == 401


def test_unknown_models_cannot_inflate_metric_labels(gw):
    for i in range(20):
        assert gw.chat(model=f"junk-{i}").status_code == 404
    text = gw.client.get("/metrics", headers=gw.admin).text
    assert "junk-" not in text and 'model="(unknown)"' in text
    assert gw.client.get("/admin/logs", headers=gw.admin).json()[0]["model"] == "(unknown)"


def test_oversized_and_malformed_auth_headers_are_rejected(gw):
    for bad in ("Bearer " + "x" * 5000, "Basic abc", "bearer", "Bearer ig_" + "a" * 300):
        r = gw.chat(headers={"Authorization": bad})
        assert r.status_code == 401


def test_secrets_are_not_stored_in_plaintext(gw):
    import sqlite3

    gw.app.state.store.flush()
    db = gw.app.state.keys.sessions.kw["bind"].url.database
    con = sqlite3.connect(db)
    dump = "\n".join(str(row) for row in con.execute("select * from api_keys"))
    con.close()
    assert gw.secret not in dump and gw.secret[:8] in dump  # only the display prefix + hash


def test_cors_is_not_enabled_by_default(gw):
    r = gw.client.options(
        "/v1/chat/completions",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in r.headers


@pytest.mark.parametrize("path", ["/static/../pyproject.toml", "/static/%2e%2e/pyproject.toml"])
def test_static_path_traversal_blocked(gw, path):
    assert gw.client.get(path).status_code in (400, 404)


def test_security_headers_on_every_response(tmp_path):
    g = Gateway(tmp_path, BASE_CONFIG)
    for r in (g.client.get("/health"), g.chat(headers={}), g.client.get("/nope")):
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["cache-control"] == "no-store"
