#!/usr/bin/env python3
"""
Hydra development tracker, build script.

Fetches data for cardano-scaling/hydra from the GitHub REST API and renders a
self-contained HTML dashboard, modeled on engineering.iog.io/leios.

Designed to run on a GitHub Actions runner (where api.github.com is reachable
and GITHUB_TOKEN gives 5000 req/hr). Output goes to ./site/index.html.

Environment:
    GITHUB_TOKEN  required for API auth (Actions provides it automatically)
    HYDRA_REPO    optional override of the target repo (default: cardano-scaling/hydra)
    SITE_DOMAIN   optional custom domain to write into site/CNAME
"""
from __future__ import annotations

import json
import html
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

import requests

REPO = os.environ.get("HYDRA_REPO", "cardano-scaling/hydra")
TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
SITE_DOMAIN = os.environ.get("SITE_DOMAIN", "").strip()

HERE = Path(__file__).parent
SITE_DIR = HERE / "site"
SITE_DIR.mkdir(exist_ok=True)
NOW = datetime.now(timezone.utc)

API = "https://api.github.com"


# ---------- HTTP ---------- #

def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "hydra-tracker/1.0",
    })
    if TOKEN:
        s.headers["Authorization"] = f"Bearer {TOKEN}"
    else:
        print("WARNING: no GITHUB_TOKEN; falling back to anonymous requests "
              "(60 req/hr, will likely rate-limit).", file=sys.stderr)
    return s


def gh_get(session: requests.Session, path: str, params: dict | None = None) -> Any:
    """GET an API path, with light retry on 502/429."""
    url = path if path.startswith("http") else f"{API}{path}"
    for attempt in range(3):
        r = session.get(url, params=params, timeout=20)
        if r.status_code == 200:
            return r.json()
        if r.status_code in (202,):  # stats endpoints sometimes need a warm-up
            time.sleep(2 + attempt * 2)
            continue
        if r.status_code in (429, 502, 503, 504):
            wait = int(r.headers.get("Retry-After", "3"))
            time.sleep(wait)
            continue
        if r.status_code == 404:
            return None
        r.raise_for_status()
    print(f"WARN: gave up on {url} after retries (last status {r.status_code})", file=sys.stderr)
    return None


def gh_search_count(session: requests.Session, query: str) -> int:
    data = gh_get(session, "/search/issues", params={"q": query, "per_page": 1})
    return int(data.get("total_count", 0)) if data else 0


# ---------- Data fetchers ---------- #

def fetch_repo(session):
    return gh_get(session, f"/repos/{REPO}") or {}


def fetch_open_prs(session, limit=20):
    return gh_get(session, f"/repos/{REPO}/pulls",
                  params={"state": "open", "sort": "updated",
                          "direction": "desc", "per_page": limit}) or []


def fetch_merged_prs(session, limit=12):
    """Closed PRs sorted by recently updated. Filter to merged ones only."""
    closed = gh_get(session, f"/repos/{REPO}/pulls",
                    params={"state": "closed", "sort": "updated",
                            "direction": "desc", "per_page": limit * 2}) or []
    merged = [p for p in closed if p.get("merged_at")]
    return merged[:limit]


def fetch_recent_commits(session, limit=20):
    return gh_get(session, f"/repos/{REPO}/commits",
                  params={"sha": "master", "per_page": limit}) or []


def fetch_releases(session, limit=10):
    return gh_get(session, f"/repos/{REPO}/releases", params={"per_page": limit}) or []


def fetch_milestones(session, limit=10):
    return gh_get(session, f"/repos/{REPO}/milestones",
                  params={"state": "open", "sort": "due_on",
                          "direction": "asc", "per_page": limit}) or []


def fetch_contributors(session, limit=24):
    return gh_get(session, f"/repos/{REPO}/contributors",
                  params={"per_page": limit, "anon": "false"}) or []


def fetch_participation(session):
    """Weekly commit count for the past 52 weeks. Index 0 = oldest."""
    data = gh_get(session, f"/repos/{REPO}/stats/participation")
    if isinstance(data, dict):
        return data.get("all", []) or []
    return []


def fetch_workflow_runs(session, branch="master", limit=5):
    data = gh_get(session, f"/repos/{REPO}/actions/runs",
                  params={"branch": branch, "per_page": limit})
    return (data or {}).get("workflow_runs", [])


def fetch_counts(session):
    """Use search API for accurate state counts (not skewed by issue/PR conflation)."""
    return {
        "prs_open": gh_search_count(session, f"repo:{REPO} is:pr is:open"),
        "prs_closed_total": gh_search_count(session, f"repo:{REPO} is:pr is:closed"),
        "prs_merged_total": gh_search_count(session, f"repo:{REPO} is:pr is:merged"),
        "issues_open": gh_search_count(session, f"repo:{REPO} is:issue is:open"),
        "issues_closed_total": gh_search_count(session, f"repo:{REPO} is:issue is:closed"),
    }


# ---------- Helpers ---------- #

def parse_iso(s: str | None):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def relative_time(dt: datetime | None) -> str:
    if not dt:
        return ""
    delta = NOW - dt
    secs = int(delta.total_seconds())
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    if secs < 86400 * 7:
        return f"{secs // 86400}d ago"
    if secs < 86400 * 60:
        return f"{secs // (86400 * 7)}w ago"
    return dt.strftime("%b %d, %Y")


# Strip the cardano-scaling/hydra PR template checklist suffix.
PR_TEMPLATE_SUFFIX_RE = re.compile(
    r"\s*(?:CHANGELOG updated or not needed|Documentation updated or not needed|"
    r"Haddocks updated or not needed|No new TODOs introduced).*",
    re.IGNORECASE | re.DOTALL,
)


def clean_pr_body(body: str | None, max_chars: int = 220) -> str:
    if not body:
        return ""
    text = PR_TEMPLATE_SUFFIX_RE.sub("", body).strip()
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)  # strip HTML comments
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)   # strip fenced code
    text = re.sub(r"^[#>*\-]\s*", "", text, flags=re.MULTILINE)  # markdown markers
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_chars:
        text = text[:max_chars - 1].rstrip() + "…"
    return text


def commits_per_week(participation: list[int]) -> tuple[list[str], list[int]]:
    """Last 12 weeks from the 52-week participation array."""
    n = min(12, len(participation))
    if n == 0:
        return ([], [])
    values = participation[-n:]
    labels = []
    for i in range(n):
        week_start = NOW - timedelta(weeks=(n - 1 - i))
        labels.append(week_start.strftime("%b %d"))
    return labels, values


def commits_in_window(commits, days):
    cutoff = NOW - timedelta(days=days)
    return sum(
        1 for c in commits
        if (dt := parse_iso((c.get("commit") or {}).get("author", {}).get("date")))
        and dt >= cutoff
    )


def workflow_summary(runs):
    """Reduce workflow runs to a friendly summary."""
    if not runs:
        return None
    by_workflow: dict[str, dict] = {}
    for r in runs:
        name = r.get("name") or "Workflow"
        if name not in by_workflow:
            by_workflow[name] = {
                "name": name,
                "status": r.get("status"),
                "conclusion": r.get("conclusion"),
                "url": r.get("html_url"),
                "updated": r.get("updated_at"),
            }
    return list(by_workflow.values())[:4]


# ---------- Render ---------- #

def render(repo, prs_open, prs_merged, commits, releases, milestones,
           contributors, participation, counts, workflows):

    weekly_labels, weekly_values = commits_per_week(participation)
    last_week = sum(participation[-1:]) if participation else 0
    last_30_days = sum(participation[-5:]) if participation else 0  # ~4-5 weeks
    commits_last_year = sum(participation)

    latest_release = releases[0] if releases else None
    last_commit_dt = (
        parse_iso((commits[0].get("commit") or {}).get("author", {}).get("date"))
        if commits else None
    )

    refresh_human = NOW.strftime("%B %d, %Y at %H:%M UTC")

    def commit_card(c):
        commit_meta = c.get("commit") or {}
        author_meta = commit_meta.get("author") or {}
        author_user = c.get("author") or {}
        avatar = author_user.get("avatar_url", "") + ("&s=80" if author_user.get("avatar_url") else "")
        name = author_user.get("login") or author_meta.get("name") or "?"
        url = c.get("html_url", "")
        msg = (commit_meta.get("message") or "").split("\n", 1)[0]
        dt = parse_iso(author_meta.get("date"))
        return f"""
        <a class="activity-row" href="{html.escape(url)}" target="_blank" rel="noopener">
          <img class="avatar" src="{html.escape(avatar)}" alt="" width="32" height="32" loading="lazy"/>
          <div class="activity-body">
            <div class="activity-title">{html.escape(msg[:140])}</div>
            <div class="activity-meta"><span class="author">{html.escape(name)}</span> <span class="dot">•</span> <time>{relative_time(dt)}</time></div>
          </div>
        </a>"""

    def release_card(r, latest=False):
        dt = parse_iso(r.get("published_at") or r.get("created_at"))
        name = r.get("name") or r.get("tag_name") or "release"
        notes = (r.get("body") or "").strip()
        notes = re.sub(r"```.*?```", "", notes, flags=re.DOTALL)
        notes = re.sub(r"<!--.*?-->", "", notes, flags=re.DOTALL)
        notes = re.sub(r"\s+", " ", notes).strip()
        if len(notes) > 320:
            notes = notes[:317].rstrip() + "…"
        author = (r.get("author") or {}).get("login", "")
        badge = '<span class="badge badge-latest">Latest</span>' if latest else ""
        prerelease = '<span class="badge badge-prerelease">Pre-release</span>' if r.get("prerelease") else ""
        return f"""
        <a class="release-card" href="{html.escape(r.get('html_url',''))}" target="_blank" rel="noopener">
          <div class="release-head">
            <span class="release-version">{html.escape(name)}</span>
            {badge}{prerelease}
            <time class="release-date">{relative_time(dt)}</time>
          </div>
          <div class="release-notes">{html.escape(notes) or "No release notes."}</div>
          <div class="release-author">by {html.escape(author)}</div>
        </a>"""

    def pr_row(p):
        labels = [(l.get("name"), l.get("color")) for l in (p.get("labels") or [])][:4]
        labels_html = "".join(
            f'<span class="pr-label" style="background:#{html.escape(c or "eaeaea")}1f;color:#{html.escape(c or "555555")}">{html.escape(n)}</span>'
            for n, c in labels if n
        )
        draft_badge = '<span class="badge badge-draft">Draft</span>' if p.get("draft") else ""
        author = (p.get("user") or {}).get("login", "")
        dt = parse_iso(p.get("updated_at"))
        desc = clean_pr_body(p.get("body"))
        desc_html = (
            f'<div class="pr-desc">{html.escape(desc)}</div>'
            if desc
            else '<div class="pr-desc pr-desc-empty">No description provided.</div>'
        )
        return f"""
        <a class="pr-row" href="{html.escape(p.get('html_url',''))}" target="_blank" rel="noopener">
          <div class="pr-main">
            <div class="pr-title">
              <span class="pr-number">#{p.get('number','')}</span>
              <span class="pr-name">{html.escape(p.get('title','') or '')}</span>
              {draft_badge}
            </div>
            {desc_html}
            <div class="pr-meta">by {html.escape(author)} <span class="dot">•</span> updated {relative_time(dt)} {labels_html}</div>
          </div>
        </a>"""

    def milestone_row(m):
        open_n = m.get("open_issues", 0) or 0
        closed_n = m.get("closed_issues", 0) or 0
        total = open_n + closed_n
        pct = round((closed_n / total) * 100) if total else 0
        due = parse_iso(m.get("due_on"))
        due_str = f"due {due.strftime('%b %d, %Y')}" if due else "no due date"
        return f"""
        <a class="milestone-row" href="{html.escape(m.get('html_url',''))}" target="_blank" rel="noopener">
          <div class="milestone-head"><span class="milestone-title">{html.escape(m.get('title',''))}</span><span class="milestone-pct">{pct}%</span></div>
          <div class="milestone-bar"><div class="milestone-fill" style="width:{pct}%"></div></div>
          <div class="milestone-meta">{open_n} open • {closed_n} closed • {due_str}</div>
        </a>"""

    def contributor_chip(c):
        login = c.get("login") or "?"
        avatar = (c.get("avatar_url") or "") + "&s=80"
        n = c.get("contributions", 0)
        return f"""
        <a class="contrib-chip" href="https://github.com/{html.escape(login)}" target="_blank" rel="noopener" title="{html.escape(login)} ({n} contributions)">
          <img src="{html.escape(avatar)}" alt="{html.escape(login)}" loading="lazy" width="40" height="40"/>
        </a>"""

    def workflow_pill(w):
        status = w.get("conclusion") or w.get("status") or "unknown"
        cls = {
            "success": "wf-success",
            "failure": "wf-failure",
            "cancelled": "wf-cancelled",
            "in_progress": "wf-progress",
            "queued": "wf-progress",
        }.get(status, "wf-unknown")
        return f"""
        <a class="wf-pill {cls}" href="{html.escape(w.get('url',''))}" target="_blank" rel="noopener">
          <span class="wf-name">{html.escape(w.get('name','workflow'))}</span>
          <span class="wf-status">{html.escape(status)}</span>
        </a>"""

    commits_html = "\n".join(commit_card(c) for c in commits[:12]) or "<p class='empty'>No recent commits found.</p>"
    releases_html = "\n".join(release_card(r, latest=(i == 0)) for i, r in enumerate(releases[:4])) or "<p class='empty'>No releases yet.</p>"
    prs_open_html = "\n".join(pr_row(p) for p in prs_open[:8]) or "<p class='empty'>No open pull requests right now.</p>"
    prs_merged_html = "\n".join(pr_row(p) for p in prs_merged[:6]) or "<p class='empty'>No recently merged PRs found.</p>"
    milestones_html = "\n".join(milestone_row(m) for m in milestones[:6]) or "<p class='empty'>No open milestones.</p>"
    contributors_html = "\n".join(contributor_chip(c) for c in contributors[:24])
    workflows_html = "\n".join(workflow_pill(w) for w in (workflows or []))
    topics_html = " ".join(f'<span class="topic">{html.escape(t)}</span>' for t in (repo.get("topics") or [])[:8])

    chart_data = json.dumps({"labels": weekly_labels, "values": weekly_values})

    return TEMPLATE.format(
        refresh_human=refresh_human,
        repo=REPO,
        repo_url=f"https://github.com/{REPO}",
        description=html.escape(repo.get("description") or "Hydra Head, a fast scalable Layer 2 protocol for Cardano."),
        stars=repo.get("stargazers_count", "—"),
        forks=repo.get("forks_count", "—"),
        watchers=repo.get("subscribers_count", "—"),
        commits_last_year=commits_last_year,
        prs_merged_total=counts.get("prs_merged_total", 0),
        issues_closed_total=counts.get("issues_closed_total", 0),
        last_week=last_week,
        last_30=last_30_days,
        prs_open_count=counts.get("prs_open", 0),
        issues_open_count=counts.get("issues_open", 0),
        latest_version=html.escape(latest_release.get("name") or latest_release.get("tag_name") or "—") if latest_release else "—",
        latest_release_url=html.escape(latest_release.get("html_url", f"https://github.com/{REPO}/releases")) if latest_release else f"https://github.com/{REPO}/releases",
        last_commit_when=relative_time(last_commit_dt),
        commits_html=commits_html,
        releases_html=releases_html,
        prs_open_html=prs_open_html,
        prs_merged_html=prs_merged_html,
        milestones_html=milestones_html,
        contributors_html=contributors_html,
        workflows_html=workflows_html,
        topics_html=topics_html,
        chart_data=chart_data,
    )


# Template lives below the function so render() can use .format on it cleanly.
# Use double braces to escape literal braces in CSS/JS.
TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hydra development tracker</title>
<meta name="description" content="Track the development journey of Hydra Head, a fast scalable Layer 2 protocol for Cardano.">
<meta property="og:title" content="Hydra development tracker">
<meta property="og:description" content="Live activity dashboard for the Cardano Hydra Head Layer 2 protocol.">
<meta property="og:type" content="website">
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.5.0/dist/chart.umd.js" integrity="sha384-iU8HYtnGQ8Cy4zl7gbNMOhsDTTKX02BTXptVP/vqAWIaTfM7isw76iyZCsjL2eVi" crossorigin="anonymous"></script>
<style>
:root {{
  color-scheme: light;
  --infrared: #E52321;
  --dawn: #EC641D;
  --black: #000000;
  --ink: #111111;
  --ink-2: #2a2a2a;
  --muted: #6b6b6b;
  --line: #e8e6e1;
  --bg: #fafaf7;
  --surface: #ffffff;
  --surface-2: #f3f1ec;
  --accent: var(--infrared);
  --accent-2: var(--dawn);
  --success: #2f8f3f;
  --failure: #c92a2a;
  --radius: 14px;
  --shadow: 0 2px 14px rgba(0,0,0,0.04);
  --shadow-hover: 0 6px 24px rgba(0,0,0,0.08);
}}
* {{ box-sizing: border-box; }}
html {{ background: var(--bg); }}
body {{ margin: 0; padding: 0; color: var(--ink); font-family: 'Barlow', system-ui, -apple-system, 'Segoe UI', 'Helvetica Neue', Arial, sans-serif; font-size: 16px; line-height: 1.5; -webkit-font-smoothing: antialiased; }}
a {{ color: inherit; text-decoration: none; }}
a:hover {{ color: var(--accent); }}
img {{ max-width: 100%; }}
.container {{ max-width: 1200px; margin: 0 auto; padding: 0 28px; }}
.mono {{ font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; }}

.topbar {{ display: flex; align-items: center; justify-content: space-between; padding: 18px 28px; border-bottom: 1px solid var(--line); background: var(--surface); position: sticky; top: 0; z-index: 10; }}
.brand {{ display: flex; align-items: center; gap: 12px; font-weight: 700; font-size: 14px; letter-spacing: 0.04em; text-transform: uppercase; }}
.brand-logo {{ width: 32px; height: 32px; background: var(--accent); border-radius: 6px; display: grid; place-items: center; color: white; font-weight: 800; font-size: 14px; }}
.refresh {{ font-size: 12px; color: var(--muted); display: flex; align-items: center; gap: 8px; }}
.refresh .pulse {{ width: 8px; height: 8px; border-radius: 50%; background: var(--success); animation: pulse 2.4s infinite; }}
@keyframes pulse {{ 0% {{ box-shadow: 0 0 0 0 rgba(47,143,63,0.5); }} 70% {{ box-shadow: 0 0 0 12px rgba(47,143,63,0); }} 100% {{ box-shadow: 0 0 0 0 rgba(47,143,63,0); }} }}

.hero {{ padding: 80px 0 56px; border-bottom: 1px solid var(--line); background: linear-gradient(180deg, var(--surface) 0%, var(--bg) 100%); position: relative; overflow: hidden; }}
.hero::before {{ content: ""; position: absolute; right: -120px; top: -80px; width: 420px; height: 420px; background: radial-gradient(circle, rgba(229,35,33,0.08) 0%, transparent 70%); pointer-events: none; }}
.hero-eyebrow {{ font-size: 12px; font-weight: 600; letter-spacing: 0.18em; text-transform: uppercase; color: var(--accent); margin-bottom: 16px; }}
.hero h1 {{ font-size: clamp(40px, 5.5vw, 64px); font-weight: 800; line-height: 1.05; margin: 0 0 20px; letter-spacing: -0.02em; }}
.hero h1 .underline {{ position: relative; display: inline-block; }}
.hero h1 .underline::after {{ content: ""; position: absolute; left: 0; right: 0; bottom: 4px; height: 8px; background: var(--accent); opacity: 0.18; z-index: -1; }}
.hero p.tagline {{ font-size: 19px; color: var(--ink-2); max-width: 680px; margin: 0 0 40px; }}
.hero-stats {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 24px; margin-top: 48px; }}
.hero-stat {{ background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); padding: 28px; box-shadow: var(--shadow); }}
.hero-stat .num {{ font-size: 44px; font-weight: 800; line-height: 1; color: var(--ink); letter-spacing: -0.02em; }}
.hero-stat .num .accent {{ color: var(--accent); }}
.hero-stat .label {{ margin-top: 12px; font-size: 14px; color: var(--muted); }}

section {{ padding: 72px 0; border-bottom: 1px solid var(--line); }}
section h2 {{ font-size: 36px; font-weight: 800; margin: 0 0 8px; letter-spacing: -0.01em; }}
section h2 .accent {{ color: var(--accent); }}
section p.lede {{ font-size: 16px; color: var(--muted); margin: 0 0 36px; max-width: 640px; }}

.split {{ display: grid; grid-template-columns: 1.4fr 1fr; gap: 36px; }}
@media (max-width: 880px) {{ .split {{ grid-template-columns: 1fr; }} }}

.card {{ background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); padding: 24px; box-shadow: var(--shadow); }}
.card h3 {{ margin: 0 0 16px; font-size: 18px; font-weight: 700; display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }}
.card h3 .count {{ font-size: 13px; font-weight: 600; color: var(--muted); background: var(--surface-2); padding: 4px 10px; border-radius: 999px; }}
.card .view-all {{ display: inline-block; margin-top: 16px; font-size: 13px; font-weight: 600; color: var(--accent); }}

.activity-row, .pr-row, .release-card, .milestone-row {{ display: flex; gap: 12px; padding: 14px 0; border-bottom: 1px solid var(--line); transition: transform 0.12s ease; }}
.activity-row:last-child, .pr-row:last-child, .release-card:last-child, .milestone-row:last-child {{ border-bottom: none; }}
.activity-row:hover, .pr-row:hover, .release-card:hover, .milestone-row:hover {{ transform: translateX(2px); }}
.avatar {{ width: 32px; height: 32px; border-radius: 50%; flex-shrink: 0; background: var(--surface-2); }}
.activity-body {{ flex: 1; min-width: 0; }}
.activity-title {{ font-weight: 500; font-size: 14px; line-height: 1.4; color: var(--ink); margin-bottom: 4px; word-break: break-word; }}
.activity-meta {{ font-size: 12px; color: var(--muted); }}
.activity-meta .author {{ font-weight: 600; }}
.dot {{ margin: 0 6px; opacity: 0.5; }}

.pr-row {{ display: block; padding: 16px 0; }}
.pr-title {{ display: flex; align-items: baseline; flex-wrap: wrap; gap: 8px; margin-bottom: 6px; }}
.pr-number {{ font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; font-size: 13px; color: var(--muted); }}
.pr-name {{ font-weight: 600; font-size: 15px; color: var(--ink); }}
.pr-desc {{ font-size: 13px; color: var(--ink-2); line-height: 1.45; margin-bottom: 6px; }}
.pr-desc-empty {{ color: var(--muted); font-style: italic; }}
.pr-meta {{ font-size: 12px; color: var(--muted); }}
.pr-label {{ display: inline-block; font-size: 11px; padding: 2px 8px; border-radius: 999px; margin-left: 4px; font-weight: 600; }}

.release-card {{ display: block; padding: 18px 0; }}
.release-head {{ display: flex; align-items: center; gap: 10px; margin-bottom: 6px; flex-wrap: wrap; }}
.release-version {{ font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; font-weight: 600; font-size: 18px; color: var(--ink); }}
.release-date {{ margin-left: auto; font-size: 12px; color: var(--muted); }}
.release-notes {{ font-size: 14px; color: var(--ink-2); margin-bottom: 6px; line-height: 1.5; }}
.release-author {{ font-size: 12px; color: var(--muted); }}

.milestone-row {{ display: block; padding: 14px 0; }}
.milestone-head {{ display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 8px; gap: 10px; }}
.milestone-title {{ font-weight: 600; font-size: 15px; }}
.milestone-pct {{ font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; font-weight: 600; font-size: 13px; color: var(--accent); }}
.milestone-bar {{ background: var(--surface-2); height: 6px; border-radius: 3px; overflow: hidden; margin-bottom: 6px; }}
.milestone-fill {{ background: linear-gradient(90deg, var(--accent), var(--accent-2)); height: 100%; }}
.milestone-meta {{ font-size: 12px; color: var(--muted); }}

.badge {{ display: inline-block; font-size: 10px; font-weight: 700; padding: 3px 8px; border-radius: 999px; text-transform: uppercase; letter-spacing: 0.04em; }}
.badge-latest {{ background: var(--accent); color: white; }}
.badge-prerelease {{ background: var(--dawn); color: white; }}
.badge-draft {{ background: var(--surface-2); color: var(--muted); border: 1px solid var(--line); }}

.activity-strip {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin-bottom: 36px; }}
@media (max-width: 700px) {{ .activity-strip {{ grid-template-columns: repeat(2, 1fr); }} }}
.strip-stat {{ background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); padding: 20px; }}
.strip-stat .num {{ font-size: 28px; font-weight: 800; color: var(--ink); letter-spacing: -0.01em; }}
.strip-stat .label {{ font-size: 12px; color: var(--muted); margin-top: 4px; text-transform: uppercase; letter-spacing: 0.06em; font-weight: 600; }}

.chart-card {{ background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); padding: 28px; box-shadow: var(--shadow); }}
.chart-wrapper {{ position: relative; height: 320px; }}

.contrib-grid {{ display: flex; flex-wrap: wrap; gap: 8px; }}
.contrib-chip img {{ width: 40px; height: 40px; border-radius: 50%; border: 2px solid var(--surface); transition: transform 0.15s ease; }}
.contrib-chip:hover img {{ transform: scale(1.1); }}

.topic {{ display: inline-block; font-size: 12px; padding: 4px 10px; border-radius: 999px; background: rgba(229,35,33,0.08); color: var(--accent); font-weight: 600; margin-right: 6px; margin-bottom: 6px; }}

.glance-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 16px; padding: 8px 0; }}
.glance-stat {{ text-align: center; padding: 16px 8px; background: var(--surface-2); border-radius: 10px; }}
.glance-num {{ font-size: 24px; font-weight: 800; color: var(--ink); }}
.glance-label {{ font-size: 11px; color: var(--muted); margin-top: 4px; text-transform: uppercase; letter-spacing: 0.06em; font-weight: 600; }}

.wf-grid {{ display: flex; flex-wrap: wrap; gap: 8px; }}
.wf-pill {{ display: inline-flex; align-items: center; gap: 8px; padding: 8px 14px; border-radius: 999px; font-size: 13px; font-weight: 600; border: 1px solid var(--line); background: var(--surface-2); }}
.wf-pill .wf-status {{ font-size: 11px; padding: 2px 8px; border-radius: 999px; text-transform: uppercase; letter-spacing: 0.04em; }}
.wf-success .wf-status {{ background: var(--success); color: white; }}
.wf-failure .wf-status {{ background: var(--failure); color: white; }}
.wf-progress .wf-status {{ background: var(--dawn); color: white; }}
.wf-cancelled .wf-status {{ background: var(--muted); color: white; }}
.wf-unknown .wf-status {{ background: var(--surface); color: var(--muted); border: 1px solid var(--line); }}

.discover {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 24px; }}
@media (max-width: 880px) {{ .discover {{ grid-template-columns: 1fr; }} }}
.discover-card {{ background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); padding: 28px; transition: all 0.15s ease; }}
.discover-card:hover {{ box-shadow: var(--shadow-hover); transform: translateY(-2px); }}
.discover-card h3 {{ margin: 0 0 12px; font-size: 18px; font-weight: 700; }}
.discover-card p {{ font-size: 14px; color: var(--muted); margin: 0 0 16px; line-height: 1.5; }}
.link-list {{ list-style: none; padding: 0; margin: 0; }}
.link-list li {{ margin-bottom: 8px; }}
.link-list a {{ font-size: 14px; font-weight: 500; color: var(--ink); border-bottom: 1px solid var(--line); padding-bottom: 2px; transition: all 0.15s ease; }}
.link-list a:hover {{ color: var(--accent); border-color: var(--accent); }}

footer {{ padding: 56px 0 40px; text-align: center; }}
footer p {{ font-size: 13px; color: var(--muted); margin: 4px 0; }}
footer a {{ color: var(--accent); font-weight: 600; }}
.empty {{ font-size: 14px; color: var(--muted); padding: 16px 0; }}

.quote {{ background: var(--ink); color: white; padding: 64px 0; text-align: center; }}
.quote p {{ font-size: clamp(22px, 3vw, 32px); font-weight: 600; line-height: 1.3; max-width: 880px; margin: 0 auto; letter-spacing: -0.01em; }}
.quote .attribution {{ font-size: 12px; color: rgba(255,255,255,0.5); margin-top: 20px; text-transform: uppercase; letter-spacing: 0.16em; }}
</style>
</head>
<body>

<div class="topbar">
  <div class="brand">
    <div class="brand-logo">H</div>
    <span>Hydra development tracker</span>
  </div>
  <div class="refresh"><span class="pulse"></span> Updated {refresh_human}</div>
</div>

<header class="hero">
  <div class="container">
    <div class="hero-eyebrow">Open source • Cardano scaling</div>
    <h1>Track Hydra,<br/>built in the <span class="underline">open</span>.</h1>
    <p class="tagline">{description}</p>
    <div class="hero-stats">
      <div class="hero-stat">
        <div class="num"><span class="accent">{commits_last_year}</span></div>
        <div class="label">commits in the past 12 months</div>
      </div>
      <div class="hero-stat">
        <div class="num">{prs_merged_total}</div>
        <div class="label">pull requests merged all-time</div>
      </div>
      <div class="hero-stat">
        <div class="num">{issues_closed_total}</div>
        <div class="label">issues closed all-time</div>
      </div>
    </div>
  </div>
</header>

<section>
  <div class="container">
    <h2>Around the world, around the clock<span class="accent">_</span></h2>
    <p class="lede">A global development network pushing Hydra forward, with the core repository evolving every week.</p>

    <div class="activity-strip">
      <div class="strip-stat"><div class="num">{last_week}</div><div class="label">commits last 7 days</div></div>
      <div class="strip-stat"><div class="num">{last_30}</div><div class="label">commits last 30 days</div></div>
      <div class="strip-stat"><div class="num">{prs_open_count}</div><div class="label">open pull requests</div></div>
      <div class="strip-stat"><div class="num">{issues_open_count}</div><div class="label">open issues</div></div>
    </div>

    <div class="chart-card">
      <h3 style="margin:0 0 16px; font-size:18px; font-weight:700;">Commit activity, last 12 weeks</h3>
      <div class="chart-wrapper"><canvas id="commitChart"></canvas></div>
    </div>
  </div>
</section>

<section>
  <div class="container">
    <h2>What is happening right now<span class="accent">_</span></h2>
    <p class="lede">Latest commits to <span class="mono">master</span> and pull requests waiting on review.</p>

    <div class="split">
      <div class="card">
        <h3>Recent commits <span class="count">last commit {last_commit_when}</span></h3>
        {commits_html}
        <a class="view-all" href="https://github.com/{repo}/commits/master" target="_blank" rel="noopener">View all commits →</a>
      </div>

      <div class="card">
        <h3>Open pull requests <span class="count">{prs_open_count} open</span></h3>
        {prs_open_html}
        <a class="view-all" href="https://github.com/{repo}/pulls" target="_blank" rel="noopener">View all PRs →</a>
      </div>
    </div>
  </div>
</section>

<section>
  <div class="container">
    <h2>Releases & milestones<span class="accent">_</span></h2>
    <p class="lede">Latest released versions of Hydra and open milestones being tracked on GitHub.</p>

    <div class="split">
      <div class="card">
        <h3>Latest releases <span class="count">latest <a href="{latest_release_url}" target="_blank" rel="noopener" class="mono">{latest_version}</a></span></h3>
        {releases_html}
        <a class="view-all" href="https://github.com/{repo}/releases" target="_blank" rel="noopener">View all releases →</a>
      </div>

      <div class="card">
        <h3>Open milestones</h3>
        {milestones_html}
        <a class="view-all" href="https://github.com/{repo}/milestones" target="_blank" rel="noopener">View all milestones →</a>
      </div>
    </div>
  </div>
</section>

<section>
  <div class="container">
    <h2>CI status<span class="accent">_</span></h2>
    <p class="lede">Latest GitHub Actions runs on <span class="mono">master</span>.</p>
    <div class="card">
      <div class="wf-grid">{workflows_html}</div>
      <a class="view-all" href="https://github.com/{repo}/actions" target="_blank" rel="noopener">View all workflows →</a>
    </div>
  </div>
</section>

<section>
  <div class="container">
    <h2>Recently merged<span class="accent">_</span></h2>
    <p class="lede">Pull requests that landed on <span class="mono">master</span> recently.</p>
    <div class="card">
      {prs_merged_html}
      <a class="view-all" href="https://github.com/{repo}/pulls?q=is%3Apr+is%3Amerged+sort%3Aupdated-desc" target="_blank" rel="noopener">View all merged PRs →</a>
    </div>
  </div>
</section>

<section>
  <div class="container">
    <h2>Repo at a glance<span class="accent">_</span></h2>
    <p class="lede">Stars, forks, watchers, and topics.</p>
    <div class="card">
      <div class="glance-grid">
        <div class="glance-stat"><div class="glance-num">{stars}</div><div class="glance-label">stars</div></div>
        <div class="glance-stat"><div class="glance-num">{forks}</div><div class="glance-label">forks</div></div>
        <div class="glance-stat"><div class="glance-num">{watchers}</div><div class="glance-label">watchers</div></div>
      </div>
      <div style="margin-top:16px;">
        <div style="font-size:12px; text-transform:uppercase; letter-spacing:0.06em; color:var(--muted); font-weight:600; margin-bottom:8px;">Topics</div>
        <div>{topics_html}</div>
      </div>
    </div>
  </div>
</section>

<section>
  <div class="container">
    <h2>People building Hydra<span class="accent">_</span></h2>
    <p class="lede">Top contributors to the repository.</p>
    <div class="card">
      <div class="contrib-grid">{contributors_html}</div>
      <a class="view-all" href="https://github.com/{repo}/graphs/contributors" target="_blank" rel="noopener">View full contributor graph →</a>
    </div>
  </div>
</section>

<div class="quote">
  <div class="container">
    <p>Taking open source beyond the repository. The Hydra development tracker brings transparency and insight to the protocol's evolution.</p>
    <div class="attribution">Cardano scaling • Public dashboard</div>
  </div>
</div>

<section>
  <div class="container">
    <h2>Discover Hydra<span class="accent">_</span></h2>
    <p class="lede">Documentation, repositories, and resources for the Hydra Head protocol.</p>

    <div class="discover">
      <div class="discover-card">
        <h3>Documentation</h3>
        <p>Learn how Hydra Head works, run a node, and integrate with Cardano.</p>
        <ul class="link-list">
          <li><a href="https://hydra.family/" target="_blank" rel="noopener">Hydra family website</a></li>
          <li><a href="https://hydra.family/head-protocol/docs/" target="_blank" rel="noopener">Hydra Head documentation</a></li>
          <li><a href="https://hydra.family/head-protocol/api-reference/" target="_blank" rel="noopener">API reference</a></li>
          <li><a href="https://hydra.family/head-protocol/monthly/" target="_blank" rel="noopener">Monthly reports</a></li>
        </ul>
      </div>

      <div class="discover-card">
        <h3>Repositories</h3>
        <p>The source code and supporting projects.</p>
        <ul class="link-list">
          <li><a href="https://github.com/{repo}" target="_blank" rel="noopener">{repo}</a></li>
          <li><a href="https://github.com/cardano-scaling" target="_blank" rel="noopener">cardano-scaling org</a></li>
          <li><a href="https://github.com/{repo}/discussions" target="_blank" rel="noopener">Discussions</a></li>
          <li><a href="https://github.com/{repo}/wiki" target="_blank" rel="noopener">Wiki</a></li>
        </ul>
      </div>

      <div class="discover-card">
        <h3>Community</h3>
        <p>Join the conversation.</p>
        <ul class="link-list">
          <li><a href="https://discord.gg/Qq5vNTg9PT" target="_blank" rel="noopener">Cardano Hydra Discord</a></li>
          <li><a href="https://github.com/{repo}/discussions" target="_blank" rel="noopener">GitHub Discussions</a></li>
          <li><a href="https://x.com/inputoutputHK" target="_blank" rel="noopener">@inputoutputHK on X</a></li>
        </ul>
      </div>
    </div>
  </div>
</section>

<footer>
  <div class="container">
    <p>Last updated {refresh_human}. Data fetched from the public GitHub API.</p>
    <p>Source code on <a href="https://github.com/cardano-scaling/hydra-tracker" target="_blank" rel="noopener">cardano-scaling/hydra-tracker</a>.</p>
  </div>
</footer>

<script>
const data = {chart_data};
const ctx = document.getElementById('commitChart');
if (ctx && window.Chart) {{
  new Chart(ctx, {{
    type: 'bar',
    data: {{
      labels: data.labels,
      datasets: [{{
        label: 'Commits',
        data: data.values,
        backgroundColor: 'rgba(229, 35, 33, 0.85)',
        borderRadius: 6,
        barThickness: 'flex',
        maxBarThickness: 48,
      }}],
    }},
    options: {{
      responsive: true,
      maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: false }},
        tooltip: {{ backgroundColor: '#111', titleFont: {{family: 'Barlow, sans-serif', weight: '600'}}, bodyFont: {{family: 'Barlow, sans-serif'}}, padding: 12 }},
      }},
      scales: {{
        x: {{ grid: {{ display: false }}, ticks: {{ color: '#6b6b6b', font: {{family: 'Barlow, sans-serif', size: 11}} }} }},
        y: {{ beginAtZero: true, grid: {{ color: 'rgba(0,0,0,0.04)' }}, ticks: {{ color: '#6b6b6b', font: {{family: 'Barlow, sans-serif', size: 11}}, precision: 0 }} }},
      }},
    }},
  }});
}}
</script>

</body>
</html>
"""


# ---------- Main ---------- #

def main():
    print(f"Building Hydra tracker for {REPO}")
    print(f"Auth: {'token' if TOKEN else 'anonymous'}")
    s = make_session()

    repo = fetch_repo(s)
    if not repo:
        print(f"FATAL: could not fetch repo metadata for {REPO}", file=sys.stderr)
        sys.exit(1)

    print("Fetching open PRs...")
    prs_open = fetch_open_prs(s, limit=20)
    print(f"  {len(prs_open)} open")

    print("Fetching merged PRs...")
    prs_merged = fetch_merged_prs(s, limit=12)
    print(f"  {len(prs_merged)} merged")

    print("Fetching commits, releases, milestones, contributors, participation, runs, counts...")
    commits = fetch_recent_commits(s, limit=20)
    releases = fetch_releases(s, limit=10)
    milestones = fetch_milestones(s, limit=10)
    contributors = fetch_contributors(s, limit=24)
    participation = fetch_participation(s)
    runs = fetch_workflow_runs(s, "master", limit=20)
    workflows = workflow_summary(runs)
    counts = fetch_counts(s)

    print(f"\nSummary:")
    print(f"  commits: {len(commits)} (last 12-week sum: {sum(participation[-12:]) if participation else 0})")
    print(f"  releases: {len(releases)}")
    print(f"  milestones: {len(milestones)}")
    print(f"  contributors: {len(contributors)}")
    print(f"  workflows: {len(workflows or [])}")
    print(f"  counts: {counts}")

    html_out = render(repo, prs_open, prs_merged, commits, releases, milestones,
                      contributors, participation, counts, workflows)

    out_path = SITE_DIR / "index.html"
    out_path.write_text(html_out, encoding="utf-8")
    print(f"\nWrote {out_path} ({out_path.stat().st_size:,} bytes)")

    if SITE_DOMAIN:
        cname_path = SITE_DIR / "CNAME"
        cname_path.write_text(SITE_DOMAIN.strip() + "\n", encoding="utf-8")
        print(f"Wrote {cname_path} (domain: {SITE_DOMAIN})")

    # 404 page that mirrors the homepage on unknown paths
    (SITE_DIR / "404.html").write_text(
        "<!doctype html><meta charset=utf-8><meta http-equiv=refresh content='0; url=/'>"
        "<title>Hydra tracker, redirecting</title><p>Redirecting to <a href='/'>the tracker</a>.</p>",
        encoding="utf-8",
    )

    print("\nDone.")


if __name__ == "__main__":
    main()
