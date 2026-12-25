"""ATS poller: checks company job boards + the Simplify internship list,
and pushes new internship postings to your phone via ntfy.

Runs on GitHub Actions every 10 minutes. State lives in seen.json.
"""
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).parent
WATCHLIST = ROOT / "watchlist.json"
SEEN = ROOT / "seen.json"

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

TITLE_RE = re.compile(r"\b(interns?|internships?|co-?ops?|summer analysts?|student researchers?)\b", re.I)  # bank and Google names for interns
EXCLUDE_RE = re.compile(
    r"\b(phd|ph\.d|mba|ms only|master'?s only|marketing|sales|legal|recruit|hr\b|"
    r"design(er)?|finance intern|accounting|returnship|high school)\b",
    re.I,
)
US_RE = re.compile(
    r"\b(usa?|united states)\b|new york|nyc|chicago|san francisco|seattle|austin|"
    r"boston|st\.? louis|minneapolis|atlanta|denver|los angeles|san jose|"
    r"mountain view|palo alto|menlo park|sunnyvale|washington|dallas|houston|"
    r"philadelphia|pittsburgh|charlotte|miami|bellevue|redmond|\b(ca|ny|il|wa|tx|ma|mo|mn|ga|co|nc|pa|va|nj)\b",
    re.I,
)
NON_US_RE = re.compile(
    r"london|united kingdom|\buk\b|india|bangalore|bengaluru|hyderabad|pune|singapore|"
    r"hong kong|sydney|australia|amsterdam|dublin|ireland|toronto|vancouver|canada|"
    r"germany|berlin|munich|paris|france|tokyo|japan|shanghai|beijing|china|mexico|"
    r"brazil|poland|warsaw|netherlands|switzerland|zurich|israel|tel aviv|spain|"
    r"madrid|seoul|taipei|manila|philippines|romania|bucharest",
    re.I,
)

HEADERS = {
    "User-Agent": "internship-poller/1.0 (personal job alerts)",
    "Accept-Encoding": "gzip, deflate",  # some zstandard installs can't decode Amazon's zstd replies
}
TIMEOUT = 20


def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


# Auto-added Workday/Oracle/UKG employers are hospitals, retailers, factories, etc.,
# so their roles must also look technical.
BOARD_TECH_RE = re.compile(
    r"software|swe\b|develop(er|ment)\b|full[- ]?stack|back[- ]?end|front[- ]?end|data\b|machine learning|"
    r"\b(ai|ml|it|sre|qa)\b|artificial intelligence|quant|algorithm|platform|cloud|dev(sec)?ops|cyber|"
    r"information (security|technology|systems)|analytics|programm|computer|computing|technology|"
    r"firmware|embedded|robotics|trading",
    re.I,
)
# Boards marked "tech_only" in watchlist.json (banks, startups) also keep engineering and research roles.
TECH_ONLY_RE = re.compile(BOARD_TECH_RE.pattern + r"|engineer|research", re.I)
STATE_VERSION = 2         # bump when seen.json keys change format
MAX_AGE_DAYS = 2          # roles posted more than this many days ago are saved, not alerted
CENTRAL = ZoneInfo("America/Chicago")
STATUS_SECONDS = 480      # "nothing found" goes out about every 10 min, even when runs are 5 min apart
SWEEP_SECONDS = 3600      # full Workday "intern" search at most this often per board


def _iso_ts(v):
    if not v:
        return 0
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0


def posted_date(job):
    """The day a role was posted, or None if the site doesn't say."""
    ts = job.get("_ts")
    if not ts:
        return None
    # exactly midnight UTC means the site gave only a date, so don't shift it to the day before
    return datetime.fromtimestamp(ts, timezone.utc if ts % 86400 == 0 else CENTRAL).date()


def posted_label(job):
    day = posted_date(job)
    if not day:
        return "Posting date unknown"
    if job.get("_added"):
        return f"Added to Simplify {day:%b} {day.day}, may have been posted earlier"
    return f"Posted {day:%b} {day.day}"


def too_old(job, now):
    day = posted_date(job)
    return bool(day) and (datetime.fromtimestamp(now, CENTRAL).date() - day).days > MAX_AGE_DAYS


def _workday_ts(label):
    """'Posted Today' / 'Posted Yesterday' / 'Posted 30+ Days Ago' -> rough timestamp."""
    label = (label or "").lower()
    if "today" in label:
        return time.time()
    if "yesterday" in label:
        return time.time() - 86400
    m = re.search(r"(\d+)\+?\s+day", label)
    return time.time() - int(m.group(1)) * 86400 if m else 0


class RateLimited(Exception):
    def __init__(self, response):
        self.challenged = "cf-mitigated" in response.headers
        try:
            wait = int(response.headers.get("Retry-After") or 0)
        except ValueError:
            wait = 0
        self.wait = 86400 if self.challenged else max(wait, 3600)
        super().__init__("bot challenge, paused 24h" if self.challenged else f"429, paused {self.wait // 60} min")


def _check(r):
    if getattr(r, "status_code", 200) == 429 or "cf-mitigated" in getattr(r, "headers", {}):
        raise RateLimited(r)
    r.raise_for_status()
    return r.json()


def is_target_title(title):
    return bool(TITLE_RE.search(title or "")) and not EXCLUDE_RE.search(title or "")


def looks_us(location):
    if not location:
        return True  # unknown location: keep it rather than miss it
    if US_RE.search(location):
        return True
    return not NON_US_RE.search(location)  # e.g. plain "Remote" stays in


# ---------- fetchers: each returns list of dicts {id, company, title, location, url} ----------

def fetch_greenhouse(company, token):
    r = requests.get(
        f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs",
        headers=HEADERS, timeout=TIMEOUT,
    )
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        out.append({
            "id": f"gh:{token}:{j['id']}",
            "company": company,
            "title": j.get("title", ""),
            "location": (j.get("location") or {}).get("name", ""),
            "url": j.get("absolute_url", ""),
            "_ts": _iso_ts(j.get("first_published")),
        })
    return out


def fetch_lever(company, site):
    r = requests.get(
        f"https://api.lever.co/v0/postings/{site}?mode=json",
        headers=HEADERS, timeout=TIMEOUT,
    )
    r.raise_for_status()
    out = []
    for j in r.json():
        out.append({
            "id": f"lever:{site}:{j['id']}",
            "company": company,
            "title": j.get("text", ""),
            "location": (j.get("categories") or {}).get("location", ""),
            "url": j.get("hostedUrl", ""),
            "_ts": (j.get("createdAt") or 0) / 1000,
        })
    return out


def fetch_ashby(company, name):
    r = requests.get(
        f"https://api.ashbyhq.com/posting-api/job-board/{name}",
        headers=HEADERS, timeout=TIMEOUT,
    )
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        out.append({
            "id": f"ashby:{name}:{j['id']}",
            "company": company,
            "title": j.get("title", ""),
            "location": j.get("location", ""),
            "url": j.get("jobUrl", ""),
            "_ts": _iso_ts(j.get("publishedAt")),
        })
    return out


def fetch_workday(company, host, tenant, site, sweep=True):
    """host like 'salesforce.wd12.myworkdayjobs.com'. Page size must be <= 20.

    Every run reads the 20 newest postings plus the first page of an "intern" search.
    With sweep=True it reads up to 100 "intern" results."""
    base = f"https://{host}"
    url = f"{base}/wday/cxs/{tenant}/{site}/jobs"
    out, got = [], set()

    def page(search, offset):
        data = _check(requests.post(
            url,
            json={"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": search},
            headers={**HEADERS, "Content-Type": "application/json"},
            timeout=TIMEOUT,
        ))
        postings = data.get("jobPostings") or []
        for j in postings:
            path = j.get("externalPath") or ""
            if not path or path in got:
                continue
            got.add(path)
            loc = j.get("locationsText") or ""
            parts = path.strip("/").split("/")
            if len(parts) >= 3 and (not loc or re.match(r"\d+ locations?$", loc, re.I)):
                loc = f"{parts[1].replace('-', ' ')} ({loc})" if loc else parts[1].replace("-", " ")
            out.append({
                "id": f"wd:{tenant}:{path}",
                "company": company,
                "title": j.get("title") or "",
                "location": loc,
                "url": f"{base}/en-US/{site}{path}",
                "_ts": _workday_ts(j.get("postedOn")),
            })
        return len(postings)

    page("", 0)
    for offset in range(0, 100 if sweep else 20, 20):
        time.sleep(0.5)
        if page("intern", offset) < 20:
            break
    return out


def fetch_oracle(company, host, site):
    """Oracle Recruiting Cloud. limit/offset/sortBy only work inside `finder`."""
    data = _check(requests.get(
        f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
        "?onlyData=true&expand=requisitionList.secondaryLocations"
        f"&finder=findReqs;siteNumber={site},limit=200,offset=0,sortBy=POSTING_DATES_DESC",
        headers={**HEADERS, "Accept": "application/json"}, timeout=TIMEOUT,
    ))
    items = data.get("items") or [{}]
    out = []
    for j in items[0].get("requisitionList") or []:
        locs = [j.get("PrimaryLocation")] + [x.get("Name") for x in j.get("secondaryLocations") or []]
        out.append({
            "id": f"orc:{host}:{j.get('Id')}",
            "company": company,
            "title": j.get("Title") or "",
            "location": "; ".join(x for x in locs if x),
            "url": f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{j.get('Id')}",
            "_ts": _iso_ts(j.get("PostedDate")),
        })
    return out


def fetch_ukg(company, host, tenant, board):
    base = f"https://{host}/{tenant}/JobBoard/{board}"
    data = _check(requests.post(
        f"{base}/JobBoardView/LoadSearchResults",
        json={"opportunitySearch": {
            "Top": 50, "Skip": 0, "QueryString": "", "Filters": [],
            "OrderBy": [{"Value": "postedDateDesc", "PropertyName": "PostedDate", "Ascending": False}],
        }},
        headers={**HEADERS, "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        timeout=TIMEOUT,
    ))
    out = []
    for j in data.get("opportunities") or []:
        locs = []
        for loc in j.get("Locations") or []:
            addr = loc.get("Address") or {}
            bits = [addr.get("City"), (addr.get("State") or {}).get("Code"), (addr.get("Country") or {}).get("Name")]
            locs.append(", ".join(b for b in bits if b) or loc.get("LocalizedName") or "")
        out.append({
            "id": f"ukg:{board}:{j.get('Id')}",
            "company": company,
            "title": j.get("Title") or "",
            "location": "; ".join(x for x in locs if x),
            "url": f"{base}/OpportunityDetail?opportunityId={j.get('Id')}",
            "_ts": _iso_ts(j.get("PostedDate")),
        })
    return out


def fetch_amazon():
    out = []
    for query in ("software intern", "data intern"):
        for offset in (0, 10):
            rows = _check(requests.get(
                "https://www.amazon.jobs/en/search.json",
                params={"base_query": query, "sort": "recent", "result_limit": 10, "offset": offset,
                        "normalized_country_code[]": "USA"},
                headers=HEADERS, timeout=TIMEOUT,
            )).get("jobs") or []
            for j in rows:
                try:
                    ts = datetime.strptime(" ".join((j.get("posted_date") or "").split()), "%B %d, %Y").timestamp()
                except ValueError:
                    ts = 0
                out.append({
                    "id": f"amazon:{j.get('id_icims')}",
                    "company": "Amazon",
                    "title": j.get("title") or "",
                    "location": j.get("normalized_location") or "",
                    "url": f"https://www.amazon.jobs{j.get('job_path') or ''}",
                    "_ts": ts,
                })
            if len(rows) < 10:
                break
            time.sleep(0.5)
    return out


def fetch_google():
    """Google Careers has no public API; the search page carries its results as embedded JSON."""
    r = requests.get("https://www.google.com/about/careers/applications/jobs/results/",
                     params={"employment_type": "INTERN", "location": "United States", "sort_by": "date"},
                     headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    m = re.search(r"AF_initDataCallback\(\{key: 'ds:1'.*?data:(\[.*?\]), sideChannel", r.text, re.S)
    if not m:
        raise ValueError("page layout changed")
    return [{
        "id": f"google:{j[0]}",
        "company": "Google",
        "title": j[1] or "",
        "location": "; ".join(x[0] for x in j[9] or []),
        "url": f"https://www.google.com/about/careers/applications/jobs/results/{j[0]}",
        "_ts": j[13][0] if len(j) > 13 and j[13] else 0,  # the date Google sorts by
    } for j in json.loads(m[1])[0] or []]


def fetch_apple():
    out = []
    for page in (1, 2):
        r = requests.get("https://jobs.apple.com/en-us/search",
                         params={"team": "internships-STDNT-INTRN", "location": "united-states-USA",
                                 "sort": "newest", "page": page}, headers=HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        m = re.search(r'__staticRouterHydrationData = JSON\.parse\((".*?")\);', r.text, re.S)
        if not m:
            raise ValueError("page layout changed")
        rows = json.loads(json.loads(m[1]))["loaderData"]["search"]["searchResults"]
        for j in rows:
            out.append({
                "id": f"apple:{j['positionId']}",
                "company": "Apple",
                "title": j.get("postingTitle") or "",
                "location": "; ".join(x.get("name") or "" for x in j.get("locations") or []),
                "url": f"https://jobs.apple.com/en-us/details/{j['positionId']}",
                "_ts": _iso_ts(j.get("postDateInGMT")),
            })
        if len(rows) < 20:
            break
        time.sleep(0.5)
    return out


def fetch_microsoft():
    """One page, newest first. Microsoft limits quick repeat requests, so watchlist.json also spaces out its runs."""
    data = _check(requests.get(
        "https://apply.careers.microsoft.com/api/pcsx/search",
        params={"domain": "microsoft.com", "query": "intern", "location": "United States",
                "start": 0, "sort_by": "timestamp"}, headers=HEADERS, timeout=TIMEOUT))
    return [{
        "id": f"microsoft:{j['id']}",
        "company": "Microsoft",
        "title": j.get("name") or "",
        "location": "; ".join(j.get("standardizedLocations") or j.get("locations") or []),
        "url": f"https://apply.careers.microsoft.com/careers/job/{j['id']}",
        "_ts": j.get("postedTs") or 0,
    } for j in (data.get("data") or {}).get("positions") or []]


def fetch_netflix():
    data = _check(requests.get("https://explore.jobs.netflix.net/api/apply/v2/jobs",
                               params={"domain": "netflix.com", "query": "intern", "sort_by": "new"},
                               headers=HEADERS, timeout=TIMEOUT))
    return [{
        "id": f"netflix:{j['id']}",
        "company": "Netflix",
        "title": j.get("name") or "",
        "location": j.get("location") or "",
        "url": f"https://explore.jobs.netflix.net/careers/job/{j['id']}",
        "_ts": j.get("t_create") or 0,
    } for j in data.get("positions") or []]


def fetch_avature(company, search):
    """`search` is the company's Avature search page for "intern", e.g. .../careers/SearchJobs/intern"""
    out, got = [], set()
    for _ in range(3):
        r = requests.get(search, params={"jobOffset": len(got)} if got else None, headers=HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        cards = re.findall(r"<article.*?</article>", r.text, re.S)
        if not cards and not got and "JobDetail" in r.text:
            raise ValueError("page layout changed")
        fresh = 0
        for card in cards:
            m = re.search(r'href="([^"]*/JobDetail/[^"]*?(\d+))"[^>]*>\s*([^<]+?)\s*<', card)
            if not m or m[2] in got:
                continue
            got.add(m[2])
            fresh += 1
            text = [x for x in (html.unescape(s).strip() for s in re.findall(r">([^<>]+)<", card)) if x]
            title = html.unescape(m[3])
            after = text[text.index(title) + 1:] if title in text else []
            out.append({
                "id": f"avature:{company}:{m[2]}",
                "company": company,
                "title": title,
                "location": after[0] if after and after[0] not in ("Apply", "Save", "View role") else "",
                "url": m[1],
            })
        if not fresh:
            break
        time.sleep(0.5)
    return out


def fetch_smartrecruiters(company, token):
    data = _check(requests.get(f"https://api.smartrecruiters.com/v1/companies/{token}/postings",
                               params={"q": "intern", "country": "us", "limit": 100},
                               headers=HEADERS, timeout=TIMEOUT))
    out = []
    for j in data.get("content") or []:
        loc = j.get("location") or {}
        out.append({
            "id": f"sr:{token}:{j['id']}",
            "company": company,
            "title": j.get("name") or "",
            "location": loc.get("fullLocation") or ", ".join(
                x for x in (loc.get("city"), loc.get("region"), (loc.get("country") or "").upper()) if x),
            "url": f"https://jobs.smartrecruiters.com/{token}/{j['id']}",
            "_ts": _iso_ts(j.get("releasedDate")),
        })
    return out


# companies with their own job site: ats name in watchlist.json -> reader
OWN_SITES = {"amazon": fetch_amazon, "google": fetch_google, "apple": fetch_apple,
             "microsoft": fetch_microsoft, "netflix": fetch_netflix}


SIMPLIFY_URLS = [
    "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json",
    "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/main/.github/scripts/listings.json",
]
SIMPLIFY_CATEGORIES = re.compile(r"software|data|ai|ml|machine|quant", re.I)
# Simplify files some software roles under "Hardware"; let clearly technical titles through.
TECH_TITLE_RE = re.compile(
    r"software|swe\b|developer|full[- ]?stack|back[- ]?end|front[- ]?end|data|machine learning|\bml\b|\bai\b|"
    r"quant|platform|cloud|devops|security|analytics|programm", re.I)


def fetch_simplify_raw():
    for u in SIMPLIFY_URLS:
        try:
            r = requests.get(u, headers=HEADERS, timeout=TIMEOUT)
            if r.ok:
                return r.json()
        except requests.RequestException:
            continue
    raise RuntimeError("Simplify listings.json not reachable")


def simplify_relevant(j):
    if not j.get("active", True) or not j.get("is_visible", True):
        return False
    cat = j.get("category") or ""
    if cat and not SIMPLIFY_CATEGORIES.search(cat) and not TECH_TITLE_RE.search(j.get("title") or ""):
        return False
    terms = [t for t in (j.get("terms") or []) if t and t != "N/A"]
    if terms and not any("2027" in t for t in terms):
        return False  # skip Summer/Fall 2026 etc.
    degrees = j.get("degrees") or []
    if degrees and "Bachelor's" not in degrees:
        return False  # grad-only roles
    return True


def simplify_jobs(data):
    out = []
    for j in data:
        if not simplify_relevant(j):
            continue
        locs = j.get("locations") or []
        out.append({
            "id": f"simplify:{j.get('id')}",
            "company": j.get("company_name", ""),
            "title": j.get("title", ""),
            "location": "; ".join(locs) if isinstance(locs, list) else str(locs),
            "url": j.get("url", ""),
            "_from_simplify": True,
            "_ts": j.get("date_posted") or 0,
            # a bare date is the company's posting date; a clock time is only when Simplify added the role
            "_added": bool((j.get("date_posted") or 0) % 86400),
        })
    return out


# Apply Guy's public list (CC BY 4.0), refreshed every 10 minutes. Covers some companies whose own sites block us.
APPLYGUY_URL = "https://raw.githubusercontent.com/ApplyGuy/2027-Internships/HEAD/data/internships.json"


def fetch_applyguy():
    r = requests.get(APPLYGUY_URL, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for j in r.json()["jobs"]:
        season = j.get("season") or ""
        if "2026" in season or not j.get("listingUrl") or not TECH_ONLY_RE.search(j.get("title") or ""):
            continue
        out.append({
            "id": f"applyguy:{j.get('id')}",
            "company": j.get("company") or "",
            "title": j["title"],
            "location": j.get("location") or "",
            "url": j["listingUrl"],
            "_ts": _iso_ts(j.get("posted")),
        })
    return out


# Herakraft's public API (no key needed). The free plan shows a role 60 minutes after Herakraft finds it.
HERAKRAFT_URL = "https://recruiting.herakraft.co/api/v1/roles"


def fetch_herakraft():
    since = datetime.fromtimestamp(time.time() - (MAX_AGE_DAYS + 1) * 86400, timezone.utc)
    params = {"level": "intern", "undergrad": 1, "clearance": 1, "posted_after": since.strftime("%Y-%m-%dT%H:%M:%SZ")}
    out = []
    for _ in range(5):
        data = _check(requests.get(HERAKRAFT_URL, params=params, headers=HEADERS, timeout=TIMEOUT))
        for j in data["data"]:
            if not TECH_ONLY_RE.search(j.get("title") or ""):
                continue
            out.append({
                "id": f"herakraft:{j['id']}",
                "company": (j.get("company") or {}).get("name") or "",
                "title": j["title"],
                "location": (j.get("location") or {}).get("raw") or "",
                "url": j["apply_url"],
                "_ts": _iso_ts(j.get("posted_at")),
            })
        if not data.get("next_cursor"):
            break
        params["cursor"] = data["next_cursor"]
    return out


def role_name(job):
    """Company and title without spacing or punctuation. Herakraft's links are its own, so names are all we can match."""
    return tuple(re.sub(r"[^a-z0-9]", "", (job[k] or "").lower()) for k in ("company", "title"))


def fetch_simplify():  # kept for backwards compatibility
    return simplify_jobs(fetch_simplify_raw())


BOARD_PATTERNS = {
    "greenhouse": re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_app\?for=)?([A-Za-z0-9_-]+)"),
    "lever": re.compile(r"jobs\.lever\.co/([A-Za-z0-9_.-]+)"),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)"),
    "smartrecruiters": re.compile(r"jobs\.smartrecruiters\.com/([A-Za-z0-9_-]+)/\d"),
}


WORKDAY_URL = re.compile(
    r"https://([^./]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Za-z]{2}/)?([^/?#]+)/(?:job|details)/")
# Only real site numbers (CX, CX_1001). Oracle silently serves another site's jobs for a
# name it doesn't know, so vanity sites such as /sites/Honeywell stay with Simplify.
ORACLE_URL = re.compile(r"https://([^/]+\.oraclecloud\.com)/hcmUI/CandidateExperience/[^/]+/sites/(CX(?:_\d+)?)/")
UKG_URL = re.compile(r"https://(recruiting\d*\.ultipro\.com)/([^/]+)/JobBoard/([0-9a-f-]{36})", re.I)


def board_src(b):
    """Stable name for a board; seen.json uses it to tell new boards from known ones."""
    ats = b["ats"]
    if ats == "workday":
        return f"wd:{b['tenant']}/{b['site']}".lower()
    if ats == "oracle":
        return f"orc:{b['host']}/{b['site']}".lower()
    if ats == "ukg":
        return f"ukg:{b['board']}".lower()
    if ats in OWN_SITES:
        return ats
    if ats == "avature":
        return f"avature:{b['search']}".lower()
    if ats == "smartrecruiters":
        return f"sr:{b['token']}".lower()
    return f"{'gh' if ats == 'greenhouse' else ats}:{b['token']}"


def auto_boards(data, allowed_ats, limits=None, known=(), dream=(), skip=()):
    """Boards of companies with a relevant 2027 internship on Simplify, taken from real job URLs.
    `limits` caps how many boards of one ATS are used, e.g. {"workday": 20}. Boards already in
    use keep their place; free places go to dream companies, then to whoever posts most."""
    found, count = {}, {}
    for j in data:
        if not simplify_relevant(j):
            continue
        url, company = j.get("url") or "", j.get("company_name") or ""
        b = None
        for ats, pat in BOARD_PATTERNS.items():
            m = pat.search(url)
            if m and m.group(1).lower() not in ("embed", "jobs"):
                b = {"ats": ats, "token": m.group(1)}
                break
        if not b and looks_us("; ".join(j.get("locations") or [])):
            if m := WORKDAY_URL.match(url):
                b = {"ats": "workday", "host": f"{m[1]}.{m[2]}.myworkdayjobs.com", "tenant": m[1], "site": m[3]}
            elif m := ORACLE_URL.match(url):
                b = {"ats": "oracle", "host": m[1], "site": m[2]}
            elif m := UKG_URL.match(url):
                b = {"ats": "ukg", "host": m[1], "tenant": m[2], "board": m[3]}
        if not b or b["ats"] not in allowed_ats:
            continue
        src = board_src(b)
        if src.lower() in skip or (b.get("token") or b.get("tenant") or b["host"]).lower() in skip:
            continue
        found[src] = {**b, "company": company or b.get("token") or b.get("tenant") or b["host"], "auto": True}
        if any("2027" in (t or "") for t in j.get("terms") or []):
            count[src] = count.get(src, 0) + 1
    boards = list(found.values())
    for ats, cap in (limits or {}).items():
        group = [b for b in boards if b["ats"] == ats]
        group.sort(key=lambda b: (board_src(b) not in known, b["company"].lower() not in dream,
                                  -count.get(board_src(b), 0), board_src(b)))
        boards = [b for b in boards if b["ats"] != ats] + group[:cap]
    return boards


# Query parameters that identify a job. Everything else (utm_*, gh_src, ...) is dropped.
JOB_ID_PARAM = re.compile(
    r"[?&](token|job|jobid|job_id|opportunityid|req|reqid|rid|jid|id|jobreq|career_job_req_id|positionid|pid|p)=([^&#]+)", re.I)


def normalize_key(job):
    """One key per job, however it was linked, so the same role never alerts twice and
    two roles never share a key."""
    raw = (job.get("url") or "").strip().lower()
    if not raw:
        return job["id"]
    if m := re.search(r"[?&]gh_jid=(\d+)", raw) or re.search(r"greenhouse\.io/embed/job_app\?(?:.*&)?token=(\d+)", raw) \
            or re.search(r"greenhouse\.io/[^?#]*/jobs/(\d+)", raw):
        return f"gh/{m[1]}"
    url = re.sub(r"/(application|apply)$", "", raw.split("?")[0].split("#")[0].rstrip("/"))
    if "myworkdayjobs.com" in url:
        url = re.sub(r"/apply/.*$", "", url)
    if m := re.match(r"https?://([^./]+)\.wd\d+\.myworkdayjobs\.com/.*?(?:job|details)/(?:[^/]+/)?([^/]+)$", url):
        # one requisition on two sites differs only by a trailing -1, -2
        slug = re.sub(r"(?<=\d{5})-\d{1,2}$", "", m[2])
        return f"wd/{m[1]}/{slug}"
    if m := re.match(r"https?://([^/]+\.oraclecloud\.com)/.*/(?:job|preview)/([^/]+)$", url):
        return f"orc/{m[1]}/{m[2]}"
    if m := re.match(r"https?://(?:www\.)?amazon\.jobs/.*?jobs/([^/]+)", url):
        return f"amazon/{m[1]}"
    if m := re.match(r"https?://(?:www\.)?google\.com/about/careers/.*/results/(\d+)", url):
        return f"google/{m[1]}"
    if m := re.match(r"https?://jobs\.apple\.com/.*?details/(\d+)", url):
        return f"apple/{m[1]}"
    if m := re.match(r"https?://jobs\.smartrecruiters\.com/([^/]+)/(\d+)", url):
        return f"sr/{m[1]}/{m[2]}"
    if m := re.match(r"https?://careers\.twosigma\.com/.*/jobdetail/(?:.*/)?(\d+)$", url) \
            or re.match(r"https?://twosigma\.avature\.net/.*/jobdetail/(?:.*/)?(\d+)$", url):
        return f"twosigma/{m[1]}"
    if m := re.match(r"https?://([^./]+)\.avature\.net/.*/jobdetail/(?:.*/)?(\d+)$", url):
        return f"avature/{m[1]}/{m[2]}"
    if m := JOB_ID_PARAM.search(raw):
        url += f"?{m[1]}={m[2]}"
    return url or job["id"]


# ---------- alerts ----------

def tg_send(text, silent=False):
    """True once Telegram accepts (or permanently rejects) the message, False if it should be retried."""
    for _ in range(3):
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={"chat_id": TG_CHAT, "text": text[:4096], "disable_web_page_preview": True,
                      "disable_notification": silent},
                timeout=TIMEOUT,
            )
        except requests.RequestException as e:
            print(f"telegram failed: {type(e).__name__}", file=sys.stderr)  # str(e) would print the token
            return False
        status = getattr(r, "status_code", 200)
        if status == 429:
            time.sleep((r.json().get("parameters") or {}).get("retry_after", 5) + 1)
            continue
        if status >= 400:
            print(f"telegram error {status}: {r.text[:200]}", file=sys.stderr)
        return status == 400 or status < 400
    return False


def send_digest(jobs):
    """Everything past the per-run cap, as a few long messages. Returns the jobs that failed to send."""
    chunks = [([], "")]
    for j in jobs:
        line = f"\n{j['company']}: {j['title']} | {posted_label(j)} | {j['url']}"[:1000]
        if len(chunks[-1][1]) + len(line) > 3800:
            chunks.append(([], ""))
        chunks[-1] = (chunks[-1][0] + [j], chunks[-1][1] + line)
    failed = []
    for i, (group, text) in enumerate(chunks):
        text = (f"+{len(jobs)} more new roles:" if i == 0 else "(continued)") + text
        if DRY_RUN or not (NTFY_TOPIC or (TG_TOKEN and TG_CHAT)):
            print("[DIGEST] " + text)
            continue
        ok = True
        if TG_TOKEN and TG_CHAT:
            ok = tg_send(text)
            time.sleep(1.1)
        elif NTFY_TOPIC:
            try:
                requests.post(f"{NTFY_SERVER}/{NTFY_TOPIC}", data=text.encode("utf-8"), headers={
                    "Title": f"+{len(jobs)} more new roles".encode("utf-8"), "Priority": "3",
                    "Click": group[0]["url"], "Tags": "briefcase"}, timeout=TIMEOUT)
            except requests.RequestException:
                ok = False
        if not ok:
            failed += group
    return failed


def notify(job, priority):
    """Returns False if the alert didn't go out and should be retried next run."""
    title = f"{job['company']}: {job['title']}"[:200]
    body = f"{job['location'] or 'Location n/a'}\n{posted_label(job)}\n{job['url']}"
    if DRY_RUN or not (NTFY_TOPIC or (TG_TOKEN and TG_CHAT)):
        print(f"[ALERT p{priority}] {title} | {body}")
        return True
    sent = []
    if TG_TOKEN and TG_CHAT:
        star = "\u2b50 " if priority >= 5 else ""
        sent.append(tg_send(f"{star}{title}\n{body}"))
    if NTFY_TOPIC:
        try:
            requests.post(
                f"{NTFY_SERVER}/{NTFY_TOPIC}",
                data=body.encode("utf-8"),
                headers={
                    "Title": title.encode("utf-8"),
                    "Priority": str(priority),
                    "Click": job["url"],
                    "Tags": "briefcase",
                },
                timeout=TIMEOUT,
            )
            sent.append(True)
        except requests.RequestException as e:
            print(f"ntfy failed for {title}: {type(e).__name__}", file=sys.stderr)
            sent.append(False)
    return any(sent)


def send_nothing_found(companies):
    """Sent when a run has no new roles, so every run shows up in Telegram. Arrives without a sound."""
    if companies:
        text = f"Didn't find any new internships. Checked {companies} companies."
    else:
        text = "Couldn't check for internships this run: no job site answered."
    if DRY_RUN or not (TG_TOKEN and TG_CHAT):
        print("[STATUS] " + text)
    else:
        tg_send(text, silent=bool(companies))


def main():
    watch = load_json(WATCHLIST, {})
    seen = load_json(SEEN, {"ids": []})
    seen_ids = set(seen.get("ids", []))
    seen_sources = set(seen.get("sources", []))
    paused = dict(seen.get("paused", {}))  # board -> time it may be tried again
    swept = dict(seen.get("swept", {}))    # workday board -> last full search
    last_message = seen.get("last_message", 0)
    now = time.time()
    first_run = not seen_ids and not seen_sources  # seed silently so you don't get 500 alerts at once
    upgrading = not first_run and seen.get("version", 1) < STATE_VERSION
    dream = {c.lower() for c in watch.get("dream_companies", [])}

    if upgrading:  # translate old saved links into the new key format so nothing re-alerts needlessly
        seen_ids |= {normalize_key({"url": k, "id": k}) for k in seen_ids if k.startswith("http")}

    # links saved before Google, Apple, SmartRecruiters and Avature jobs had short keys
    seen_ids |= {normalize_key({"url": k, "id": k}) for k in seen_ids if re.match(
        r"https?://(www\.google\.com/about/careers|jobs\.apple\.com|jobs\.smartrecruiters\.com|[^/]*avature\.net|careers\.twosigma\.com)", k)}

    failures = []
    simplify_data = None
    if watch.get("include_simplify", True) or watch.get("auto_boards_from_simplify"):
        try:
            simplify_data = fetch_simplify_raw()
        except Exception as e:
            failures.append(f"Simplify: {e}")

    boards = [b for b in watch.get("boards", []) if not b.get("disabled")]
    if watch.get("include_amazon"):
        boards.append({"company": "Amazon", "ats": "amazon"})
    if upgrading:  # Workday boards used to be saved by tenant only
        seen_sources |= {board_src(b) for b in boards
                         if b["ats"] == "workday" and f"wd:{b['tenant']}" in seen_sources}
    if simplify_data and watch.get("auto_boards_from_simplify"):
        # disabled boards count as manual too, so switching one off also stops auto-discovery of it
        manual = {board_src(b).lower() for b in watch.get("boards", [])}
        skip = {t.lower() for t in watch.get("auto_skip_tokens", [])}
        boards += auto_boards(simplify_data, set(watch.get("auto_ats", ["greenhouse", "lever", "ashby"])),
                              watch.get("auto_limits"), seen_sources, dream, manual | skip)
    paused = {src: t for src, t in paused.items() if t > now}
    resting = [b for b in boards if board_src(b) in paused]
    boards = [b for b in boards if board_src(b) not in paused]
    sweeping = {board_src(b) for b in boards if b["ats"] == "workday"
                and now - swept.get(board_src(b), 0) > SWEEP_SECONDS}

    def fetch_board(b):
        ats = b["ats"]
        if ats == "greenhouse":
            return fetch_greenhouse(b["company"], b["token"])
        if ats == "lever":
            return fetch_lever(b["company"], b["token"])
        if ats == "ashby":
            return fetch_ashby(b["company"], b["token"])
        if ats == "workday":
            return fetch_workday(b["company"], b["host"], b["tenant"], b["site"], board_src(b) in sweeping)
        if ats == "oracle":
            return fetch_oracle(b["company"], b["host"], b["site"])
        if ats == "ukg":
            return fetch_ukg(b["company"], b["host"], b["tenant"], b["board"])
        if ats == "smartrecruiters":
            return fetch_smartrecruiters(b["company"], b["token"])
        if ats == "avature":
            return fetch_avature(b["company"], b["search"])
        if ats in OWN_SITES:
            return OWN_SITES[ats]()
        raise ValueError(f"unknown ats {ats}")

    # Simplify first: a role that reveals a new board must alert before that board is seeded silently
    jobs = []
    fetched = set()
    if simplify_data and watch.get("include_simplify", True):
        jobs = [{**j, "_src": "simplify"} for j in simplify_jobs(simplify_data)]
        fetched.add("simplify")

    from concurrent.futures import ThreadPoolExecutor
    answered = set()  # companies whose board replied
    site_ts = {}  # job key -> posting time from the company's own board
    stats = {}  # ats -> [answered, rate limited, failed]
    with ThreadPoolExecutor(max_workers=16) as pool:
        futures = {pool.submit(fetch_board, b): b for b in boards}
        for fut, b in futures.items():
            src, tally = board_src(b), stats.setdefault(b["ats"], [0, 0, 0])
            try:
                rows = fut.result()
            except RateLimited as e:
                tally[1] += 1
                paused[src] = now + e.wait
                failures.append(f"{b.get('company')} ({b['ats']}): {e}")
                continue
            except Exception as e:  # one bad board should never kill the run
                tally[2] += 1
                if not b.get("auto") or b["ats"] in ("workday", "oracle", "ukg", "smartrecruiters"):
                    failures.append(f"{b.get('company')} ({b['ats']}): {e}")
                continue
            tally[0] += 1
            fetched.add(src)  # known from now on, even if it has no jobs yet
            if src in sweeping:
                swept[src] = now
            if b.get("every_minutes"):  # a site that wants fewer requests: leave it alone until then
                paused[src] = now + b["every_minutes"] * 60 - 60
            answered.add(b["company"].lower())
            site_ts.update((normalize_key(j), j["_ts"]) for j in rows if j.get("_ts") and is_target_title(j["title"]))
            keep = None
            if b.get("tech_only"):
                keep = TECH_ONLY_RE
            elif b.get("auto") and b["ats"] in ("workday", "oracle", "ukg", "smartrecruiters"):
                keep = BOARD_TECH_RE
            jobs += [{**j, "_src": src} for j in rows if not keep or keep.search(j["title"])]

    # last, so a role that is also on Simplify or a company board keeps that nicer company name
    if watch.get("include_applyguy"):
        try:
            jobs += [{**j, "_src": "applyguy"} for j in fetch_applyguy()]
        except Exception as e:
            failures.append(f"Apply Guy: {e}")

    if watch.get("include_herakraft") and "herakraft" not in paused:
        try:
            # skip roles another source is already listing as recent
            listed = {role_name(j) for j in jobs if not too_old(j, now)}
            jobs += [{**j, "_src": "herakraft"} for j in fetch_herakraft() if role_name(j) not in listed]
        except RateLimited as e:
            paused["herakraft"] = now + e.wait
            failures.append(f"Herakraft: {e}")
        except Exception as e:
            failures.append(f"Herakraft: {e}")

    for j in jobs:  # the company's own date beats Simplify's
        if j.get("_from_simplify") and (ts := site_ts.get(normalize_key(j))):
            j.update(_ts=ts, _added=False)

    new_sources = fetched - seen_sources
    new, this_run, stale = [], set(), 0
    for j in jobs:
        # only relevant roles are stored, so seen.json stays small
        if not j.get("_from_simplify") and not is_target_title(j["title"]):
            continue
        if EXCLUDE_RE.search(j["title"] or ""):
            continue
        if not looks_us(j["location"]):
            continue
        key = normalize_key(j)
        if key in seen_ids or j["id"] in seen_ids or key in this_run:
            continue
        if upgrading:
            # the old format saved this link without its query; if the job's own ID is in that
            # part, it was this exact role, not another one hiding behind the same page
            old = (j["url"] or "").split("?")[0].split("#")[0].rstrip("/").lower()
            if old in seen_ids and re.split(r"[/=]", key)[-1] in old:
                seen_ids.add(key)
                continue
        this_run.add(key)
        seen_ids.add(key)
        if j["_src"] in new_sources:
            continue  # board just added (or working for the first time): seed it silently
        if too_old(j, now):
            stale += 1
            continue
        new.append({**j, "_key": key})

    if first_run:
        print(f"First run: seeded {len(seen_ids)} job IDs silently, no alerts sent.")
    else:
        # dream companies first, then newest first (Simplify's list is oldest-first)
        new.sort(key=lambda j: (j["company"].lower() not in dream, -(j.get("_ts") or 0)))
        MAX_ALERTS = 25
        failed = []
        for j in new[:MAX_ALERTS]:
            if not notify(j, 5 if j["company"].lower() in dream else 3):
                failed.append(j)
            time.sleep(1.1)  # stay under Telegram's ~1 msg/sec per chat
        if len(new) > MAX_ALERTS:
            failed += send_digest(new[MAX_ALERTS:])
        seen_ids -= {j["_key"] for j in failed}  # not delivered: try again next run
        print(f"{len(new) - len(failed)} new matching roles alerted.")
        if new:
            last_message = now
        elif now - last_message >= STATUS_SECONDS:
            send_nothing_found(len(answered))
            last_message = now
        if failed:
            print(f"{len(failed)} alerts failed to send and will be retried next run.")
    if stale:
        print(f"{stale} older roles saved without an alert.")

    seen_sources |= new_sources
    SEEN.write_text(json.dumps({
        "version": STATE_VERSION, "sources": sorted(seen_sources),
        "paused": {k: int(v) for k, v in sorted(paused.items())},
        "last_message": int(last_message),
        "swept": {k: int(v) for k, v in sorted(swept.items())},
        "ids": sorted(seen_ids),
    }, indent=0))
    if new_sources and not first_run:
        print("Seeded new boards silently:", ", ".join(sorted(new_sources)))
    print(f"Checked {len(boards)} boards, {len(jobs)} postings total.")
    for ats, (ok, limited, bad) in sorted(stats.items()):
        print(f"  {ats}: {ok} answered, {limited} rate limited, {bad} failed")
    if resting:
        print("Not due yet, or paused after a rate limit:", ", ".join(sorted(b["company"] for b in resting)))
    if failures:
        print("Boards that failed (fix or set disabled: true in watchlist.json):")
        for f in failures:
            print("  -", f)


if __name__ == "__main__":
    main()
