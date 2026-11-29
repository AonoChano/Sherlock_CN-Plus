import pytest
import datetime
import random
import string
import re
import requests
from types import SimpleNamespace
from sherlock_project.sherlock import sherlock
from sherlock_project.notify import QueryNotify
from sherlock_project.result import QueryStatus
#from sherlock_interactives import Interactives


def simple_query(sites_info: dict, site: str, username: str) -> QueryStatus:
    query_notify = QueryNotify()
    site_data: dict = {}
    site_data[site] = sites_info[site]
    return sherlock(
        username=username,
        site_data=site_data,
        query_notify=query_notify,
    )[site]['status'].status


@pytest.mark.online
class TestLiveTargets:
    """Actively test probes against live and trusted targets"""
    # Known positives should only use sites trusted to be reliable and unchanging
    @pytest.mark.parametrize('site,username',[
        ('GitLab', 'ppfeister'),
        ('AllMyLinks', 'blue'),
    ])
    def test_known_positives_via_message(self, sites_info, site, username):
        assert simple_query(sites_info=sites_info, site=site, username=username) is QueryStatus.CLAIMED


    # Known positives should only use sites trusted to be reliable and unchanging
    @pytest.mark.parametrize('site,username',[
        ('GitHub', 'ppfeister'),
        ('GitHub', 'sherlock-project'),
        ('Docker Hub', 'ppfeister'),
        ('Docker Hub', 'sherlock'),
    ])
    def test_known_positives_via_status_code(self, sites_info, site, username):
        assert simple_query(sites_info=sites_info, site=site, username=username) is QueryStatus.CLAIMED


    # Known positives should only use sites trusted to be reliable and unchanging
    @pytest.mark.parametrize('site,username',[
        ('Keybase', 'blue'),
        ('devRant', 'blue'),
    ])
    def test_known_positives_via_response_url(self, sites_info, site, username):
        assert simple_query(sites_info=sites_info, site=site, username=username) is QueryStatus.CLAIMED


    # Randomly generate usernames of high length and test for positive availability
    # Randomly generated usernames should be simple alnum for simplicity and high
    # compatibility. Several attempts may be made ~just in case~ a real username is
    # generated.
    @pytest.mark.parametrize('site,random_len',[
        ('GitLab', 255),
        ('Codecademy', 30)
    ])
    def test_likely_negatives_via_message(self, sites_info, site, random_len):
        num_attempts: int = 3
        attempted_usernames: list[str] = []
        status: QueryStatus = QueryStatus.CLAIMED
        for i in range(num_attempts):
            acceptable_types = string.ascii_letters + string.digits
            random_handle = ''.join(random.choice(acceptable_types) for _ in range (random_len))
            attempted_usernames.append(random_handle)
            status = simple_query(sites_info=sites_info, site=site, username=random_handle)
            if status is QueryStatus.AVAILABLE:
                break
        assert status is QueryStatus.AVAILABLE, f"Could not validate available username after {num_attempts} attempts with randomly generated usernames {attempted_usernames}."


    # Randomly generate usernames of high length and test for positive availability
    # Randomly generated usernames should be simple alnum for simplicity and high
    # compatibility. Several attempts may be made ~just in case~ a real username is
    # generated.
    @pytest.mark.parametrize('site,random_len',[
        ('GitHub', 39),
        ('Docker Hub', 30)
    ])
    def test_likely_negatives_via_status_code(self, sites_info, site, random_len):
        num_attempts: int = 3
        attempted_usernames: list[str] = []
        status: QueryStatus = QueryStatus.CLAIMED
        for i in range(num_attempts):
            acceptable_types = string.ascii_letters + string.digits
            random_handle = ''.join(random.choice(acceptable_types) for _ in range (random_len))
            attempted_usernames.append(random_handle)
            status = simple_query(sites_info=sites_info, site=site, username=random_handle)
            if status is QueryStatus.AVAILABLE:
                break
        assert status is QueryStatus.AVAILABLE, f"Could not validate available username after {num_attempts} attempts with randomly generated usernames {attempted_usernames}."


def test_username_illegal_regex(sites_info):
    site: str = 'BitBucket'
    invalid_handle: str = '*#$Y&*JRE'
    pattern = re.compile(sites_info[site]['regexCheck'])
    # Ensure that the username actually fails regex before testing sherlock
    assert pattern.match(invalid_handle) is None
    assert simple_query(sites_info=sites_info, site=site, username=invalid_handle) is QueryStatus.ILLEGAL


class _FakeResponse:
    """Offline stand-in for requests.Response"""

    def __init__(self, status_code, text, method='GET'):
        self.status_code = status_code
        self.text = text
        self.encoding = None
        self.elapsed = datetime.timedelta(seconds=0.2)
        self.request = SimpleNamespace(method=method)


def _query_with_response(monkeypatch, site_info: dict, response: _FakeResponse):
    monkeypatch.setattr(
        requests.sessions.Session, 'request', lambda self, *a, **k: response
    )
    query_notify = QueryNotify()
    return sherlock(
        username='n0t4re4luser9137',
        site_data={'FakeSite': site_info},
        query_notify=query_notify,
    )['FakeSite']['status']


_STATUS_CODE_SITE = {
    'url': 'https://fake.invalid/@{}',
    'urlMain': 'https://fake.invalid/',
    'errorType': 'status_code',
    'errorCode': 404,
    'username_claimed': 'someone',
}


def test_head_202_accepted_never_claims(monkeypatch):
    """Bot walls answer every username with 202 Accepted + no content
    (7Cups probes via HEAD); that status alone is no evidence of a hit."""
    result = _query_with_response(
        monkeypatch, _STATUS_CODE_SITE, _FakeResponse(202, '', method='HEAD')
    )
    assert result.status is QueryStatus.UNKNOWN
    assert result.context == 'Empty Response'


def test_get_empty_body_200_never_claims(monkeypatch):
    """A GET probe with a zero-byte body carries no evidence either."""
    result = _query_with_response(
        monkeypatch, _STATUS_CODE_SITE, _FakeResponse(200, '')
    )
    assert result.status is QueryStatus.UNKNOWN
    assert result.context == 'Empty Response'


def test_head_200_still_claims(monkeypatch):
    """HEAD probes have no body by design — a 200 stays a claimed hit
    (regression guard: GitHub and friends probe via HEAD)."""
    result = _query_with_response(
        monkeypatch, _STATUS_CODE_SITE, _FakeResponse(200, '', method='HEAD')
    )
    assert result.status is QueryStatus.CLAIMED


def test_get_nonempty_body_200_still_claims(monkeypatch):
    """A normal 2xx page body is unchanged evidence for a claimed hit."""
    result = _query_with_response(
        monkeypatch, _STATUS_CODE_SITE, _FakeResponse(200, '<html>profile page</html>')
    )
    assert result.status is QueryStatus.CLAIMED


def test_unverifiable_site_never_claims(monkeypatch):
    """Sites flagged unverifiable in data.json answer every username with the
    same page — their CLAIMED verdict is downgraded to UNKNOWN."""
    site_info = {**_STATUS_CODE_SITE, "unverifiable": True}
    result = _query_with_response(
        monkeypatch, site_info, _FakeResponse(200, '<html>same page</html>', method='HEAD')
    )
    assert result.status is QueryStatus.UNKNOWN
    assert result.context == 'Unverifiable Site'

