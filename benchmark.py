#!/usr/bin/env python3
"""Benchmark mcp-slim against realistic, bloated GitHub API payloads.

The payloads mirror the exact shape of GitHub REST API v3 responses (users with
all their hypermedia ``*_url`` fields, full repository objects inside PR
``head``/``base``, reactions, labels, milestones, ...) and are generated
deterministically, so the numbers are reproducible.

Usage::

    python benchmark.py            # prints a Markdown table
    python benchmark.py --json     # machine-readable output

Token counts use mcp-slim's estimator (≈4 characters per token), the same one
used for the footer the proxy shows.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from mcp_slim.compressor import compress_payload, estimate_tokens  # noqa: E402

API = "https://api.github.com"
WEB = "https://github.com"
OWNER, REPO = "acme", "rocket"

_rng = random.Random(42)

_WORDS = (
    "fix crash when parsing config add retry logic for flaky network calls refactor auth "
    "middleware update docs improve error message support windows paths bump dependency "
    "race condition memory leak in worker pool timeout handling cli flag cache invalidation"
).split()


def _sentence(n: int) -> str:
    return " ".join(_rng.choice(_WORDS) for _ in range(n)).capitalize()


def _ts(day: int) -> str:
    return f"2026-{(day % 12) + 1:02d}-{(day % 27) + 1:02d}T{day % 24:02d}:{day % 60:02d}:00Z"


def user(login: str, uid: int) -> dict[str, Any]:
    u = f"{API}/users/{login}"
    return {
        "login": login,
        "id": uid,
        "node_id": f"MDQ6VXNlcj{uid:08d}",
        "avatar_url": f"https://avatars.githubusercontent.com/u/{uid}?v=4",
        "gravatar_id": "",
        "url": u,
        "html_url": f"{WEB}/{login}",
        "followers_url": f"{u}/followers",
        "following_url": f"{u}/following{{/other_user}}",
        "gists_url": f"{u}/gists{{/gist_id}}",
        "starred_url": f"{u}/starred{{/owner}}{{/repo}}",
        "subscriptions_url": f"{u}/subscriptions",
        "organizations_url": f"{u}/orgs",
        "repos_url": f"{u}/repos",
        "events_url": f"{u}/events{{/privacy}}",
        "received_events_url": f"{u}/received_events",
        "type": "User",
        "user_view_type": "public",
        "site_admin": False,
    }


USERS = [user(name, 1000 + i) for i, name in enumerate(["octocat", "hubot", "monalisa", "defunkt", "mojombo"])]


def label(name: str, color: str, lid: int) -> dict[str, Any]:
    return {
        "id": lid,
        "node_id": f"LA_kwDO{lid:08d}",
        "url": f"{API}/repos/{OWNER}/{REPO}/labels/{name}",
        "name": name,
        "color": color,
        "default": name == "bug",
        "description": "" if name != "bug" else "Something isn't working",
    }


LABELS = [label(n, c, 500 + i) for i, (n, c) in enumerate([("bug", "d73a4a"), ("enhancement", "a2eeef"), ("triage", "ededed")])]


def reactions(url: str) -> dict[str, Any]:
    counts = {k: _rng.choice([0, 0, 0, 1, 2]) for k in ("+1", "-1", "laugh", "hooray", "confused", "heart", "rocket", "eyes")}
    return {"url": url, "total_count": sum(counts.values()), **counts}


def milestone() -> dict[str, Any]:
    base = f"{API}/repos/{OWNER}/{REPO}/milestones/3"
    return {
        "url": base,
        "html_url": f"{WEB}/{OWNER}/{REPO}/milestone/3",
        "labels_url": f"{base}/labels",
        "id": 9001,
        "node_id": "MDk6TWlsZXN0b25lOTAwMQ==",
        "number": 3,
        "title": "v2.0",
        "description": "",
        "creator": USERS[0],
        "open_issues": 12,
        "closed_issues": 30,
        "state": "open",
        "created_at": _ts(1),
        "updated_at": _ts(2),
        "due_on": None,
        "closed_at": None,
    }


def issue(number: int, with_body: bool = True) -> dict[str, Any]:
    base = f"{API}/repos/{OWNER}/{REPO}/issues/{number}"
    author = _rng.choice(USERS)
    return {
        "url": base,
        "repository_url": f"{API}/repos/{OWNER}/{REPO}",
        "labels_url": f"{base}/labels{{/name}}",
        "comments_url": f"{base}/comments",
        "events_url": f"{base}/events",
        "html_url": f"{WEB}/{OWNER}/{REPO}/issues/{number}",
        "id": 2_000_000 + number,
        "node_id": f"I_kwDOAbc{number:06d}",
        "number": number,
        "title": _sentence(7),
        "user": author,
        "labels": _rng.sample(LABELS, _rng.randint(0, 2)),
        "state": "open",
        "locked": False,
        "assignee": None,
        "assignees": [],
        "milestone": milestone() if number % 3 == 0 else None,
        "comments": _rng.randint(0, 12),
        "created_at": _ts(number),
        "updated_at": _ts(number + 1),
        "closed_at": None,
        "author_association": "CONTRIBUTOR",
        "type": None,
        "active_lock_reason": None,
        "sub_issues_summary": {"total": 0, "completed": 0, "percent_completed": 0},
        "body": (_sentence(40) + "\n\n" + _sentence(30)) if with_body else None,
        "closed_by": None,
        "reactions": reactions(f"{base}/reactions"),
        "timeline_url": f"{base}/timeline",
        "performed_via_github_app": None,
        "state_reason": None,
    }


def repo() -> dict[str, Any]:
    base = f"{API}/repos/{OWNER}/{REPO}"
    templated = {
        "assignees_url": "/assignees{/user}",
        "blobs_url": "/git/blobs{/sha}",
        "branches_url": "/branches{/branch}",
        "collaborators_url": "/collaborators{/collaborator}",
        "comments_url": "/comments{/number}",
        "commits_url": "/commits{/sha}",
        "compare_url": "/compare/{base}...{head}",
        "contents_url": "/contents/{+path}",
        "git_commits_url": "/git/commits{/sha}",
        "git_refs_url": "/git/refs{/sha}",
        "git_tags_url": "/git/tags{/sha}",
        "issue_comment_url": "/issues/comments{/number}",
        "issue_events_url": "/issues/events{/number}",
        "issues_url": "/issues{/number}",
        "keys_url": "/keys{/key_id}",
        "labels_url": "/labels{/name}",
        "milestones_url": "/milestones{/number}",
        "notifications_url": "/notifications{?since,all,participating}",
        "pulls_url": "/pulls{/number}",
        "releases_url": "/releases{/id}",
        "statuses_url": "/statuses/{sha}",
        "trees_url": "/git/trees{/sha}",
        "archive_url": "/{archive_format}{/ref}",
    }
    plain = [
        "forks", "keys", "collaborators", "teams", "hooks", "events", "tags", "languages",
        "stargazers", "contributors", "subscribers", "subscription", "merges", "downloads", "deployments",
    ]
    data: dict[str, Any] = {
        "id": 123456789,
        "node_id": "R_kgDOHq1234",
        "name": REPO,
        "full_name": f"{OWNER}/{REPO}",
        "private": False,
        "owner": USERS[0],
        "html_url": f"{WEB}/{OWNER}/{REPO}",
        "description": "A fast, friendly rocket launcher.",
        "fork": False,
        "url": base,
        **{f"{name}_url": f"{base}/{name}" for name in plain},
        **{k: base + v for k, v in templated.items()},
        "created_at": _ts(3),
        "updated_at": _ts(4),
        "pushed_at": _ts(5),
        "git_url": f"git://github.com/{OWNER}/{REPO}.git",
        "ssh_url": f"git@github.com:{OWNER}/{REPO}.git",
        "clone_url": f"{WEB}/{OWNER}/{REPO}.git",
        "svn_url": f"{WEB}/{OWNER}/{REPO}",
        "homepage": "",
        "size": 20480,
        "stargazers_count": 4210,
        "watchers_count": 4210,
        "language": "Python",
        "has_issues": True,
        "has_projects": True,
        "has_downloads": True,
        "has_wiki": False,
        "has_pages": False,
        "has_discussions": True,
        "forks_count": 310,
        "mirror_url": None,
        "archived": False,
        "disabled": False,
        "open_issues_count": 87,
        "license": {
            "key": "mit",
            "name": "MIT License",
            "spdx_id": "MIT",
            "url": f"{API}/licenses/mit",
            "node_id": "MDc6TGljZW5zZTEz",
        },
        "allow_forking": True,
        "is_template": False,
        "web_commit_signoff_required": False,
        "topics": [],
        "visibility": "public",
        "forks": 310,
        "open_issues": 87,
        "watchers": 4210,
        "default_branch": "main",
    }
    return data


def pull_request(number: int) -> dict[str, Any]:
    base = f"{API}/repos/{OWNER}/{REPO}/pulls/{number}"
    issue_url = f"{API}/repos/{OWNER}/{REPO}/issues/{number}"
    author = _rng.choice(USERS)
    sha = f"{_rng.getrandbits(160):040x}"

    def ref(name: str) -> dict[str, Any]:
        return {"label": f"{OWNER}:{name}", "ref": name, "sha": sha, "user": USERS[0], "repo": repo()}

    return {
        "url": base,
        "id": 3_000_000 + number,
        "node_id": f"PR_kwDOAbc{number:06d}",
        "html_url": f"{WEB}/{OWNER}/{REPO}/pull/{number}",
        "diff_url": f"{WEB}/{OWNER}/{REPO}/pull/{number}.diff",
        "patch_url": f"{WEB}/{OWNER}/{REPO}/pull/{number}.patch",
        "issue_url": issue_url,
        "number": number,
        "state": "open",
        "locked": False,
        "title": _sentence(6),
        "user": author,
        "body": _sentence(50) + "\n\n## Test plan\n\n- [x] unit tests\n- [ ] manual",
        "created_at": _ts(number),
        "updated_at": _ts(number + 2),
        "closed_at": None,
        "merged_at": None,
        "merge_commit_sha": f"{_rng.getrandbits(160):040x}",
        "assignee": None,
        "assignees": [],
        "requested_reviewers": _rng.sample(USERS, 1),
        "requested_teams": [],
        "labels": _rng.sample(LABELS, 1),
        "milestone": None,
        "draft": False,
        "commits_url": f"{base}/commits",
        "review_comments_url": f"{base}/comments",
        "review_comment_url": f"{API}/repos/{OWNER}/{REPO}/pulls/comments{{/number}}",
        "comments_url": f"{issue_url}/comments",
        "statuses_url": f"{API}/repos/{OWNER}/{REPO}/statuses/{sha}",
        "head": ref(f"feature-{number}"),
        "base": ref("main"),
        "_links": {
            k: {"href": v}
            for k, v in {
                "self": base,
                "html": f"{WEB}/{OWNER}/{REPO}/pull/{number}",
                "issue": issue_url,
                "comments": f"{issue_url}/comments",
                "review_comments": f"{base}/comments",
                "review_comment": f"{API}/repos/{OWNER}/{REPO}/pulls/comments{{/number}}",
                "commits": f"{base}/commits",
                "statuses": f"{API}/repos/{OWNER}/{REPO}/statuses/{sha}",
            }.items()
        },
        "author_association": "MEMBER",
        "auto_merge": None,
        "active_lock_reason": None,
    }


def issue_comment(cid: int, issue_number: int) -> dict[str, Any]:
    base = f"{API}/repos/{OWNER}/{REPO}/issues/comments/{cid}"
    return {
        "url": base,
        "html_url": f"{WEB}/{OWNER}/{REPO}/issues/{issue_number}#issuecomment-{cid}",
        "issue_url": f"{API}/repos/{OWNER}/{REPO}/issues/{issue_number}",
        "id": cid,
        "node_id": f"IC_kwDOAbc{cid:08d}",
        "user": _rng.choice(USERS),
        "created_at": _ts(cid),
        "updated_at": _ts(cid),
        "author_association": "CONTRIBUTOR",
        "body": _sentence(25),
        "reactions": reactions(f"{base}/reactions"),
        "performed_via_github_app": None,
    }


def markdown_readme() -> str:
    sections = []
    for i in range(12):
        sections.append(f"## Section {i}   \n\n\n\n{_sentence(40)}   \n{_sentence(30)}\t\n\n\n")
        if i % 4 == 0:
            sections.append("```python\ndef launch():\n\n\n\n    return 'liftoff'   \n```\n\n\n")
    return "# Rocket\n\n\n\n" + "".join(sections) + "\n\n\n\n"


def pretty(data: Any) -> str:
    return json.dumps(data, indent=2)


def minified(data: Any) -> str:
    return json.dumps(data, separators=(",", ":"))


SCENARIOS: list[tuple[str, Callable[[], str]]] = [
    ("GitHub `list_issues` (30 issues)", lambda: pretty([issue(n) for n in range(1, 31)])),
    ("GitHub `get_issue` + 15 comments", lambda: pretty({"issue": issue(42), "comments": [issue_comment(9000 + i, 42) for i in range(15)]})),
    ("GitHub `get_pull_request`", lambda: pretty(pull_request(128))),
    ("GitHub `list_pull_requests` (20 PRs)", lambda: pretty([pull_request(n) for n in range(100, 120)])),
    ("GitHub `search_issues` (100 hits, capped at 50)", lambda: pretty({"total_count": 100, "incomplete_results": False, "items": [issue(n, with_body=False) for n in range(200, 300)]})),
    ("GitHub `list_issues`, already-minified JSON", lambda: minified([issue(n) for n in range(1, 31)])),
    ("Markdown README (plain text path)", markdown_readme),
]


def run() -> list[dict[str, Any]]:
    rows = []
    for name, build in SCENARIOS:
        raw = build()
        compressed, _ = compress_payload(raw, {})
        before, after = estimate_tokens(raw), estimate_tokens(compressed)
        rows.append({"payload": name, "original": before, "slim": after, "saved_pct": 100 * (before - after) / before})
    return rows


def to_markdown(rows: list[dict[str, Any]]) -> str:
    lines = [
        "| Payload | Original Tokens | mcp-slim Tokens | % Saved |",
        "|---|---:|---:|---:|",
    ]
    for r in rows:
        lines.append(f"| {r['payload']} | {r['original']:,} | {r['slim']:,} | {r['saved_pct']:.1f}% |")
    total_before = sum(r["original"] for r in rows)
    total_after = sum(r["slim"] for r in rows)
    lines.append(
        f"| **Total** | **{total_before:,}** | **{total_after:,}** | "
        f"**{100 * (total_before - total_after) / total_before:.1f}%** |"
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print JSON instead of a Markdown table")
    ns = parser.parse_args()
    rows = run()
    print(json.dumps(rows, indent=2) if ns.json else to_markdown(rows))


if __name__ == "__main__":
    main()
