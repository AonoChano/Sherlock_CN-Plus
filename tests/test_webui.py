"""Web UI backend tests.

The sherlock core probe is stubbed out (no network); these tests exercise
the search manager, the notify bridge, and the API/SSE surface end to end.
"""
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from sherlock_project.result import QueryResult, QueryStatus
from sherlock_project.sites import SiteInformation
from sherlock_project.webui import manager as webui_manager
from sherlock_project.webui.app import create_app
from sherlock_project.webui.manager import SiteStore


def make_site(name, cn=False, nsfw=False):
    info = {
        "url": f"https://{name.lower()}.invalid/{{}}",
        "urlMain": f"https://{name.lower()}.invalid/",
        "errorType": "status_code",
        "errorCode": 404,
        "username_claimed": "someone",
    }
    if cn:
        info["tags"] = ["cn"]
    return SiteInformation(name, info["urlMain"], info["url"], "someone", info, nsfw)


def make_store(cn_count=2, other_count=2):
    sites = {}
    for i in range(cn_count):
        sites[f"CN{i + 1}"] = make_site(f"CN{i + 1}", cn=True)
    for i in range(other_count):
        sites[f"GL{i + 1}"] = make_site(f"GL{i + 1}")
    return SiteStore(sites=sites)


def stub_sherlock(monkeypatch, plan):
    """plan: username -> [(site_name, QueryStatus[, context]), ...]"""

    def stub(username, site_data, query_notify, **kwargs):
        for item in plan.get(username, []):
            site_name, status = item[0], item[1]
            context = item[2] if len(item) > 2 else None
            if site_name not in site_data:
                continue
            query_notify.update(
                QueryResult(
                    username=username,
                    site_name=site_name,
                    site_url_user=f"https://{site_name.lower()}.invalid/{username}",
                    status=status,
                    query_time=0.42,
                    context=context,
                )
            )
        return {}

    monkeypatch.setattr(webui_manager, "sherlock", stub)


def wait_for_state(client, expected, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        search = client.get("/api/search").json()["search"]
        if search["state"] in expected:
            return search
        time.sleep(0.05)
    raise AssertionError(f"search did not reach {expected}: {search}")


def parse_sse(text):
    events = []
    for block in text.split("\n\n"):
        lines = [line for line in block.splitlines() if line and not line.startswith(":")]
        event = {"name": None, "id": None, "data": None}
        for line in lines:
            if line.startswith("event:"):
                event["name"] = line[6:].strip()
            elif line.startswith("id:"):
                event["id"] = int(line[3:].strip())
            elif line.startswith("data:"):
                event["data"] = json.loads(line[5:].strip())
        if event["name"] is not None:
            events.append(event)
    return events


@pytest.fixture
def client(monkeypatch):
    store = make_store()
    app = create_app(store)
    with TestClient(app) as test_client:
        yield test_client


def test_sites_shape(client):
    data = client.get("/api/sites").json()["sites"]
    names = {site["name"] for site in data}
    assert names == {"CN1", "CN2", "GL1", "GL2"}
    cn = {site["name"]: site for site in data}
    assert cn["CN1"]["cn"] is True and cn["CN1"]["nsfw"] is False
    assert cn["GL1"]["cn"] is False


def test_search_current_empty(client):
    assert client.get("/api/search").json()["search"] is None


def test_search_lifecycle_and_sse(client, monkeypatch):
    stub_sherlock(
        monkeypatch,
        {"alice": [("CN1", QueryStatus.CLAIMED), ("CN2", QueryStatus.AVAILABLE), ("GL1", QueryStatus.WAF)]},
    )
    response = client.post("/api/search", json={"username": "alice", "scope": "all"})
    assert response.status_code == 200
    search = response.json()["search"]
    assert search["username"] == "alice"
    assert search["state"] in ("running", "done")  # stub 太快时可能已结束
    assert set(search["sites"]) == {"CN1", "CN2", "GL1", "GL2"}

    search = wait_for_state(client, {"done"})
    assert search["elapsed"] >= 0

    with client.stream("GET", f"/api/search/{search['id']}/events?after=0") as stream:
        events = parse_sse("".join(stream.iter_text()))
    results = [event for event in events if event["name"] == "result"]
    ends = [event for event in events if event["name"] == "end"]
    assert [event["id"] for event in results] == [1, 2, 3]
    by_site = {event["data"]["site"]: event["data"] for event in results}
    assert by_site["CN1"]["status"] == "found"
    assert by_site["CN1"]["url"].endswith("/alice")
    assert by_site["CN2"]["status"] == "not_found"
    assert by_site["GL1"]["status"] == "blocked"
    assert ends and ends[0]["data"]["state"] == "done"


def test_sse_last_event_id_resume(client, monkeypatch):
    stub_sherlock(monkeypatch, {"bob": [("CN1", QueryStatus.CLAIMED), ("CN2", QueryStatus.CLAIMED)]})
    search = client.post("/api/search", json={"username": "bob", "scope": "cn"}).json()["search"]
    wait_for_state(client, {"done"})

    # 模拟断线重连：只补发 seq > 1 的结果，然后立刻 end
    with client.stream(
        "GET", f"/api/search/{search['id']}/events", headers={"Last-Event-ID": "1"}
    ) as stream:
        events = parse_sse("".join(stream.iter_text()))
    results = [event for event in events if event["name"] == "result"]
    assert [event["data"]["site"] for event in results] == ["CN2"]
    assert events[-1]["name"] == "end"


def test_stop_running_search(monkeypatch):
    release = threading.Event()

    def blocking_stub(username, site_data, query_notify, **kwargs):
        release.wait(timeout=5)
        return {}

    monkeypatch.setattr(webui_manager, "sherlock", blocking_stub)
    with TestClient(create_app(make_store())) as client:
        search = client.post("/api/search", json={"username": "carl", "scope": "all"}).json()["search"]
        stopped = client.post(f"/api/search/{search['id']}/stop", json={})
        assert stopped.status_code == 200
        assert stopped.json()["search"]["state"] == "stopped"
        assert client.get("/api/search").json()["search"]["state"] == "stopped"

        with client.stream("GET", f"/api/search/{search['id']}/events") as stream:
            events = parse_sse("".join(stream.iter_text()))
        assert events[-1]["data"]["state"] == "stopped"
        release.set()


def test_new_search_stops_previous(monkeypatch):
    release = threading.Event()

    def blocking_stub(username, site_data, query_notify, **kwargs):
        if username == "second":
            return {}
        release.wait(timeout=5)
        return {}

    monkeypatch.setattr(webui_manager, "sherlock", blocking_stub)
    with TestClient(create_app(make_store())) as client:
        first = client.post("/api/search", json={"username": "first", "scope": "cn"}).json()["search"]
        second = client.post("/api/search", json={"username": "second", "scope": "cn"}).json()["search"]
        assert first["id"] != second["id"]
        wait_for_state(client, {"done"})
        release.set()


def test_validation_errors(client):
    assert client.post("/api/search", json={"username": "", "scope": "all"}).status_code == 400
    assert client.post("/api/search", json={"username": "a b", "scope": "all"}).status_code == 400
    response = client.post("/api/search", json={"username": "x", "sites": ["Missing"]})
    assert response.status_code == 400
    assert client.post("/api/search/{'nope'}/stop", json={}).status_code == 404
    assert client.get("/api/search/nope/events").status_code == 404


def test_scope_filters(client, monkeypatch):
    stub_sherlock(monkeypatch, {"dan": [("CN1", QueryStatus.CLAIMED)]})
    search = client.post("/api/search", json={"username": "dan", "scope": "global"}).json()["search"]
    assert set(search["sites"]) == {"GL1", "GL2"}


def test_variant_dedupes_per_site(client, monkeypatch):
    stub_sherlock(
        monkeypatch,
        {
            "eve": [("CN1", QueryStatus.AVAILABLE), ("CN2", QueryStatus.AVAILABLE), ("GL1", QueryStatus.AVAILABLE), ("GL2", QueryStatus.AVAILABLE)],
            "eve_": [("CN1", QueryStatus.CLAIMED), ("CN2", QueryStatus.AVAILABLE), ("GL1", QueryStatus.AVAILABLE), ("GL2", QueryStatus.AVAILABLE)],
            "eve-": [("GL1", QueryStatus.CLAIMED)],
            "eve.": [],
        },
    )
    search = client.post("/api/search", json={"username": "eve{?}", "scope": "all"}).json()["search"]
    assert search["sites"] == ["CN1", "CN2", "GL1", "GL2"]
    wait_for_state(client, {"done"})

    with client.stream("GET", f"/api/search/{search['id']}/events?after=0") as stream:
        events = parse_sse("".join(stream.iter_text()))
    by_site = {}
    for event in events:
        if event["name"] == "result":
            by_site[event["data"]["site"]] = event["data"]["status"]
    # 每个站点只发一条；found 优先于先到的 not_found
    assert by_site == {"CN1": "found", "CN2": "not_found", "GL1": "found", "GL2": "not_found"}


def test_unknown_error_context_maps_to_empty_reason(monkeypatch):
    from sherlock_project.webui.manager import reason_from_context

    assert reason_from_context("Timeout Error") == "timeout"
    assert reason_from_context("Proxy Error") == "proxy"
    assert reason_from_context("Error Connecting") == "connection"
    assert reason_from_context("HTTP Error") == ""
    assert reason_from_context("Empty Response") == "empty"
    assert reason_from_context(None) == ""


def test_empty_response_maps_to_uncertain(client, monkeypatch):
    stub_sherlock(
        monkeypatch,
        {
            "fred": [
                ("CN1", QueryStatus.UNKNOWN, "Empty Response"),
                ("CN2", QueryStatus.UNKNOWN, "Error Connecting"),
            ]
        },
    )
    search = client.post("/api/search", json={"username": "fred", "scope": "all"}).json()["search"]
    wait_for_state(client, {"done"})

    with client.stream("GET", f"/api/search/{search['id']}/events?after=0") as stream:
        events = parse_sse("".join(stream.iter_text()))
    by_site = {e["data"]["site"]: e["data"] for e in events if e["name"] == "result"}
    # 空响应体只是判定不了，不算出错
    assert by_site["CN1"]["status"] == "uncertain"
    assert by_site["CN1"]["reason"] == ""
    assert by_site["CN2"]["status"] == "error"
    assert by_site["CN2"]["reason"] == "connection"


def test_unverifiable_site_maps_to_uncertain(monkeypatch):
    from sherlock_project.webui.manager import reason_from_context

    assert reason_from_context("Unverifiable Site") == "unverifiable"


def _stub_email_probes(monkeypatch, *, gravatar=True, accounts=(), login=""):
    from sherlock_project.webui import identifiers

    def fake_gravatar(email, timeout=10):
        evidence = {"via": "gravatar", "name": "Fred", "accounts": list(accounts)} if gravatar else None
        return {
            "site": "Gravatar",
            "status": "found" if gravatar else "not_found",
            "url": "https://gravatar.com/abc",
            "elapsed": 0.1,
            "reason": "",
            "ident": email,
            "evidence": evidence,
        }

    def fake_github(email, timeout=10):
        return {
            "site": "GitHub Commits",
            "status": "found" if login else "not_found",
            "url": f"https://github.com/{login}" if login else "",
            "elapsed": 0.1,
            "reason": "",
            "ident": email,
            "evidence": {"via": "github", "login": login, "count": 1} if login else None,
        }

    monkeypatch.setattr(identifiers, "probe_gravatar", fake_gravatar)
    monkeypatch.setattr(identifiers, "probe_github_email", fake_github)


def test_email_query_runs_virtual_sites(client, monkeypatch):
    _stub_email_probes(monkeypatch, accounts=[{"url": "https://github.com/fred", "domain": "github.com", "username": "fred"}], login="fred")
    stub_sherlock(monkeypatch, {"fred": [("CN1", QueryStatus.CLAIMED), ("GL1", QueryStatus.CLAIMED)]})
    response = client.post("/api/search", json={"username": "fred@example.com", "scope": "all"})
    assert response.status_code == 200
    search = response.json()["search"]
    assert "Gravatar" in search["sites"] and "GitHub Commits" in search["sites"]
    assert search["identifiers"][0]["kind"] == "email"
    wait_for_state(client, {"done"})

    with client.stream("GET", f"/api/search/{search['id']}/events?after=0") as stream:
        events = parse_sse("".join(stream.iter_text()))
    results = [e["data"] for e in events if e["name"] == "result"]
    by_site = {r["site"]: r for r in results}
    assert by_site["Gravatar"]["status"] == "found"
    assert by_site["Gravatar"]["ident"] == "fred@example.com"
    assert by_site["GitHub Commits"]["status"] == "found"
    # 派生用户名 fred 的扫站结果挂在邮箱任务组里
    assert by_site["CN1"]["ident"] == "fred"
    assert by_site["CN1"]["status"] == "found"

    correlation = client.get(f"/api/search/{search['id']}/correlation").json()["correlation"]
    assert correlation and correlation["mode"] == "email"
    assert correlation["entities"], "邮箱实证应聚出实体"
    top = correlation["entities"][0]
    assert top["evidence"].get("email"), "邮箱证据应进入实体"


def test_email_query_without_sweep_hits(client, monkeypatch):
    _stub_email_probes(monkeypatch, gravatar=False)
    stub_sherlock(monkeypatch, {})
    search = client.post("/api/search", json={"username": "nobody@example.com", "scope": "cn"}).json()["search"]
    wait_for_state(client, {"done"})
    correlation = client.get(f"/api/search/{search['id']}/correlation").json()["correlation"]
    assert correlation is not None


def _fake_fetch_pages(monkeypatch, pages: dict):
    from sherlock_project.webui import correlate

    monkeypatch.setattr(correlate, "_fetch", lambda member: pages.get(correlate._norm_url(member["url"])))


def test_correlation_email_proof_and_avatar_cluster(monkeypatch):
    from sherlock_project.webui.correlate import build_correlation

    results = [
        {"site": "Gravatar", "status": "found", "url": "https://gravatar.com/abc", "ident": "fred@example.com",
         "evidence": {"via": "gravatar", "name": "Fred", "accounts": [{"url": "https://github.com/fred", "domain": "github.com", "username": "fred"}]}},
        {"site": "GitHub", "status": "found", "url": "https://github.com/fred", "ident": "fred"},
        {"site": "GitLab", "status": "found", "url": "https://gitlab.com/fred", "ident": "fred"},
    ]
    page = {"display": "Fred", "title": "Fred", "avatar_md5": "AAAA", "hrefs": [], "text": ""}
    _fake_fetch_pages(monkeypatch, {
        "github.com/fred": {**page, "hrefs": ["https://gitlab.com/fred"]},
        "gitlab.com/fred": dict(page),
        "gravatar.com/abc": dict(page),
    })
    correlation = build_correlation(results)
    assert correlation["mode"] == "email"
    assert len(correlation["entities"]) == 1
    top = correlation["entities"][0]
    assert top["evidence"].get("email") == 1
    assert top["evidence"].get("avatar") >= 1
    assert {m["site"] for m in top["members"]} == {"Gravatar", "GitHub", "GitLab"}


def test_correlation_name_only_is_low_confidence(monkeypatch):
    from sherlock_project.webui.correlate import build_correlation

    results = [
        {"site": "GitHub", "status": "found", "url": "https://github.com/aa", "ident": "aa"},
        {"site": "GitLab", "status": "found", "url": "https://gitlab.com/aa", "ident": "aa"},
        {"site": "Solo", "status": "found", "url": "https://solo.example/u/zz", "ident": "zz"},
    ]
    blank = {"display": "", "title": "", "avatar_md5": "", "avatar_url": "", "hrefs": [], "text": "", "profile": {}}
    _fake_fetch_pages(monkeypatch, {
        "github.com/aa": {**blank, "display": "Ada"},
        "gitlab.com/aa": {**blank, "display": "Ada"},
        "solo.example/u/zz": dict(blank),
    })
    correlation = build_correlation(results)
    # 仅同名 → 低置信；孤立命中进 singles
    assert len(correlation["entities"]) == 1
    assert correlation["entities"][0]["confidence"] < 0.5
    assert correlation["singles"] == 1


def test_correlation_analysis_fields(monkeypatch):
    from sherlock_project.webui.correlate import _person_from_jsonld, build_correlation

    person = _person_from_jsonld([
        '{"@context":"https://schema.org","@type":"Person","name":"渡邊曉",'
        '"homeLocation":"Taiwan","sameAs":["https://discord.gg/abc"]}'
    ])
    assert person["display"] == "渡邊曉"
    assert person["location"] == "Taiwan"
    assert person["same_as"] == ["https://discord.gg/abc"]

    results = [
        {"site": "Gravatar", "status": "found", "url": "https://gravatar.com/abc", "ident": "f@example.com",
         "evidence": {"via": "gravatar", "name": "WatanabeSatoru", "location": "Taiwan", "company": "NTHU",
                      "about": "hi", "joined": "2021-04-03", "avatar": "https://gravatar.com/a.png",
                      "accounts": [{"url": "https://github.com/wt", "domain": "github.com", "username": "wt"}]}},
        {"site": "GitHub", "status": "found", "url": "https://github.com/wt", "ident": "wt"},
    ]
    page = {"display": "", "title": "", "avatar_md5": "", "avatar_url": "",
            "hrefs": ["https://example.org/hypixel"], "text": "", "profile": {}}
    _fake_fetch_pages(monkeypatch, {
        "gravatar.com/abc": dict(page),
        "github.com/wt": dict(page),
    })
    corr = build_correlation(results)
    a = corr["analysis"]
    assert "WatanabeSatoru" in a["aliases"]
    assert a["locations"][0]["place"] == "Taiwan"
    assert any(link["host"] == "example.org" for link in a["external_links"])
    assert a["timeline"][0]["site"] == "Gravatar"
    assert any(m["handle"] == "wt" for m in a["handles"])


def test_settings_credentials_roundtrip(tmp_path, monkeypatch):
    import sherlock_project.webui.app as app_module
    from sherlock_project.webui.settings import SettingsStore

    settings = SettingsStore(path=tmp_path / "settings.json")
    monkeypatch.setattr(
        app_module, "check_credential",
        lambda name, cookie: (cookie == "GOOD", "凭证有效" if cookie == "GOOD" else "凭证无效"),
    )
    with TestClient(create_app(make_store(), settings)) as client:
        data = client.get("/api/settings").json()
        assert "微博" in data["credentials"]
        assert data["credentials"]["微博"]["configured"] is False

        raw = "SUB=abcdefghijklmnopqrstuvwxyz123456"
        saved = client.put("/api/settings/credentials/微博", json={"cookie": raw}).json()
        assert saved["saved"] is True
        assert raw not in json.dumps(saved)          # 原始 Cookie 不回传
        assert saved["credentials"]["微博"]["preview"].startswith("SUB=")

        assert client.post("/api/settings/credentials/微博/test").json()["ok"] is False

        client.put("/api/settings/credentials/微博", json={"cookie": "GOOD"})
        assert client.post("/api/settings/credentials/微博/test").json()["ok"] is True
        assert settings.get_credential("微博") == "GOOD"   # 持久化落盘

        client.put("/api/settings/credentials/微博", json={"cookie": ""})
        assert client.get("/api/settings").json()["credentials"]["微博"]["configured"] is False

        assert client.put("/api/settings/credentials/不存在", json={"cookie": "x"}).status_code == 404
        assert client.post("/api/settings/credentials/百度贴吧/test").status_code == 400
