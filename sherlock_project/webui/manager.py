"""Search session management behind the local web UI.

Bridges the blocking sherlock() core probe into a query record that the
FastAPI layer can expose as JSON and Server-Sent Events.
"""
from __future__ import annotations

import threading
import traceback
import time
import uuid
from typing import Optional

from sherlock_project.notify import QueryNotify
from sherlock_project.result import QueryStatus
from sherlock_project.sherlock import (
    check_for_parameter,
    multiple_usernames,
    sherlock,
)
from . import identifiers
from .correlate import build_correlation

# QueryStatus -> 前端事件里的 status 取值
STATUS_MAP = {
    QueryStatus.CLAIMED: "found",
    QueryStatus.AVAILABLE: "not_found",
    QueryStatus.UNKNOWN: "error",
    QueryStatus.ILLEGAL: "invalid",
    QueryStatus.WAF: "blocked",
}

# get_response() 产生的 error_context 文案 -> 前端的 reason 取值。
# 前端对 timeout/connection/proxy 有专门的解释文案，其余回落到按状态的通用说明。
REASON_KEYWORDS = (
    ("Timeout", "timeout"),
    ("Proxy", "proxy"),
    ("Connect", "connection"),
    ("Empty Response", "empty"),
    ("Unverifiable", "unverifiable"),
)

# 判定不了（UNKNOWN）但不算出错的 reason
UNCERTAIN_REASONS = ("empty", "unverifiable")


def reason_from_context(context) -> str:
    if not context:
        return ""
    text = str(context)
    for keyword, reason in REASON_KEYWORDS:
        if keyword in text:
            return reason
    return ""


def is_cn_site(site) -> bool:
    tags = site.information.get("tags", [])
    if not isinstance(tags, list):
        tags = [tags]
    return "cn" in tags


class SiteStore:
    """Loads the bundled site manifest once, in the background.

    Honoring upstream exclusions performs a network request, so the load
    happens off the request path; endpoints wait on the ready event.
    """

    def __init__(self, sites: Optional[dict] = None):
        self._sites = sites
        self._ready = threading.Event()
        if sites is None:
            threading.Thread(target=self._load, daemon=True).start()
        else:
            self._ready.set()

    def _load(self):
        try:
            from sherlock_project.sites import SitesInformation

            self._sites = SitesInformation().sites
        except Exception:
            self._sites = {}
        finally:
            self._ready.set()

    def wait(self, timeout: float = 30) -> bool:
        return self._ready.wait(timeout)

    def get(self) -> Optional[dict]:
        return self._sites


class SearchRecord:
    """One query and everything needed to stream its results."""

    def __init__(self, username: str, sites: list[str], plan: Optional[list[dict]] = None):
        self.id = uuid.uuid4().hex[:12]
        self.username = username
        self.sites = list(sites)
        self.plan = plan or [{"kind": "username", "value": username}]
        self.state = "running"
        self.error: Optional[str] = None
        self.started = time.monotonic()
        self.finished: Optional[tuple[str, float]] = None  # (state, elapsed)
        self.results: list[dict] = []
        self.correlation: Optional[dict] = None
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self._seq = 0
        # 多标识符/多变体查询时，每个站点只在收到 found 或查完时才产出
        # 一条结果，避免同一站点向已按站点名去重的前端发重复事件。
        self._multi = False
        self._emitted: set[str] = set()
        self._fallback: dict[str, dict] = {}

    def elapsed(self) -> float:
        if self.finished is not None:
            return self.finished[1]
        return time.monotonic() - self.started

    def finish(self, state: str, error: Optional[str] = None) -> bool:
        with self.lock:
            if self.finished is not None:
                return False
            if self._multi:
                for entry in self._fallback.values():
                    self._append_locked(entry)
            self.finished = (state, time.monotonic() - self.started)
            self.state = state
            self.error = error
        return True

    def stop(self) -> bool:
        self.stop_event.set()
        return self.finish("stopped")

    def add_result(self, entry: dict) -> bool:
        with self.lock:
            if self.finished is not None:
                return False
            if self._multi:
                site = entry["site"]
                if site in self._emitted:
                    return False
                if entry["status"] == "found":
                    self._append_locked(entry)
                    self._emitted.add(site)
                    self._fallback.pop(site, None)
                else:
                    self._fallback[site] = entry
            else:
                self._append_locked(entry)
            return True

    def _append_locked(self, entry: dict):
        self._seq += 1
        entry["seq"] = self._seq
        self.results.append(entry)

    def snapshot(self, after_seq: int) -> tuple[list[dict], bool]:
        with self.lock:
            entries = [dict(entry) for entry in self.results if entry["seq"] > after_seq]
            return entries, self.finished is not None

    def view(self) -> dict:
        with self.lock:
            return {
                "id": self.id,
                "username": self.username,
                "identifiers": [{"kind": item["kind"], "value": item["value"]} for item in self.plan],
                "state": self.state,
                "sites": list(self.sites),
                "elapsed": round(self.elapsed(), 1),
            }


class SearchNotify(QueryNotify):
    """QueryNotify bridge: pushes each probe verdict into the record."""

    def __init__(self, record: SearchRecord):
        super().__init__(result=None)
        self.record = record
        self.ident = ""  # 当前探测阶段所属的标识符（用户名或邮箱）

    def start(self, message=None):
        pass

    def finish(self, message=None):
        pass

    def push_wire(self, entry: dict) -> bool:
        """直接推送一条 wire 结果（邮箱源探测不走 QueryResult）。"""
        entry.setdefault("ident", self.ident)
        entry.setdefault("evidence", None)
        return self.record.add_result(entry)

    def update(self, result):
        record = self.record
        if record.stop_event.is_set():
            return
        query_time = result.query_time
        reason = reason_from_context(result.context)
        status = STATUS_MAP.get(result.status, "error")
        if status == "error" and reason in UNCERTAIN_REASONS:
            # 空响应体（反爬墙）/站点自身不可甄别：只是判定不了，不算出错
            status = "uncertain"
            reason = "" if reason == "empty" else reason
        record.add_result(
            {
                "site": result.site_name,
                "status": status,
                "url": result.site_url_user or "",
                "elapsed": round(query_time, 2) if query_time is not None else None,
                "reason": reason,
                "ident": self.ident,
            }
        )


class SearchManager:
    """Runs one query at a time; a new query stops the previous one."""

    def __init__(self, store: SiteStore):
        self.store = store
        self.lock = threading.Lock()
        self.records: dict[str, SearchRecord] = {}
        self.order: list[str] = []
        self.current: Optional[SearchRecord] = None

    def get(self, search_id: str) -> Optional[SearchRecord]:
        with self.lock:
            return self.records.get(search_id)

    def current_record(self) -> Optional[SearchRecord]:
        with self.lock:
            return self.current

    def build_site_data(self, scope: str, picked: Optional[list[str]], nsfw: bool) -> dict:
        sites = self.store.get()
        if sites is None:
            raise ValueError("站点清单还没加载好，请稍后重试")
        if picked:
            wanted = set(picked)
            pool = {name: site.information for name, site in sites.items() if name in wanted}
            if not pool:
                raise ValueError("点名的站点不在清单里")
            return pool
        pool = {}
        for name, site in sites.items():
            if not nsfw and site.is_nsfw:
                continue
            if scope == "cn" and is_cn_site(site):
                pool[name] = site.information
            elif scope == "global" and not is_cn_site(site):
                pool[name] = site.information
            elif scope == "all":
                pool[name] = site.information
        if not pool:
            raise ValueError("这个范围里没有可查的站点")
        return pool

    def start(
        self,
        username: str,
        scope: str,
        picked: Optional[list[str]],
        timeout: int,
        proxy: Optional[str],
        nsfw: bool,
    ) -> SearchRecord:
        site_data = self.build_site_data(scope, picked, nsfw)
        plan = identifiers.build_plan(username)
        sites = list(site_data.keys())
        if any(item["kind"] == "email" for item in plan):
            sites.extend(identifiers.VIRTUAL_SITES)
        record = SearchRecord(username, sites, plan)
        if len(plan) > 1:
            record._multi = True

        with self.lock:
            previous = self.current
            self.records[record.id] = record
            self.order.append(record.id)
            if len(self.order) > 10:
                self.records.pop(self.order.pop(0), None)
            self.current = record

        if previous is not None:
            previous.stop()
        threading.Thread(
            target=self._run,
            args=(record, plan, site_data, timeout, proxy),
            daemon=True,
        ).start()
        return record

    def _run(self, record: SearchRecord, plan: list[dict], site_data: dict, timeout: int, proxy: Optional[str]):
        notify = SearchNotify(record)
        try:
            for item in plan:
                kind, value = item["kind"], item["value"]
                if record.stop_event.is_set():
                    break
                notify.ident = value
                if kind == "email":
                    notify.push_wire(identifiers.probe_gravatar(value, timeout))
                    notify.push_wire(identifiers.probe_github_email(value, timeout))
                else:
                    usernames = multiple_usernames(value) if check_for_parameter(value) else [value]
                    if len(usernames) > 1:
                        record._multi = True
                    for username in usernames:
                        if record.stop_event.is_set():
                            break
                        sherlock(username, site_data, notify, proxy=proxy or None, timeout=timeout)
                        notify.ident = value
            if not record.stop_event.is_set():
                try:
                    record.correlation = build_correlation(record.results)
                except Exception:
                    traceback.print_exc()
                    record.correlation = None
        except Exception as error:
            record.finish("failed", error=str(error))
        else:
            record.finish("done")
