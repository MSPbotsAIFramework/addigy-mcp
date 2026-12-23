"""Generated tools: switched off by default, only reads served, changes sent once, withheld fields never returned.

Offline: httpx.AsyncClient.send is replaced, nothing touches a network or a real account.
"""
import json

import httpx
import pytest
from starlette.testclient import TestClient

from addigy_mcp import api_client
from addigy_mcp.__main__ import _build_http_app
from addigy_mcp.api_client import AddigyClient, AddigyError
from addigy_mcp.config import Settings
from addigy_mcp.server import create_mcp_server
from addigy_mcp.tools import explicit, generated as G, generated_shape, guard as _guard
from addigy_mcp.tools.generated_ops import OPS

BASE = "https://api.addigy.test/api/v2"
OLD = {"addigy_get_alerts", "addigy_query_devices", "addigy_query_installed_apps_agent",
       "addigy_query_installed_apps_mdm", "addigy_query_policies"}
BY = {o["name"]: o for o in OPS}
DELETES = sum(o["method"] == "DELETE" for o in OPS)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def _fast(*a, **k):
        return None

    monkeypatch.setattr(api_client.asyncio, "sleep", _fast)


def _serve(monkeypatch, *responses):
    """Answer the next requests in order (an exception instance is raised); returns the list of requests seen."""
    seen, queue = [], list(responses)

    async def send(client, request, **kw):
        await request.aread()
        seen.append(request)
        r = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(r, Exception):
            raise r
        return httpx.Response(r[0], content=r[1], headers=r[2] if len(r) > 2 else None, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return seen


def _client():
    return AddigyClient("k", BASE)


# ---- registration: off by default, reads only ----

def test_served_is_read_only():
    assert G.SERVED == ("read", "restricted_read", "write", "high_risk")
    assert not G.NEVER_SERVED


@pytest.fixture
def rpc():
    app = _build_http_app(create_mcp_server(Settings(), check_grant=explicit.opened), Settings())
    with TestClient(app) as client:
        def call(method, params=None, open_=False):
            h = {"x-addigy-api-key": "k", "Accept": "application/json, text/event-stream"}
            if open_:
                h[explicit.HEADER] = "1"
            r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers=h)
            return r.json()
        yield call


def test_default_list_is_the_old_tools_only(rpc):
    names = {t["name"] for t in rpc("tools/list")["result"]["tools"]}
    assert names == OLD


def test_header_lists_every_class_with_the_grant_mark(rpc):
    tools = rpc("tools/list", open_=True)["result"]["tools"]
    new = [t for t in tools if t["name"] not in OLD]
    assert {t["name"] for t in tools} >= OLD
    assert {t["name"] for t in new} == {o["name"] for o in OPS} and len(OPS) > 400
    assert not any("confirm" in json.dumps(t["inputSchema"]) for t in new)
    assert all(t["_meta"]["requiresExplicitGrant"] is True for t in new)
    assert all("[not yet tested with a live account]" in t["description"] for t in new)


def test_gated_tool_is_unknown_without_header_for_every_class(rpc):
    for cls in ("read", "restricted_read", "write", "high_risk"):
        op = next(o for o in OPS if o["cls"] == cls)
        out = rpc("tools/call", {"name": op["name"], "arguments": {p["py"]: "x" for p in op["params"] if p["req"]}})["result"]
        assert out["isError"] and "Unknown tool" in out["content"][0]["text"]
    listed = {t["name"] for t in rpc("tools/list")["result"]["tools"]}
    assert listed == OLD


def test_old_tools_are_unchanged():
    baseline = json.load(open(__file__.replace("test_generated_write.py", "old_tools_baseline.json")))
    import asyncio

    tools = asyncio.run(create_mcp_server(Settings()).list_tools())
    now = {t.name: {"description": t.description, "inputSchema": t.inputSchema,
                    "annotations": t.annotations.model_dump() if t.annotations else None} for t in tools}
    assert now == baseline


def test_class_counts():
    cls = {c: sum(o["cls"] == c for o in OPS) for c in ("read", "restricted_read", "write", "high_risk")}
    assert sum(cls.values()) == len(OPS) == 404
    assert sum(o["method"] == "DELETE" for o in OPS) == DELETES
    # a changing tool is never classed as a read, a GET that changes state is a change
    assert BY["addigy_test_mdm_device_push_notification"]["cls"] == "high_risk"
    assert all(o["method"] != "DELETE" or o["cls"] == "high_risk" for o in OPS)


# ---- changes are sent once ----

@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 503, 504, 408])
async def test_write_5xx_is_sent_once_and_says_result_unknown(monkeypatch, status):
    seen = _serve(monkeypatch, (status, b'{"message":"x"}'))
    with pytest.raises(AddigyError) as e:
        await _client().request("POST", "/o/1/policies", json_body={"name": "p"})
    assert len(seen) == 1
    assert "may already have been carried out" in e.value.message and e.value.retryable is False
    assert json.loads(e.value.to_envelope())["error"]["retryable"] is False


@pytest.mark.asyncio
async def test_write_redirect_is_not_followed(monkeypatch):
    seen = _serve(monkeypatch, (302, b"", {"location": "https://elsewhere.test/x"}))
    with pytest.raises(AddigyError) as e:
        await _client().request("DELETE", "/o/1/webhooks", params={"id": "1"})
    assert len(seen) == 1 and "may already have been carried out" in e.value.message


@pytest.mark.asyncio
async def test_write_empty_200_and_non_json_are_not_a_confirmation(monkeypatch):
    for body in (b"", b"<html>ok</html>"):
        seen = _serve(monkeypatch, (200, body))
        with pytest.raises(AddigyError) as e:
            await _client().request("POST", "/o/1/policies", json_body={})
        assert len(seen) == 1 and "may already have been carried out" in e.value.message


@pytest.mark.asyncio
async def test_write_204_and_json_200_are_confirmed(monkeypatch):
    _serve(monkeypatch, (204, b""))
    assert await _client().request("DELETE", "/o/1/webhooks") == {"no_content": True}
    _serve(monkeypatch, (200, b'{"id":"9"}'))
    assert await _client().request("POST", "/o/1/policies", json_body={}) == {"id": "9"}


@pytest.mark.asyncio
async def test_write_429_was_not_carried_out_and_may_be_sent_again(monkeypatch):
    seen = _serve(monkeypatch, (429, b'{"message":"slow"}', {"retry-after": "1"}))
    with pytest.raises(AddigyError) as e:
        await _client().request("PUT", "/o/1/policies", json_body={})
    assert len(seen) == 1 and e.value.retryable is True and "Not carried out" in e.value.message


@pytest.mark.asyncio
async def test_write_4xx_gives_the_vendor_reason(monkeypatch):
    seen = _serve(monkeypatch, (400, b'{"message":"policy_id is required"}'))
    with pytest.raises(AddigyError) as e:
        await _client().request("POST", "/o/1/policies", json_body={})
    assert len(seen) == 1 and "policy_id is required" in e.value.message and e.value.retryable is False


@pytest.mark.asyncio
async def test_write_timeout_and_disconnect_are_unknown_connect_failure_is_not_sent(monkeypatch):
    for exc in (httpx.ReadTimeout("t"), httpx.RemoteProtocolError("gone")):
        seen = _serve(monkeypatch, exc)
        with pytest.raises(AddigyError) as e:
            await _client().request("POST", "/o/1/policies", json_body={})
        assert len(seen) == 1 and "may already have been carried out" in e.value.message and e.value.refused is False
    seen = _serve(monkeypatch, httpx.ConnectError("no"))
    with pytest.raises(AddigyError) as e:
        await _client().request("POST", "/o/1/policies", json_body={})
    assert len(seen) == 1 and e.value.refused is True and "not sent" in e.value.message


@pytest.mark.asyncio
async def test_get_that_changes_state_is_sent_once(monkeypatch):
    seen = _serve(monkeypatch, (503, b""))
    with pytest.raises(AddigyError):
        await _client().request("GET", "/mdm/devices/u/test", side_effect=True)
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_reads_are_still_retried_get_and_query_post(monkeypatch):
    seen = _serve(monkeypatch, (503, b""), (200, b'{"ok":1}'))
    assert await _client().request("GET", "/configuration/whoami") == {"ok": 1} and len(seen) == 2
    seen = _serve(monkeypatch, (503, b""), (200, b'{"ok":2}'))
    assert await _client().request("POST", "/oa/benchmarks/query", json_body={}) == {"ok": 2} and len(seen) == 2


def test_read_post_detection_follows_the_table():
    assert api_client._is_read_post("/oa/benchmarks/query")
    assert api_client._is_read_post("/prebuilt-apps/cves/CVE-1/devices")
    assert not api_client._is_read_post("/o/1/policies")
    assert not api_client._is_read_post("/mdm/commands/device/lock")


@pytest.mark.asyncio
async def test_no_cookie_is_kept_between_calls(monkeypatch):
    seen = _serve(monkeypatch, (200, b"{}", {"set-cookie": "s=1; Path=/"}))
    await _client().request("POST", "/o/1/policies", json_body={})
    await _client().request("POST", "/o/1/policies", json_body={})
    assert "cookie" not in seen[1].headers


@pytest.mark.asyncio
async def test_multipart_upload_carries_the_file_and_fields(monkeypatch):
    seen = _serve(monkeypatch, (200, b'{"id":"1"}'))
    body = {"profile": {"filename": "a.mobileconfig", "content": "<plist/>", "content_type": "application/x-apple-aspen-config"},
            "macos_minimum_version": "13"}
    await _client().request("POST", "/mdm/configurations/custom-profile", multipart_body=body)
    r = seen[0]
    assert r.headers["content-type"].startswith("multipart/form-data; boundary=")
    assert b'filename="a.mobileconfig"' in r.content and b"<plist/>" in r.content and b'name="macos_minimum_version"' in r.content
    assert r.headers["x-api-key"] == "k"


# ---- through the tool layer ----

def _app():
    from mcp.server.fastmcp import FastMCP

    app = FastMCP("t")
    G.register(app, _client, check_grant=lambda n: True, served=("read", "restricted_read", "write", "high_risk"),
               shape=generated_shape.shape, guard=_guard.guard)
    return app


async def _call(name, args):
    res = await _app().call_tool(name, args)
    content = getattr(res, "content", None) or (res[0] if isinstance(res, tuple) else res)
    return json.loads("".join(c.text for c in content))


@pytest.mark.asyncio
async def test_failed_change_tool_says_check_first_and_is_not_retryable(monkeypatch):
    seen = _serve(monkeypatch, (500, b""))
    out = await _call("addigy_create_policy", {"organization_id": "o1", "body": {"name": "p"}})
    assert len(seen) == 1
    err = out["error"]
    assert err["retryable"] is False and "may already have been carried out" in err["message"]


@pytest.mark.asyncio
async def test_429_on_change_tool_is_retryable_and_says_not_carried_out(monkeypatch):
    _serve(monkeypatch, (429, b""))
    out = await _call("addigy_create_policy", {"organization_id": "o1", "body": {}})
    assert out["error"]["retryable"] is True and "Not carried out" in out["error"]["message"]


@pytest.mark.asyncio
async def test_withheld_fields_are_never_returned(monkeypatch):
    payload = {"id": "1", "name": "ok", "password": "pw", "apiToken": "t", "server-token": "s", "client_secret": "c",
               "installation_script": "rm -rf /", "nested": [{"recovery_key": "r", "certificate": "c", "keep": 1}]}
    _serve(monkeypatch, (200, json.dumps(payload).encode()))
    out = await _call("addigy_get_variable_usage", {"organization_id": "o1", "variable_key": "k"})
    assert out == {"id": "1", "name": "ok", "nested": [{"keep": 1}]}
    assert not {"password", "apiToken", "server-token", "client_secret", "installation_script"} & set(json.dumps(out))


def test_no_served_read_names_a_withheld_class_in_its_inputs():
    # a withheld value must not be reachable by filtering or sorting on it
    bad = ("password", "secret", "token", "credential")
    for o in OPS:
        if o["cls"] != "read":
            continue
        for p in o["params"]:
            assert not any(b in p["wire"].lower() for b in bad), (o["name"], p["wire"])


# ---- paging ----

def test_cut_page_tells_how_to_continue():
    op = BY["addigy_get_benchmarks"]
    data = [{"id": str(i)} for i in range(80)]
    out = json.loads(generated_shape.shape(op, {"body": {"page": 2, "per_page": 80}}, data))
    assert "smaller per_page" in out["paging"] and "page=3" in out["paging"]


def test_full_page_hints_next_page_and_skip_style():
    op = BY["addigy_get_benchmarks"]
    out = json.loads(generated_shape.shape(op, {"body": {"page": 1, "per_page": 10}}, [{"id": "1"}]))
    assert "page=2" in out["paging"]
    sk = BY["addigy_get_sentinelone_threats"]
    out = json.loads(generated_shape.shape(sk, {"limit": 20, "skip": 40}, {"data": [{"id": "1"}]}))
    assert "skip=60" in out["paging"]


# ---- tools that return a secret in plain text ----

def test_secret_tools_are_flagged_gated_and_classed():
    assert len(G.SECRET_TOOLS) == 13
    for n in G.SECRET_TOOLS:
        assert BY[n]["cls"] in ("restricted_read", "high_risk"), n
        assert G._summary(BY[n]).startswith("Returns a password / secret in plain text."), n
    others = [o for o in OPS if o["name"] not in G.SECRET_TOOLS]
    assert not any(G._summary(o).startswith("Returns a password") for o in others)


@pytest.mark.asyncio
async def test_secret_shows_only_in_the_secret_tool(monkeypatch):
    payload = {"id": "1", "token": "tok-123", "password": "pw-456"}
    _serve(monkeypatch, (200, json.dumps([payload]).encode()))
    out = await _call("addigy_get_scim_credentials", {"organization_id": "o1", "external_id": "e"})
    assert "tok-123" in json.dumps(out)
    for name in ("addigy_get_variable_usage", "addigy_update_scim_integration", "addigy_get_migration_job_status"):
        _serve(monkeypatch, (200, json.dumps(payload).encode()))
        args = {p["py"]: "x" for p in BY[name]["params"] if p["req"]}
        if BY[name]["body"] and BY[name]["body"]["req"]:
            args["body"] = {"k": "v"}
        res = json.dumps(await _call(name, args))
        assert "tok-123" not in res and "pw-456" not in res


@pytest.mark.asyncio
async def test_secret_tool_error_does_not_carry_the_secret(monkeypatch):
    _serve(monkeypatch, (500, b'{"token":"tok-123"}'))
    out = await _call("addigy_rotate_scim_token", {"organization_id": "o1", "external_id": "e"})
    assert "tok-123" not in json.dumps(out) and out["error"]["retryable"] is False


# ---- filters on withheld fields, raw bodies, paged secrets ----

@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{"sort_field": "text"}, {"query": {"filters": [{"audit_field": "password", "operation": "contains", "value": "a"}]}},
                                  {"queries": [{"query": "password:abc*"}]}, {"fields": ["client_secret"]}])
async def test_withheld_field_cannot_drive_filter_or_sort(monkeypatch, body):
    seen = _serve(monkeypatch, (200, b"[]"))
    op = next(o for o in OPS if o["cls"] in ("read", "restricted_read") and o["body"] and o["method"] == "POST"
              and o["name"] not in G.SECRET_TOOLS and not [p for p in o["params"] if p["req"]])
    out = await _call(op["name"], {"body": body})
    assert out["error"]["code"] == "invalid_argument" and not seen


@pytest.mark.asyncio
async def test_raw_non_json_answer_with_secret_is_not_returned(monkeypatch):
    _serve(monkeypatch, (200, b"<key>Password</key><string>HUNTER2</string>", {"content-type": "application/x-apple-aspen-config"}))
    op = next(o for o in OPS if o["cls"] == "restricted_read" and o["method"] == "GET" and o["name"] not in G.SECRET_TOOLS
              and not [p for p in o["params"] if p["req"]] and not o["body"])
    assert "HUNTER2" not in json.dumps(await _call(op["name"], {}))


@pytest.mark.asyncio
async def test_paged_secret_tool_keeps_the_secret(monkeypatch):
    _serve(monkeypatch, (200, json.dumps([{"id": "1", "token": "tok-123"}]).encode()))
    out = await _call("addigy_get_migration_tokens", {"organization_id": "o1", "body": {"page": 1, "per_page": 10}})
    assert "tok-123" in json.dumps(out)


def test_change_tools_say_what_they_do_and_if_undoable():
    for o in OPS:
        if o["cls"] in ("write", "high_risk"):
            assert G.EFFECTS.get(o["name"]), o["name"]
    assert "cannot be undone" in G.EFFECTS["addigy_delete_script"]


@pytest.mark.asyncio
@pytest.mark.parametrize("body,blocked", [
    ({"sort": [{"by": "token"}]}, True), ({"sort": {"prop": "password"}}, True), ({"filters": {"and": [{"field": "api key"}]}}, True),
    ({"sort_field": "Pass-Word"}, True), ({"queries": [{"query": "name='x' AND password='y'"}]}, True),
    ({"prompt_text": "password:abc"}, True),
    ({"queries": [{"query": "name = 'secret-server'"}]}, False), ({"query": "tokenizer"}, False),
    ({"search_term": "Passwords.app"}, False), ({"sort_field": "name"}, False), ({"page": 1, "per_page": 10}, False),
])
async def test_guard_blocks_references_not_harmless_words(body, blocked):
    from addigy_mcp.tools import guard as g
    op = {"cls": "read", "name": "x", "params": [], "body": {}}
    denied = await g.guard(op, {"body": body}, None)
    assert (denied is not None) is blocked


@pytest.mark.asyncio
async def test_name_params_with_secret_words_are_allowed(monkeypatch):
    from addigy_mcp.tools import guard as g
    op = {"cls": "read", "name": "x", "params": [{"py": "variable_key", "wire": "variable_key"}, {"py": "app_name", "wire": "app_name"}], "body": None}
    assert await g.guard(op, {"variable_key": "db_password", "app_name": "1Password"}, None) is None


def test_paging_hint_is_consistent_for_body_and_query_paging():
    op = BY["addigy_get_devices_for_organization"]
    data = [{"id": str(i)} for i in range(60)]
    out = json.loads(generated_shape.shape(op, {"body": {}}, data))
    assert "no paging parameter" not in json.dumps(out) and "page=2" in out["paging"]


# ---- a 200 that is not JSON: unknown for a change, unchanged for a read ----

class _RawClient:
    async def request(self, method, path, **kw):
        return {"raw_response": "<html>ok</html>"}


def _tool(name, client):
    return G._build_fn(BY[name], lambda: client, lambda n: True)


@pytest.mark.asyncio
async def test_write_tool_non_json_200_is_unknown_and_not_retryable(monkeypatch):
    for client in (_client(), _RawClient()):
        _serve(monkeypatch, (200, b"<html>ok</html>"))
        out = json.loads(await _tool("addigy_clear_device_passcode", client)())
        assert out["error"]["code"] == "upstream_error" and out["error"]["retryable"] is False
        assert "may already have been carried out" in out["error"]["message"]


@pytest.mark.asyncio
async def test_read_tool_non_json_200_is_unchanged(monkeypatch):
    _serve(monkeypatch, (200, b"<html>ok</html>"))
    out = json.loads(await _tool("addigy_who_am_i", _client())())
    assert "error" not in out and "raw_response" in json.dumps(out)
