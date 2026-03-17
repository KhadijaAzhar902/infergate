import pytest


@pytest.fixture
def anyio_backend():
    return "asyncio"


from fastapi.testclient import TestClient  # noqa: E402

from infergate.app import create_app  # noqa: E402
from infergate.config import Env, parse_config  # noqa: E402
from infergate.providers.mock import MockProvider  # noqa: E402

BASE_CONFIG = """
[gateway]
retry_backoff_ms = 0
breaker_failures = 3
[guardrails]
blocked_terms = ["forbidden-word"]
[[providers]]
name = "a"
type = "mock"
latency_ms = 0
[[providers]]
name = "b"
type = "mock"
latency_ms = 0
[[providers]]
name = "c"
type = "mock"
latency_ms = 0
[[models]]
alias = "smart"
strategy = "priority"
targets = [
  {provider = "a", model = "big", input_per_mtok = 10, output_per_mtok = 30},
  {provider = "b", model = "big-b", input_per_mtok = 12, output_per_mtok = 36},
]
[[models]]
alias = "cheap"
strategy = "lowest_cost"
targets = [
  {provider = "a", model = "x", input_per_mtok = 5, output_per_mtok = 5},
  {provider = "c", model = "y", input_per_mtok = 1, output_per_mtok = 1},
]
"""


class Capturing(MockProvider):
    def __init__(self, name, **kw):
        super().__init__(name, **kw)
        self.seen = []

    async def chat(self, upstream_model, req):
        self.seen.append(req)
        return await super().chat(upstream_model, req)


class Gateway:
    def __init__(self, tmp_path, config_text=BASE_CONFIG, **env):
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.cfg = parse_config(config_text)
        providers = {p.name: Capturing(p.name, latency_ms=0, seed=1) for p in self.cfg.providers}
        self.providers = providers
        e = Env(
            database_url=f"sqlite:///{tmp_path / 'g.db'}", admin_key="adm", _env_file=None, **env
        )
        self.app = create_app(self.cfg, e, providers)
        self.client = TestClient(self.app)
        self.admin = {"X-Admin-Key": "adm"}
        _, self.secret = self.app.state.keys.create("test", rpm=600)
        self.auth = {"Authorization": f"Bearer {self.secret}"}

    def chat(self, content="hello", model="smart", headers=None, **body):
        payload = {"model": model, "messages": [{"role": "user", "content": content}], **body}
        return self.client.post(
            "/v1/chat/completions", json=payload, headers=self.auth if headers is None else headers
        )

    def new_key(self, **kw):
        body = {"name": "k", "rpm": 600, **kw}
        r = self.client.post("/admin/keys", json=body, headers=self.admin)
        assert r.status_code == 201, r.text
        return {"Authorization": f"Bearer {r.json()['key']}"}, r.json()


@pytest.fixture
def gw(tmp_path):
    return Gateway(tmp_path)


@pytest.fixture
def make_gateway(tmp_path):
    return lambda **kw: Gateway(tmp_path, **kw)


def pytest_collection_modifyitems(items):
    # Playwright's sync API leaves an event loop running in the main thread, which breaks the
    # anyio-based async tests that follow. Run the browser tests last.
    items.sort(key=lambda item: "e2e" in item.keywords)
