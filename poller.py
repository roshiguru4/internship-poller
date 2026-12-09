"""ATS poller: checks company job boards + the Simplify internship list,
and pushes new internship postings to your phone via ntfy.

Runs on GitHub Actions every 10 minutes. State lives in seen.json.
"""
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).parent
WATCHLIST = ROOT / "watchlist.json"
SEEN = ROOT / "seen.json"

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

TITLE_RE = re.compile(r"\b(intern|internship|co-?op)\b", re.I)
EXCLUDE_RE = re.compile(
    r"\b(phd|ph\.d|mba|ms only|master'?s only|marketing|sales|legal|recruit|hr\b|"
    r"design(er)?|finance intern|accounting)\b",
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

HEADERS = {"User-Agent": "internship-poller/1.0 (personal job alerts)"}
TIMEOUT = 20


def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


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
        })
    return out


def fetch_workday(company, host, tenant, site):
    """host like 'salesforce.wd12.myworkdayjobs.com'. Page size must be <= 20."""
    base = f"https://{host}"
    url = f"{base}/wday/cxs/{tenant}/{site}/jobs"
    out = []
    for offset in range(0, 100, 20):  # first 100 matches is plenty
        r = requests.post(
            url,
            json={"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": "intern"},
            headers={**HEADERS, "Content-Type": "application/json"},
            timeout=TIMEOUT,
        )
        r.raise_for_status()
        postings = r.json().get("jobPostings", [])
        for j in postings:
            path = j.get("externalPath", "")
            out.append({
                "id": f"wd:{tenant}:{path}",
                "company": company,
                "title": j.get("title", ""),
                "location": j.get("locationsText", ""),
                "url": f"{base}/en-US/{site}{path}" if path else base,
            })
        if len(postings) < 20:
            break
        time.sleep(0.5)
    return out


SIMPLIFY_URLS = [
    "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json",
    "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/main/.github/scripts/listings.json",
]
SIMPLIFY_CATEGORIES = re.compile(r"software|data|ai|ml|machine|quant", re.I)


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
    if cat and not SIMPLIFY_CATEGORIES.search(cat):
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
        })
    return out


def fetch_simplify():  # kept for backwards compatibility
    return simplify_jobs(fetch_simplify_raw())


BOARD_PATTERNS = {
    "greenhouse": re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_app\?for=)?([A-Za-z0-9_-]+)"),
    "lever": re.compile(r"jobs\.lever\.co/([A-Za-z0-9_.-]+)"),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)"),
}


def auto_boards(data, allowed_ats):
    """Every Greenhouse/Lever/Ashby board belonging to a company that has posted a
    relevant 2027 internship on Simplify. Tokens come from real job URLs."""
    found = {}
    for j in data:
        if not simplify_relevant(j):
            continue
        url = j.get("url") or ""
        for ats, pat in BOARD_PATTERNS.items():
            if ats not in allowed_ats:
                continue
            m = pat.search(url)
            if m and m.group(1).lower() not in ("embed", "jobs"):
                found[(ats, m.group(1))] = j.get("company_name", m.group(1))
                break
    return [{"company": c, "ats": ats, "token": tok, "auto": True} for (ats, tok), c in found.items()]


def normalize_key(job):
    url = (job.get("url") or "").split("?")[0].split("#")[0].rstrip("/").lower()
    return url or job["id"]


# ---------- alerts ----------

def notify(job, priority):
    title = f"{job['company']}: {job['title']}"[:200]
    body = f"{job['location'] or 'Location n/a'}\n{job['url']}"
    if DRY_RUN or not (NTFY_TOPIC or (TG_TOKEN and TG_CHAT)):
        print(f"[ALERT p{priority}] {title} | {body}")
        return
    if TG_TOKEN and TG_CHAT:
        star = "\u2b50 " if priority >= 5 else ""
        try:
            requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={"chat_id": TG_CHAT, "text": f"{star}{title}\n{body}",
                      "disable_web_page_preview": True},
                timeout=TIMEOUT,
            )
        except requests.RequestException as e:
            print(f"telegram failed for {title}: {e}", file=sys.stderr)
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
        except requests.RequestException as e:
            print(f"ntfy failed for {title}: {e}", file=sys.stderr)


def main():
    watch = load_json(WATCHLIST, {})
    seen = load_json(SEEN, {"ids": []})
    seen_ids = set(seen.get("ids", []))
    seen_sources = set(seen.get("sources", []))
    first_run = not seen_ids and not seen_sources  # seed silently so you don't get 500 alerts at once
    dream = {c.lower() for c in watch.get("dream_companies", [])}

    jobs, failures = [], []

    simplify_data = None
    if watch.get("include_simplify", True) or watch.get("auto_boards_from_simplify"):
        try:
            simplify_data = fetch_simplify_raw()
        except Exception as e:
            failures.append(f"Simplify: {e}")

    boards = [b for b in watch.get("boards", []) if not b.get("disabled")]
    if simplify_data and watch.get("auto_boards_from_simplify"):
        manual = {(b["ats"], b.get("token", "").lower()) for b in boards}
        skip = {t.lower() for t in watch.get("auto_skip_tokens", [])}
        for b in auto_boards(simplify_data, set(watch.get("auto_ats", ["greenhouse", "lever", "ashby"]))):
            if (b["ats"], b["token"].lower()) not in manual and b["token"].lower() not in skip:
                boards.append(b)

    def fetch_board(b):
        ats = b["ats"]
        if ats == "greenhouse":
            return fetch_greenhouse(b["company"], b["token"])
        if ats == "lever":
            return fetch_lever(b["company"], b["token"])
        if ats == "ashby":
            return fetch_ashby(b["company"], b["token"])
        if ats == "workday":
            return fetch_workday(b["company"], b["host"], b["tenant"], b["site"])
        raise ValueError(f"unknown ats {ats}")

    from concurrent.futures import ThreadPoolExecutor
    auto_fail = 0
    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = {pool.submit(fetch_board, b): b for b in boards}
        for fut, b in futures.items():
            try:
                jobs += fut.result()
            except Exception as e:  # one bad board should never kill the run
                if b.get("auto"):
                    auto_fail += 1
                else:
                    failures.append(f"{b.get('company')} ({b.get('ats')}): {e}")
    if auto_fail:
        failures.append(f"{auto_fail} auto-discovered boards failed (normal; ignored)")

    if simplify_data and watch.get("include_simplify", True):
        jobs += simplify_jobs(simplify_data)

    def source_of(job_id):
        parts = job_id.split(":")
        return ":".join(parts[:2]) if parts[0] != "simplify" else "simplify"

    new_sources = {source_of(j["id"]) for j in jobs} - seen_sources
    new, this_run = [], set()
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
        this_run.add(key)
        seen_ids.add(key)
        if source_of(j["id"]) in new_sources:
            continue  # board just added (or working for the first time): seed it silently
        new.append(j)

    if first_run:
        print(f"First run: seeded {len(seen_ids)} job IDs silently, no alerts sent.")
    else:
        new.sort(key=lambda j: j["company"].lower() not in dream)  # dream companies first
        MAX_ALERTS = 25
        for j in new[:MAX_ALERTS]:
            pr = 5 if j["company"].lower() in dream else 3
            notify(j, pr)
            time.sleep(1.1)  # stay under Telegram's ~1 msg/sec per chat
        if len(new) > MAX_ALERTS:
            notify({"company": "Poller", "title": f"+{len(new) - MAX_ALERTS} more new roles",
                    "location": "See the SimplifyJobs list for the rest",
                    "url": "https://github.com/SimplifyJobs/Summer2027-Internships"}, 3)
        print(f"{len(new)} new matching roles alerted.")

    seen_sources |= new_sources
    SEEN.write_text(json.dumps({"sources": sorted(seen_sources), "ids": sorted(seen_ids)}, indent=0))
    if new_sources and not first_run:
        print("Seeded new boards silently:", ", ".join(sorted(new_sources)))
    print(f"Checked {len(boards)} boards, {len(jobs)} postings total.")
    if failures:
        print("Boards that failed (fix or set disabled: true in watchlist.json):")
        for f in failures:
            print("  -", f)


if __name__ == "__main__":
    main()
