import json
import os

from jsonschema import validate
from sherlock_project.sherlock import resolve_url_from_response
from sherlock_project.sites import SitesInformation

RESOURCES = os.path.join(
    os.path.dirname(__file__), "..", "sherlock_project", "resources"
)


def load_cn_pack():
    with open(os.path.join(RESOURCES, "data.cn.json"), encoding="utf-8") as handle:
        return json.load(handle)


def load_schema():
    with open(os.path.join(RESOURCES, "data.schema.json"), encoding="utf-8") as handle:
        return json.load(handle)


def test_cn_pack_matches_schema():
    validate(instance=load_cn_pack(), schema=load_schema())


def test_cn_pack_entries_are_tagged_cn():
    for name, target in load_cn_pack().items():
        if name == "$schema":
            continue
        tags = target.get("tags")
        tags = tags if isinstance(tags, list) else [tags]
        assert "cn" in tags, f"{name} is missing the 'cn' tag"


def test_cn_pack_is_merged_into_site_list():
    sites = SitesInformation(honor_exclusions=False)
    names = set(sites.site_name_list())
    for name in load_cn_pack():
        if name == "$schema":
            continue
        assert name in names


def test_cn_pack_can_be_disabled():
    sites = SitesInformation(honor_exclusions=False, load_cn_pack=False)
    names = set(sites.site_name_list())
    assert "抖音" not in names


def test_resolve_url_from_response_extracts_sec_uid():
    rule = {
        "regex": '"sec_uid":"([^"]+)"',
        "url": "https://www.douyin.com/user/{}",
    }
    payload = '{"user_info":{"sec_uid":"MS4wLjABAAAAexample","unique_id":"douyin"}}'
    assert (
        resolve_url_from_response(rule, payload)
        == "https://www.douyin.com/user/MS4wLjABAAAAexample"
    )


def test_resolve_url_from_response_returns_none_without_match():
    rule = {"regex": '"sec_uid":"([^"]+)"', "url": "https://example.com/{}"}
    assert resolve_url_from_response(rule, '{"status_code":5}') is None
    assert resolve_url_from_response({}, "anything") is None
