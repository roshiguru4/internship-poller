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


def key(url):
    return poller.normalize_key({"url": url, "id": "x"})


def test_keys():
    # different jobs on one page must not share a key
    assert key("https://stripe.com/jobs/search?gh_jid=1") != key("https://stripe.com/jobs/search?gh_jid=2")
    u = "https://recruiting.ultipro.com/A/JobBoard/b/OpportunityDetail?opportunityId="
    assert key(u + "1") != key(u + "2")
    assert key("https://z.applytojob.com/apply/aa/X") != key("https://z.applytojob.com/apply/bb/Y")
    # one job linked several ways must share a key
    same = [
        ("https://stripe.com/jobs/search?gh_jid=77", "https://job-boards.greenhouse.io/stripe/jobs/77?gh_src=q"),
        ("https://boards.greenhouse.io/embed/job_app?for=x&token=77", "https://boards.greenhouse.io/x/jobs/77"),
        ("https://a.wd5.myworkdayjobs.com/S/job/Boston/SWE-Intern_JR12345-1",
         "https://a.wd5.myworkdayjobs.com/en-US/S/job/Boston/SWE-Intern_JR12345/apply/autofillWithResume"),
        ("https://amazon.jobs/en/jobs/123/swe-intern", "https://www.amazon.jobs/en/jobs/123/swe-intern"),
        ("https://jobs.lever.co/c/abc/apply", "https://jobs.lever.co/c/abc?utm_source=Simplify"),
    ]
    for a, b in same:
        assert key(a) == key(b), (key(a), key(b))
    for a, b in [
        ("https://www.google.com/about/careers/applications/jobs/results/123-swe-intern?q=x",
         "https://www.google.com/about/careers/applications/jobs/results/123"),
        ("https://jobs.apple.com/en-us/details/200683925-0836/swe-intern", "https://jobs.apple.com/en-us/details/200683925"),
        ("https://jobs.smartrecruiters.com/LinkedIn3/744-swe-intern", "https://jobs.smartrecruiters.com/LinkedIn3/744"),
        ("https://careers.twosigma.com/careers/JobDetail/New-York-SWE/14016", "https://twosigma.avature.net/careers/JobDetail/14016"),
    ]:
        assert key(a) == key(b), (key(a), key(b))
        assert key(a) != key(b + "9")
    assert key("https://a.wd5.myworkdayjobs.com/S/job/X/T_R-12") != key("https://a.wd5.myworkdayjobs.com/S/job/X/T_R-13")
    for title in ("Software Interns 2027", "Summer Internships", "SWE Co-ops"):
        assert poller.is_target_title(title), title
    for title in ("Software Engineer", "Technology Analyst", "New Grad Software Engineer", "Internal Tools Engineer",
                  "Returnship Program, Seasonal Intern", "High School Technology Internship"):
        assert not poller.is_target_title(title), title


class Web:
    """Programmable fake network for the new board types."""

    def __init__(self):
        self.simplify, self.wd, self.wd_status, self.sent, self.tg_status = [], [], 200, [], 200
        self.oracle, self.ukg, self.amazon, self.applyguy = [], [], [], []

    def reply(self, data, status=200, headers=None):
        r = Resp(data)
        r.status_code, r.ok, r.headers, r.text = status, status < 400, headers or {}, str(data)
        return r

    def get(self, url, **kw):
        if "SimplifyJobs" in url:
            return self.reply(self.simplify)
        if "ApplyGuy" in url:
            return self.reply({"jobs": self.applyguy})
        if "oraclecloud" in url:
            assert "siteNumber=CX_1,limit=200" in url
            return self.reply({"items": [{"requisitionList": self.oracle}]})
        if "amazon.jobs" in url:
            return self.reply({"jobs": self.amazon})
        raise AssertionError(url)

    def post(self, url, **kw):
        if "myworkdayjobs" in url:
            return self.reply({"jobPostings": self.wd}, self.wd_status, {"cf-mitigated": "challenge"} if self.wd_status == 429 else {})
        if "ultipro" in url:
            return self.reply({"opportunities": self.ukg})
        if "telegram" in url:
            if self.tg_status == "down":
                raise poller.requests.ConnectionError("boom")
            if kw["json"]["text"].startswith(("Didn't find", "Couldn't check")):
                self.status.append((kw["json"]["text"], kw["json"]["disable_notification"]))
            else:
                assert not kw["json"]["disable_notification"]
                self.sent.append(kw["json"]["text"])
            return self.reply({}, self.tg_status)
        raise AssertionError(url)

    def run(self, tmp):
        self.sent, self.status = [], []
        poller.WATCHLIST, poller.SEEN = tmp / "watchlist.json", tmp / "seen.json"
        with mock.patch.object(poller.requests, "get", self.get), mock.patch.object(poller.requests, "post", self.post), \
             mock.patch.object(poller.time, "sleep", lambda s: None), mock.patch.multiple(
                 poller, NTFY_TOPIC="", TG_TOKEN="T", TG_CHAT="1", DRY_RUN=False):
            poller.main()
        return [t.split("\n")[0].replace("\u2b50 ", "") for t in self.sent]


def listing(i, company, title, url, days=0, **kw):
    return {"id": i, "company_name": company, "title": title, "url": url, "locations": ["Austin, TX"], "active": True,
            "is_visible": True, "category": "Software", "terms": ["Summer 2027"],
            "date_posted": poller.time.time() - days * 86400, **kw}


def test_new_boards(tmp_path=None):
    tmp = Path(tmp_path or "/tmp/poller_test2")
    tmp.mkdir(exist_ok=True)
    watch = {"include_simplify": True, "auto_boards_from_simplify": True, "include_amazon": True, "boards": [],
             "auto_ats": ["workday", "oracle", "ukg"], "auto_limits": {"workday": 1}}
    (tmp / "watchlist.json").write_text(json.dumps(watch))
    # state saved by the old version: Stripe's page seen without a job ID, one Workday link, one Rubrik-style link
    (tmp / "seen.json").write_text(json.dumps({"sources": ["simplify"], "ids": [
        "https://stripe.com/jobs/search", "https://w.wd1.myworkdayjobs.com/s/job/austin/old-intern_r12345",
        "https://rubrik.com/job.55"]}))
    web = Web()
    uid = "0" * 8 + "-0000-0000-0000-" + "0" * 12
    web.simplify = [
        listing("1", "Stripe", "SWE Intern", "https://stripe.com/jobs/search?gh_jid=1", 2),
        listing("2", "Stripe", "Old SWE Intern", "https://stripe.com/jobs/search?gh_jid=2", 60),
        listing("3", "Rubrik", "SWE Intern", "https://rubrik.com/job.55?gh_jid=55", 2),
        listing("4", "WdCo", "Old Intern", "https://w.wd1.myworkdayjobs.com/S/job/Austin/Old-Intern_R12345", 2),
        listing("5", "OrCo", "Data Intern", "https://o.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/500", 1),
        listing("6", "UkCo", "Software Intern", f"https://recruiting.ultipro.com/U1/JobBoard/{uid}/OpportunityDetail?opportunityId=u1", 1),
        listing("7", "Honeywell", "Full Stack Intern", "https://h/7", 1, category="Hardware"),
        listing("8", "Honeywell", "Mechanical Intern", "https://h/8", 1, category="Hardware"),
    ]
    web.wd = [{"title": "Nursing Intern", "externalPath": "/job/Austin/Nursing-Intern_R20000", "locationsText": "Austin", "postedOn": "Posted Today"}]
    first = web.run(tmp)
    assert sorted(first) == ["Honeywell: Full Stack Intern", "OrCo: Data Intern", "Stripe: SWE Intern", "UkCo: Software Intern"], first
    assert web.run(tmp) == []

    # new roles on each board alert once; stale, foreign and non-technical ones don't
    wd = lambda t, p, loc="Austin", when="Posted Today": {"title": t, "externalPath": p, "locationsText": loc, "postedOn": when}
    web.wd += [wd("Software Engineer Interns", "/job/Austin/SWE_R30001"),
               wd("Data Intern", "/job/Austin/Stale_R30002", when="Posted 30+ Days Ago"),
               wd("Data Intern", "/job/Taipei-Taiwan/TW_R30003", loc="2 Locations"),
               wd("Pharmacy Intern", "/job/Austin/Ph_R30004")]
    today = poller.datetime.now()
    web.oracle = [{"Id": "501", "Title": "Machine Learning Intern", "PrimaryLocation": "Dallas, TX, United States", "PostedDate": today.strftime("%Y-%m-%d")}]
    web.ukg = [{"Id": "u2", "Title": "IT Intern", "PostedDate": today.isoformat(), "Locations": [{"Address": {"City": "Ames", "State": {"Code": "IA"}}}]}]
    web.amazon = [{"id_icims": "9", "title": "Software Dev Engineer Intern", "normalized_location": "Seattle, Washington, USA",
                   "job_path": "/en/jobs/9/sde", "posted_date": today.strftime("%B  %d, %Y")}]
    web.simplify.append(listing("9", "Amazon", "SDE Intern", "https://amazon.jobs/en/jobs/9/sde"))
    got = web.run(tmp)
    assert len(got) == 4 and {g.split(":")[0] for g in got} == {"WdCo", "OrCo", "UkCo", "Amazon"}, got
    assert web.run(tmp) == []

    # Telegram down: nothing is lost, the alert goes out on the next run
    web.simplify.append(listing("10", "LateCo", "SWE Intern", "https://late/1"))
    web.tg_status = "down"
    assert web.run(tmp) == []
    web.tg_status = 200
    assert web.run(tmp) == ["LateCo: SWE Intern"]

    # more than 25 at once: every role still reaches the phone
    web.simplify += [listing(f"b{i}", "Bulk", f"SWE Intern {i}", f"https://bulk/{i}") for i in range(90)]
    web.run(tmp)
    assert all(any(f"https://bulk/{i}" in line.split() for t in web.sent for line in t.split("\n")) for i in range(90))

    # a bot challenge pauses the board instead of retrying it
    web.wd_status = 429
    web.run(tmp)
    assert "wd:w/s" in json.loads((tmp / "seen.json").read_text())["paused"]
    web.post, old = (lambda url, **kw: (_ for _ in ()).throw(AssertionError("polled while paused")) if "myworkday" in url else old(url, **kw)), web.post
    web.run(tmp)
    print("NEW BOARD TESTS PASSED")


def test_every_run_reports_and_tech_only(tmp_path=None):
    tmp = Path(tmp_path or "/tmp/poller_test3")
    tmp.mkdir(exist_ok=True)
    board = {"company": "Bank", "ats": "workday", "host": "b.wd1.myworkdayjobs.com", "tenant": "b", "site": "S", "tech_only": True}
    (tmp / "watchlist.json").write_text(json.dumps({"include_simplify": True, "boards": [board]}))
    (tmp / "seen.json").write_text(json.dumps({"version": 2, "sources": ["simplify", "wd:b/s"], "ids": ["x"]}))
    web = Web()
    assert web.run(tmp) == []
    assert web.status == [("Didn't find any new internships. Checked 1 companies.", True)], web.status

    web.wd = [{"title": t, "externalPath": f"/job/Austin/T_R4000{i}", "locationsText": "Austin", "postedOn": "Posted Today"}
              for i, t in enumerate(("2027 Technology Summer Analyst", "Platform Engineer Intern", "Wealth Management Intern"))]
    assert sorted(web.run(tmp)) == ["Bank: 2027 Technology Summer Analyst", "Bank: Platform Engineer Intern"]
    assert web.status == []  # a run with alerts doesn't also say nothing was found

    assert web.run(tmp) == [] and web.status == []  # a message just went out, so stay quiet

    def later():  # pretend the last message was 10 minutes ago
        s = json.loads((tmp / "seen.json").read_text())
        (tmp / "seen.json").write_text(json.dumps({**s, "last_message": s["last_message"] - 600}))

    # Apply Guy: recent technical internships alert from the very first run, everything else stays quiet
    (tmp / "watchlist.json").write_text(json.dumps({"include_simplify": True, "include_applyguy": True, "boards": [board]}))
    day = lambda n: poller.datetime.fromtimestamp(poller.time.time() - n * 86400).strftime("%Y-%m-%d")
    ag = lambda i, title, days=1, loc="Austin, TX", season="Summer 2027", url=None: {
        "id": str(i), "company": "AG", "title": title, "location": loc, "season": season, "posted": day(days),
        "url": "https://applyguy.ai/x", "listingUrl": url or f"https://ag/{i}"}
    web.applyguy = [ag(1, "Software Engineer Intern"), ag(2, "Software Engineer Intern", 20), ag(3, "Software Engineer"),
                    ag(4, "Brand Intern"), ag(5, "Data Intern", loc="London, UK"), ag(6, "Data Intern", season="Fall 2026"),
                    ag(7, "Platform Engineer Intern", url="https://b.wd1.myworkdayjobs.com/S/job/Austin/T_R40001")]
    assert web.run(tmp) == ["AG: Software Engineer Intern"]
    assert "https://ag/1" in web.sent[0]
    later()
    assert web.run(tmp) == [] and len(web.status) == 1

    later()
    web.wd_status = 500
    with mock.patch.object(Resp, "raise_for_status", lambda s: (_ for _ in ()).throw(poller.requests.HTTPError("500"))):
        web.run(tmp)
    assert web.status and web.status[0][0].startswith("Couldn't check") and web.status[0][1] is False
    print("STATUS TESTS PASSED")


def test_posting_dates(tmp_path=None):
    tmp = Path(tmp_path or "/tmp/poller_test4")
    tmp.mkdir(exist_ok=True)
    (tmp / "watchlist.json").write_text(json.dumps({"include_simplify": True, "boards": [
        {"company": "GH", "ats": "greenhouse", "token": "t"}]}))
    ts = lambda s: poller.datetime.fromisoformat(s).timestamp()
    now = ts("2026-12-25T23:30:00-06:00")
    # a bare date keeps its day; an exact time is shown in Central time
    assert poller.posted_label({"_ts": ts("2026-12-24T00:00:00+00:00")}) == "Posted Dec 24"
    assert poller.posted_label({"_ts": ts("2026-12-25T03:00:00+00:00")}) == "Posted Dec 24"
    assert poller.posted_label({"_ts": 0}) == poller.posted_label({}) == "Posting date unknown"
    assert not poller.too_old({"_ts": ts("2026-12-23T00:00:00+00:00")}, now)
    assert poller.too_old({"_ts": ts("2026-12-22T00:00:00+00:00")}, now)
    assert not poller.too_old({}, now)

    web = Web()
    web.simplify = [listing("1", "New", "SWE Intern", "https://n/1"), listing("2", "Old", "SWE Intern", "https://o/2", 3),
                    listing("3", "Undated", "SWE Intern", "https://u/3", date_posted=None),
                    listing("4", "Dated", "SWE Intern", "https://d/4", date_posted=poller.time.time() // 86400 * 86400),
                    # Simplify added these today, but the company's own board knows the real date
                    listing("5", "Late", "Data Intern", "https://g/2"), listing("6", "Fresh", "Data Intern", "https://g/1")]
    gh = [{"id": i, "title": "Data Intern", "location": {"name": "Austin, TX"}, "absolute_url": f"https://g/{i}",
           "first_published": poller.datetime.fromtimestamp(poller.time.time() - d * 86400, poller.timezone.utc).isoformat()}
          for i, d in ((1, 0), (2, 30))]
    plain = web.get
    web.get = lambda url, **kw: web.reply({"jobs": gh}) if "greenhouse" in url else plain(url, **kw)
    src = poller.board_src({"company": "GH", "ats": "greenhouse", "token": "t"})
    (tmp / "seen.json").write_text(json.dumps({"version": 2, "sources": ["simplify", src], "ids": ["x"]}))
    assert sorted(web.run(tmp)) == ["Dated: SWE Intern", "Fresh: Data Intern", "New: SWE Intern", "Undated: SWE Intern"], web.sent
    lines = {t.split(":")[0]: t.split("\n")[2] for t in web.sent}
    assert lines["Undated"] == "Posting date unknown"
    assert lines["New"].startswith("Added to Simplify ") and lines["New"].endswith("may have been posted earlier")
    assert lines["Fresh"].startswith("Posted ") and lines["Dated"].startswith("Posted "), lines
    assert web.run(tmp) == []  # the old ones were saved, so they never come back
    print("POSTING DATE TESTS PASSED")


def test_herakraft(tmp_path=None):
    tmp = Path(tmp_path or "/tmp/poller_test5")
    tmp.mkdir(exist_ok=True)
    (tmp / "watchlist.json").write_text(json.dumps({"include_simplify": True, "include_herakraft": True, "boards": []}))
    (tmp / "seen.json").write_text(json.dumps({"version": 2, "sources": ["simplify"], "ids": ["x"]}))
    when = lambda d: poller.datetime.fromtimestamp(poller.time.time() - d * 86400, poller.timezone.utc).isoformat()
    role = lambda i, company, title, days=0, loc="Austin, TX": {
        "id": i, "company": {"name": company}, "title": title, "location": {"raw": loc},
        "posted_at": None if days is None else when(days), "apply_url": f"https://recruiting.herakraft.co/r/{i}?src=api"}
    pages = {None: {"data": [role(1, "Citi", "Software Engineer Intern"), role(2, "Citi", "Data Intern", 9),
                             role(3, "Citi", "Sales Intern"), role(4, "Citi", "Data Intern", 0, "London, UK")], "next_cursor": "n"},
             "n": {"data": [role(5, "JPMorganChase", "SWE Intern, 2027"), role(6, "IBM", "AI Intern", None),
                            role(7, "Dell", "Data Intern")], "next_cursor": None}}
    web, calls, status = Web(), [], [200]
    # Simplify lists the JPMorgan role now, and an old Dell role that shares its title with a new one
    web.simplify = [listing("1", "JPMorgan Chase", "SWE Intern - 2027", "https://j/1"), listing("2", "Dell", "Data Intern", "https://d/2", 30)]
    plain = web.get

    def get(url, **kw):
        if "herakraft" not in url:
            return plain(url, **kw)
        calls.append(url)
        return web.reply(pages[kw["params"].get("cursor")], status[0])

    web.get = get
    assert sorted(web.run(tmp)) == ["Citi: Software Engineer Intern", "Dell: Data Intern", "IBM: AI Intern",
                                    "JPMorgan Chase: SWE Intern - 2027"], web.sent
    assert web.run(tmp) == []
    status[0] = 429  # told to slow down: leave it alone for an hour
    web.run(tmp)
    n = len(calls)
    web.run(tmp)
    assert len(calls) == n
    print("HERAKRAFT TESTS PASSED")


def test_own_sites():
    """Readers for companies with their own job site, fed small copies of the real page shapes."""
    google = [["11", "SWE Intern, Summer 2027", "", 0, 0, 0, 0, "Google", "en-US", [["Mountain View, CA, USA"]], 0, 0, [1, 0], [1798000000, 0]]]
    apple = json.dumps(json.dumps({"loaderData": {"search": {"searchResults": [
        {"positionId": "22", "postingTitle": "Software Internships", "postDateInGMT": "2026-12-21T22:10:34.394Z", "locations": [{"name": "Cupertino"}]}]}}}))
    card = ('<article><h3><a class="link" href="https://careers.twosigma.com/careers/JobDetail/NY-SWE/33"> SWE Intern &amp; More </a>'
            '</h3><span>United States - NY New York</span><a href="https://careers.twosigma.com/careers/JobDetail/NY-SWE/33">View role</a></article>')
    pages = {
        "google.com": f"AF_initDataCallback({{key: 'ds:1', hash: '2', data:{json.dumps([google, None, 1, 20])}, sideChannel: {{}}}});",
        "jobs.apple.com": f"window.__staticRouterHydrationData = JSON.parse({apple});",
        "twosigma": card,
        "microsoft": {"data": {"positions": [{"id": 44, "name": "SWE Intern", "standardizedLocations": ["Redmond, WA, US"], "postedTs": 5}]}},
        "netflix": {"positions": [{"id": 55, "name": "SWE Intern", "location": "Los Gatos, California", "t_create": 5}]},
        "smartrecruiters": {"content": [{"id": "66", "name": "SWE Intern", "releasedDate": "2026-12-20T00:00:00.000Z",
                                         "location": {"city": "Sunnyvale", "region": "CA", "country": "us"}}]},
    }

    def get(url, **kw):
        page = next(v for k, v in pages.items() if k in url)
        r = Resp(page)
        r.text, r.headers, r.status_code = page if isinstance(page, str) else "", {}, 200
        return r

    with mock.patch.object(poller.requests, "get", get), mock.patch.object(poller.time, "sleep", lambda s: None):
        got = [poller.fetch_google(), poller.fetch_apple(), poller.fetch_avature("Two Sigma", "https://careers.twosigma.com/careers/OpenRoles/intern"),
               poller.fetch_microsoft(), poller.fetch_netflix(), poller.fetch_smartrecruiters("LinkedIn", "LinkedIn3")]
        assert [len(g) for g in got] == [1] * 6, got
        assert [g[0]["url"].split("/")[-1] for g in got] == ["11", "22", "33", "44", "55", "66"]
        assert got[2][0]["title"] == "SWE Intern & More" and got[2][0]["location"] == "United States - NY New York"
        assert got[0][0]["_ts"] == 1798000000 and poller.posted_label(got[1][0]) == "Posted Dec 21"
        assert got[5][0]["location"] == "Sunnyvale, CA, US"
        # a redesigned page must show up as a failure, not as "no jobs"
        pages.update({"google.com": "<html></html>", "jobs.apple.com": "<html></html>"})
        for broken in (poller.fetch_google, poller.fetch_apple):
            try:
                broken()
                raise AssertionError(broken)
            except ValueError:
                pass
    print("OWN SITE TESTS PASSED")


if __name__ == "__main__":
    test_own_sites()
    test_posting_dates()
    test_herakraft()
    test_all()
    test_keys()
    test_new_boards()
    test_every_run_reports_and_tech_only()
