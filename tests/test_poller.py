"""Offline test: fakes every board's API response and checks filtering, seeding, and alerts."""
import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import poller  # noqa: E402


class Resp:
    def __init__(self, data):
        self._d = data
        self.ok = True

    def json(self):
        return self._d

    def raise_for_status(self):
        pass


GH = {"jobs": [
    {"id": 1, "title": "Software Engineer Intern (Summer 2027)", "location": {"name": "Chicago, IL"}, "absolute_url": "https://x/1"},
    {"id": 2, "title": "Senior Software Engineer", "location": {"name": "Chicago, IL"}, "absolute_url": "https://x/2"},
    {"id": 3, "title": "Quant Research Intern", "location": {"name": "London, UK"}, "absolute_url": "https://x/3"},
    {"id": 4, "title": "Marketing Intern", "location": {"name": "New York"}, "absolute_url": "https://x/4"},
]}
LEVER = [{"id": "a", "text": "Data Engineering Intern", "categories": {"location": "Remote"}, "hostedUrl": "https://l/a"}]
ASHBY = {"jobs": [{"id": "b", "title": "ML Co-op", "location": "San Francisco", "jobUrl": "https://a/b"}]}
WD = {"jobPostings": [{"title": "Technology Intern 2027", "externalPath": "/job/x_1", "locationsText": "McLean, VA"}]}
SIMPLIFY = [
    {"id": "s1", "company_name": "Acme", "title": "Software Engineer Intern", "url": "https://s/1",
     "locations": ["Austin, TX"], "active": True, "is_visible": True, "category": "Software Engineering"},
    {"id": "s2", "company_name": "Acme", "title": "Product Design Intern", "url": "https://s/2",
     "locations": ["Austin, TX"], "active": True, "is_visible": True, "category": "Product"},
    {"id": "s3", "company_name": "Old", "title": "SWE Intern", "url": "https://s/3",
     "locations": ["NYC"], "active": False, "is_visible": True, "category": "Software Engineering"},
]


def fake_get(url, **kw):
    if "greenhouse" in url:
        return Resp(GH)
    if "lever" in url:
        return Resp(LEVER)
    if "ashby" in url:
        return Resp(ASHBY)
    if "SimplifyJobs" in url:
        return Resp(SIMPLIFY)
    raise AssertionError(url)


def fake_post(url, **kw):
    if "myworkdayjobs" in url:
        return Resp(WD)
    fake_post.alerts.append((kw["headers"]["Title"].decode(), kw["headers"]["Priority"], kw["headers"]["Click"]))
    return Resp({})


def run(tmp):
    fake_post.alerts = []
    poller.WATCHLIST = tmp / "watchlist.json"
    poller.SEEN = tmp / "seen.json"
    with mock.patch.object(poller.requests, "get", fake_get), \
         mock.patch.object(poller.requests, "post", fake_post), \
         mock.patch.object(poller.time, "sleep", lambda s: None):
        poller.main()
    return fake_post.alerts


def test_all(tmp_path=None):
    tmp = Path(tmp_path or "/tmp/poller_test")
    tmp.mkdir(exist_ok=True)
    (tmp / "seen.json").unlink(missing_ok=True)
    (tmp / "watchlist.json").write_text(json.dumps({
        "include_simplify": True,
        "dream_companies": ["GHCo"],
        "boards": [
            {"company": "GHCo", "ats": "greenhouse", "token": "t"},
            {"company": "LvCo", "ats": "lever", "token": "t"},
            {"company": "AsCo", "ats": "ashby", "token": "t"},
            {"company": "WdCo", "ats": "workday", "host": "w.wd1.myworkdayjobs.com", "tenant": "w", "site": "S"},
        ],
    }))
    poller.NTFY_TOPIC = "test-topic"

    # 1st run seeds silently
    assert run(tmp) == []
    # 2nd run: nothing new
    assert run(tmp) == []

    # add new jobs, 3rd run should alert only the matching ones
    GH["jobs"].append({"id": 9, "title": "SWE Intern 2027", "location": {"name": "New York, NY"}, "absolute_url": "https://x/9"})
    GH["jobs"].append({"id": 10, "title": "Staff Engineer", "location": {"name": "New York, NY"}, "absolute_url": "https://x/10"})
    GH["jobs"].append({"id": 11, "title": "Trading Intern", "location": {"name": "Sydney, Australia"}, "absolute_url": "https://x/11"})
    SIMPLIFY.append({"id": "s9", "company_name": "NewCo", "title": "Data Science Intern", "url": "https://s/9",
                     "locations": ["Remote in USA"], "active": True, "is_visible": True, "category": "Data Science, AI & Machine Learning"})
    alerts = run(tmp)
    titles = sorted(a[0] for a in alerts)
    assert titles == ["GHCo: SWE Intern 2027", "NewCo: Data Science Intern"], titles
    pri = {a[0]: a[1] for a in alerts}
    assert pri["GHCo: SWE Intern 2027"] == "5"  # dream company
    assert pri["NewCo: Data Science Intern"] == "3"
    print("ALL TESTS PASSED:", titles)


if __name__ == "__main__":
    test_all()
