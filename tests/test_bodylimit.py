"""Large request bodies are refused before a route reads them (mas.bodylimit), and nginx lets real uploads through."""

from __future__ import annotations

import re
from pathlib import Path

import server
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import BaseModel

from mas.agent import create_agent_app
from mas.bodylimit import STREAMED, BodyLimit
from mas.config import Config
from mas.db import Database
from mas.host import FixtureHost

ROOT = Path(__file__).resolve().parents[1]


class Item(BaseModel):
    name: str


def small_app() -> TestClient:
    app = FastAPI()
    seen: list[int] = []

    @app.post("/model")
    def model(item: Item) -> dict:
        return {"name": item.name}

    @app.post("/raw")
    async def raw(request: Request) -> dict:
        body = await request.body()
        seen.append(len(body))
        return {"size": len(body)}

    app.add_middleware(BodyLimit, limit=1000)
    client = TestClient(app)
    client.seen = seen  # type: ignore[attr-defined]
    return client


def chunks(n: int, size: int = 300):
    for _ in range(n):
        yield b"x" * size


def test_small_bodies_pass():
    client = small_app()
    assert client.post("/model", json={"name": "a"}).json() == {"name": "a"}
    assert client.post("/raw", content=b"x" * 1000).json() == {"size": 1000}


def test_a_large_declared_body_is_refused_at_once():
    client = small_app()
    r = client.post("/raw", content=b"x" * 1001)
    assert r.status_code == 413 and r.json()["detail"] == "request body too large"
    assert client.seen == []  # the route never ran
    assert client.post("/model", content=b'{"name": "' + b"a" * 2000 + b'"}',
                       headers={"content-type": "application/json"}).status_code == 413


def test_a_chunked_body_is_cut_off():
    client = small_app()
    assert client.post("/raw", content=chunks(10)).status_code == 413  # no Content-Length: counted while read
    assert client.post("/model", content=chunks(10), headers={"content-type": "application/json"}).status_code == 413
    assert client.seen == []
    assert client.post("/raw", content=chunks(3)).json() == {"size": 900}


def test_an_agent_refuses_large_bodies_before_the_token(tmp_path):
    host = FixtureHost(server.build(tmp_path / "srv"))
    config = Config(secret_key_path="/etc/mas/secret.key", cluster_role="agent", cluster_address="10.0.0.7")
    client = TestClient(create_agent_app(host, config, Database(tmp_path / "mas.db")))
    big = b"x" * (9 * 1024 * 1024)
    assert client.put("/api/cluster/copies/shop", content=big, headers={"content-type": "application/json"}).status_code == 413
    assert client.put("/api/cluster/copies/shop", content=chunks(40, 256 * 1024),
                      headers={"content-type": "application/json"}).status_code == 413  # chunked: cut off
    assert client.put("/api/cluster/state", content=b"{}").status_code == 401  # small: the token decides


def test_the_dashboard_caps_bodies_but_not_streamed_uploads(tmp_path):
    from mas.api import create_app
    host = FixtureHost(server.build(tmp_path / "srv"))
    app = create_app(host, Config(cookie_secure=False), Database(tmp_path / "mas.db"), background=False)
    client = TestClient(app)
    r = client.post("/api/login", content=b"x" * (17 * 1024 * 1024), headers={"content-type": "application/json"})
    assert r.status_code == 413
    for path in ("/api/shares/abc/content", "/api/cms/sites/shop/media", "/api/cms/sites/shop/uploads",
                 "/api/cms/sites/shop/backups/upload", "/api/github/webhook", "/api/gitlab/webhook"):
        assert STREAMED.match(path), path  # these count their own bytes, with their own limits
    assert not STREAMED.match("/api/cms/sites/shop/media/delete")


def test_nginx_lets_the_dashboard_uploads_through():
    conf = (ROOT / "deploy" / "nginx-mas.conf").read_text()
    assert re.search(r"client_max_body_size 2m;", conf)  # the default stays small

    def limit_for(path: str) -> str:
        for m in re.finditer(r"location (~|=) (\S+) \{(.*?)\n    \}", conf, re.S):
            kind, pattern, block = m.groups()
            if (kind == "=" and path == pattern) or (kind == "~" and re.match(pattern, path)):
                found = re.search(r"client_max_body_size (\w+);", block)
                return found.group(1) if found else "2m"
        return "2m"

    assert limit_for("/api/cms/sites/shop/media") == "9m"  # images up to 8 MB
    assert limit_for("/api/cms/sites/my-site/uploads") == "9m"
    assert limit_for("/api/cms/sites/shop/backups/upload") == "81m"  # backups up to 80 MB
    assert limit_for("/api/maintenance/pages/import") == "16m"  # pages up to 15 MB
    assert limit_for("/api/cms/sites/shop/media/delete") == "2m"
    assert limit_for("/api/login") == "2m"


def test_public_routes_take_small_bodies_only(tmp_path):
    from mas.api import create_app
    host = FixtureHost(server.build(tmp_path / "srv"))
    app = create_app(host, Config(cookie_secure=False), Database(tmp_path / "mas.db"), background=False)
    client = TestClient(app)
    big = b"x" * (65 * 1024)
    for path in ("/t/e", "/t/k", "/api/login", "/api/signup", "/api/login/passkey", "/d/abcdef"):
        assert client.post(path, content=big, headers={"content-type": "application/json"}).status_code == 413, path
    # a chunked body (no Content-Length) is cut too
    assert client.post("/t/e", content=iter([b"x" * 40_000, b"x" * 40_000])).status_code == 413
    assert client.post("/t/e", content=b'{"g": "signup"}').status_code == 204
    # the logged-in routes keep the larger limit
    r = client.post("/api/apps", content=b"x" * (65 * 1024), headers={"content-type": "application/json"})
    assert r.status_code != 413
