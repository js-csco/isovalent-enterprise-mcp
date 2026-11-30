"""Authentication end to end over real HTTP (subprocess servers)."""

import asyncio
import datetime as dt
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest
import yaml
from fastmcp import Client

from isovalent_mcp.auth import hash_token, normalize_scopes, parse_tokens

HERE = os.path.dirname(__file__)
READ, WRITE, OLD = "imcp_read-token", "imcp_write-token", "imcp_expired-token"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write_tokens(path, extra=()):
    entries = [
        {"name": "reader", "sha256": hash_token(READ), "scopes": ["read"]},
        {"name": "admin", "sha256": hash_token(WRITE), "scopes": ["write"]},
        {"name": "old", "sha256": hash_token(OLD), "scopes": ["read"], "expires": "2020-01-01"},
        *extra,
    ]
    path.write_text(yaml.safe_dump({"tokens": entries}))


def wait_up(url):
    for _ in range(100):
        try:
            urllib.request.urlopen(url, timeout=1)
            return
        except urllib.error.HTTPError:
            return  # server answers (e.g. 401/404/405): it's up
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"{url} did not come up")


def start(cmd, env, url):
    proc = subprocess.Popen(cmd, env={**os.environ, **env}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_up(url)
    return proc


@pytest.fixture
def tokens_file(tmp_path):
    f = tmp_path / "tokens.yaml"
    write_tokens(f)
    return f


@pytest.fixture
def real_server(tokens_file):
    """The actual isovalent-mcp server with auth on (no cluster: tools fail after auth)."""
    port = free_port()
    proc = start(
        [sys.executable, "-m", "isovalent_mcp"],
        {"MCP_TRANSPORT": "http", "MCP_PORT": str(port), "MCP_HOST": "127.0.0.1",
         "MCP_TOKENS_FILE": str(tokens_file), "KUBECONFIG": "/nonexistent"},
        f"http://127.0.0.1:{port}/healthz",
    )
    yield f"http://127.0.0.1:{port}", tokens_file
    proc.terminate()
    proc.wait(5)


@pytest.fixture
def scoped_server(tokens_file):
    port = free_port()
    proc = start(
        [sys.executable, os.path.join(HERE, "auth_app.py"), str(tokens_file), str(port)],
        {"PYTHONPATH": os.pathsep.join([os.path.join(HERE, "..", "src"), HERE])},
        f"http://127.0.0.1:{port}/mcp",
    )
    yield f"http://127.0.0.1:{port}/mcp"
    proc.terminate()
    proc.wait(5)


async def tool_names(url, token):
    async with Client(url, auth=token) as c:
        return {t.name for t in await c.list_tools()}


def test_healthz_stays_open_and_reports_auth(real_server):
    base, _ = real_server
    body = urllib.request.urlopen(f"{base}/healthz").read().decode()
    assert '"auth":"on"' in body


def test_no_or_wrong_token_is_rejected(real_server):
    base, _ = real_server
    req = urllib.request.Request(f"{base}/mcp", method="POST", data=b"{}",
                                 headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req)
    assert err.value.code == 401
    for bad in ("imcp_wrong", OLD):  # unknown and expired
        with pytest.raises(Exception):
            asyncio.run(tool_names(f"{base}/mcp", bad))


def test_read_token_works_on_real_server(real_server):
    base, _ = real_server
    names = asyncio.run(tool_names(f"{base}/mcp", READ))
    assert "get_inventory" in names and "generate_cilium_policy" in names


def test_token_file_reload_without_restart(real_server):
    base, tokens_file = real_server
    new = "imcp_added-later"
    with pytest.raises(Exception):
        asyncio.run(tool_names(f"{base}/mcp", new))
    time.sleep(0.05)  # make sure the mtime changes
    write_tokens(tokens_file, extra=[{"name": "new", "sha256": hash_token(new), "scopes": ["read"]}])
    assert "get_inventory" in asyncio.run(tool_names(f"{base}/mcp", new))


def test_write_tools_need_write_scope(scoped_server):
    assert asyncio.run(tool_names(scoped_server, READ)) == {"read_something"}
    assert asyncio.run(tool_names(scoped_server, WRITE)) == {"read_something", "change_something"}

    async def call(token, tool):
        async with Client(scoped_server, auth=token) as c:
            return (await c.call_tool(tool, {})).data

    assert asyncio.run(call(WRITE, "change_something")) == "write ok"
    with pytest.raises(Exception):
        asyncio.run(call(READ, "change_something"))


def test_parse_and_normalize():
    assert normalize_scopes(["write"]) == ["isovalent:read", "isovalent:write"]
    entries = parse_tokens(yaml.safe_dump({"tokens": [
        {"name": "ok", "sha256": "a" * 64, "scopes": ["read"], "expires": "2030-01-01"},
        {"name": "bad", "sha256": "not-a-hash"},
    ]}))
    assert [e.name for e in entries] == ["ok"] and entries[0].expires == dt.date(2030, 1, 1)


def test_auth_diagnosis_explains_why_off(tmp_path, monkeypatch):
    from isovalent_mcp.auth import auth_diagnosis

    path = tmp_path / "tokens" / "tokens.yaml"
    monkeypatch.delenv("MCP_AUTH", raising=False)
    assert "was not (re-)applied" in auth_diagnosis(str(path), False)["reason"]
    monkeypatch.setenv("MCP_AUTH", "auto")
    assert "nothing mounted" in auth_diagnosis(str(path), False)["reason"]
    path.parent.mkdir()
    assert "did not exist when the pod started" in auth_diagnosis(str(path), False)["reason"]
    (path.parent / "token.yaml").write_text("x")
    d = auth_diagnosis(str(path), False)
    assert "must be named 'tokens.yaml'" in d["reason"] and d["mounted_files"] == ["token.yaml"]
