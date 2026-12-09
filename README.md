# Internship poller

Checks company job boards (Greenhouse, Lever, Ashby, Workday) and the Simplify Summer 2027 list every 10 minutes, and pushes each new US internship to your phone through ntfy. Tapping the alert opens the apply page.

## Setup (about 15 minutes)

1. **Phone alerts.** Install the **ntfy** app (iOS/Android). Tap **+** and subscribe to a long random topic name, e.g. `roshan-jobs-7f3k9q2m8x1v4b6n`. Anyone who knows the name can read it, so make it random.
2. **Repo.** On GitHub, create a new **public** repository (public = Actions are free). Upload every file in this folder, including the hidden `.github/workflows/poll.yml`.
   - Easiest: on your Mac, unzip, then in Terminal: `cd internship-poller && git init && git add -A && git commit -m init && git branch -M main && git remote add origin https://github.com/<you>/<repo>.git && git push -u origin main`
3. **Secret.** Repo → **Settings → Secrets and variables → Actions → New repository secret**. Name `NTFY_TOPIC`, value = your topic name from step 1.
4. **Write permission.** Repo → **Settings → Actions → General → Workflow permissions** → select **Read and write permissions** → Save.
5. **First run.** Repo → **Actions** tab → enable workflows if asked → **Poll job boards** → **Run workflow**. The first run only records the jobs that already exist (no alerts). After that, every 10 minutes, you get a push only for new postings.
6. **Test the phone link.** In Terminal: `curl -H "Click: https://example.com" -d "test alert" ntfy.sh/<your-topic>` should buzz your phone.

## Maintaining it

- **Add a company:** edit `watchlist.json`. Find the token in the careers URL:
  - Greenhouse: `job-boards.greenhouse.io/<token>` or `boards.greenhouse.io/<token>`
  - Lever: `jobs.lever.co/<token>`
  - Ashby: `jobs.ashbyhq.com/<token>`
  - Workday: `https://<host>/en-US/<site>/...` where host looks like `company.wd5.myworkdayjobs.com`; tenant is usually the first part of the host.
- **Check for broken boards:** open the latest run in the Actions tab; the log lists any board that failed. Fix its token or add `"disabled": true`. Entries marked `"verified": false` are best guesses.
- **Dream companies** in `watchlist.json` alert at max priority (loud).
- New boards you add are seeded silently, so you won't get a flood of old postings.
- GitHub can delay scheduled runs at busy times; expect alerts within roughly 5-30 minutes of a posting.

## Run locally

`pip install requests && DRY_RUN=1 python poller.py` prints alerts instead of sending them. Tests: `python tests/test_poller.py`.
