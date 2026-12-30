#!/usr/bin/env python3
"""Harvest submission issues -> site/state.json.

Joins: submission issues (this repo) x students.csv x plan.yaml.
Submission issue body format is fixed by the issue forms (GitHub embeds form
answers into the body as):

    ### <label>

    <value>

Round-trip contract with gen_forms.py:
  * "Milestone" / "Achievement" value is "<id> — <title>"; split on the FIRST
    " — " only (ids never contain em-dashes, titles may).
  * "Fork PR link" value is the URL as pasted by the student.

state.json shape:
  { "generated": iso8601, "students": [...], "nodes": [...], "submissions": [...] }

Each submission carries: student handle, node id, state
  (accepted | changes-requested | open), issue/PR numbers+urls, timestamps.
State precedence: explicit decision label (✅ accepted / 🔴 changes-requested)
> latest teacher PR review (CHANGES_REQUESTED, or COMMENTED containing
`suggestion` blocks) > open. The review-derived state is recorded with
state_source="teacher-review" for transparency.

A `changes-requested` decision whose linked PR head commit postdates the
decision (latest redo-label application, or the teacher review that derived it)
is stale: new commits arrived, so the milestone is reported as `open` (under
review) with `stale_changes_requested: true`.

Also emits a derived per-(student,node) status map for the grid.
"""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import yaml

REPO = os.environ.get("GITHUB_REPOSITORY", "nsu-syspro/compiler-status")
LABEL_ACCEPTED = "✅ accepted"
LABEL_REDO = "🔴 changes-requested"
STATE_ORDER = {LABEL_ACCEPTED: "accepted", LABEL_REDO: "changes-requested"}

# Derive submission state from the teacher's PR reviews. Students' fork PRs
# don't grant the teacher write access, so "Request changes" reviews are often
# impossible there — the teacher's verdict is expressed as a regular review
# containing GitHub "suggest changes" blocks. The latest such review counts as
# changes-requested unless an explicit issue label overrides it.
TEACHER_REVIEWER = os.environ.get("TEACHER_REVIEWER", "liontiger23")

SECTION_RE = re.compile(r"^### (.+)$", re.MULTILINE)


def parse_form_body(body: str) -> dict:
    """Parse a form-rendered issue body into {label: value}.

    Values are the trimmed text between this '### label' and the next one,
    with '_' placeholder (empty answer) normalized to ''.
    """
    sections = {}
    headers = list(SECTION_RE.finditer(body))
    for i, h in enumerate(headers):
        start = h.end()
        end = headers[i + 1].start() if i + 1 < len(headers) else len(body)
        value = body[start:end].strip()
        if value == "_":  # GitHub forms render empty answers as "_"
            value = ""
        sections[h.group(1).strip()] = value
    return sections


def parse_pr_url(url: str):
    """'https://github.com/<owner>/<repo>/pull/<n>' -> (owner, repo, n) | None."""
    m = re.match(r"^https?://(?:www\.)?github\.com/([^/]+)/([^/]+)/pull/(\d+)/?$", url.strip())
    if not m:
        return None
    return m.group(1), m.group(2), int(m.group(3))


def pick_state(labels: list[str]) -> str:
    for lab, state in STATE_ORDER.items():
        if lab in labels:
            return state
    return "open"


def teacher_review_state(pr: dict | None, token: str | None
                         ) -> tuple[str, str | None, str | None]:
    """Latest teacher-authored review on a PR -> (derived state, raw state, at).

    Returns ("", None, None) when there is nothing to derive from.
    Mapping:
      CHANGES_REQUESTED                     -> changes-requested
      COMMENTED with ```suggestion blocks   -> changes-requested
      APPROVED / COMMENTED (no suggestions) -> nothing (label decides)
    """
    if pr is None or not token:
        return "", None, None
    import subprocess

    r = subprocess.run(
        ["gh", "api",
         f"repos/{pr['owner']}/{pr['repo']}/pulls/{pr['number']}/reviews",
         "--jq", f"[.[] | select(.user.login == \"{TEACHER_REVIEWER}\")] | last | {{state: .state, body: .body, at: .submitted_at}}"],
        capture_output=True, text=True,
        env={**os.environ, "GH_TOKEN": token},
    )
    if r.returncode != 0 or not r.stdout.strip():
        return "", None, None
    review = json.loads(r.stdout)
    if not review:
        return "", None, None
    state = review.get("state", "")
    at = review.get("at")
    if state == "CHANGES_REQUESTED":
        return "changes-requested", state, at
    if state == "COMMENTED" and "```suggestion" in (review.get("body") or ""):
        return "changes-requested", state, at
    return "", state, at


def _gh_api(token: str, path: str, jq: str):
    """Run `gh api <path> --jq <jq>`; return stripped stdout or None on error."""
    import subprocess
    r = subprocess.run(["gh", "api", path, "--jq", jq],
                       capture_output=True, text=True,
                       env={**os.environ, "GH_TOKEN": token})
    return r.stdout.strip() if r.returncode == 0 else None


def label_applied_at(token: str, repo: str, issue_number: int, label: str):
    """Latest ISO8601 time `label` was applied to the issue, or None.

    Reads the issue timeline so a *re-application* of the label (remove + re-add)
    refreshes the timestamp. Any API error returns None: harvesting then falls
    back to the label-only state."""
    import subprocess
    r = subprocess.run(
        ["gh", "api", "--paginate", "--slurp",
         f"repos/{repo}/issues/{issue_number}/timeline"],
        capture_output=True, text=True, env={**os.environ, "GH_TOKEN": token})
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        pages = json.loads(r.stdout)
    except json.JSONDecodeError:
        return None
    times = [e.get("created_at")
             for page in pages for e in page
             if e.get("event") == "labeled"
             and (e.get("label") or {}).get("name") == label]
    times = [t for t in times if t]
    return max(times) if times else None


def pr_head_committed_at(token: str, owner: str, repo: str, number: int):
    """Committer date (ISO8601) of the linked PR's head commit, or None."""
    sha = _gh_api(token, f"repos/{owner}/{repo}/pulls/{number}", ".head.sha // empty")
    if not sha:
        return None
    return _gh_api(token, f"repos/{owner}/{repo}/commits/{sha}",
                   ".commit.committer.date // empty")


def load_students(path: Path) -> dict:
    lines = path.read_text(encoding="utf-8").splitlines()
    header = lines[0].split(";")
    idx = {name: i for i, name in enumerate(header)}
    students = {}
    for line in lines[1:]:
        if not line.strip():
            continue
        f = line.split(";")
        handle = f[idx["GitHub handle"]].strip()
        students[handle.lower()] = {
            "name": f[idx["Student"]].strip(),
            "handle": handle,
            "fork": f[idx["Fork repo link"]].strip().rstrip("/"),
            "language": f[idx["Language"]].strip(),
            "group": f[idx["Group"]].strip(),
        }
    return students


def main() -> int:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    issues = []
    if token:
        # Called in CI: use the GitHub API via gh CLI if available, else REST via urllib.
        import subprocess

        r = subprocess.run(
            ["gh", "issue", "list", "-R", REPO, "--state", "all", "--limit", "2000",
             "--json", "number,title,body,author,labels,createdAt,updatedAt,url,state"],
            capture_output=True, text=True,
            env={**os.environ, "GH_TOKEN": token},
        )
        if r.returncode != 0:
            print(r.stderr, file=sys.stderr)
            return 1
        issues = json.loads(r.stdout)
    else:
        # Local mode for development: read issues JSON from a file.
        src = os.environ.get("ISSUES_JSON")
        if not src:
            print("Set GITHUB_TOKEN (CI) or ISSUES_JSON=<path> (local dev)", file=sys.stderr)
            return 1
        issues = json.loads(Path(src).read_text(encoding="utf-8"))

    here = Path(__file__).resolve().parent
    plan = yaml.safe_load((here.parent / "plan.yaml").read_text(encoding="utf-8"))
    nodes = {n["id"]: n for n in plan["nodes"]}
    students = load_students(here.parent / "students.csv")

    submissions = []
    for issue in issues:
        body = issue.get("body") or ""
        if "###" not in body:  # not a form-rendered issue (e.g. manual) — skip
            continue
        fields = parse_form_body(body)
        milestone_raw = fields.get("Milestone") or fields.get("Achievement") or ""
        node_id = milestone_raw.split(" — ", 1)[0].strip()
        node = nodes.get(node_id)
        pr_raw = fields.get("Fork PR link", "")
        pr = parse_pr_url(pr_raw)
        author = (issue.get("author") or {}).get("login", "")

        problems = []
        if node is None:
            problems.append(f"unknown node id '{node_id}'")
        if pr is None:
            problems.append(f"cannot parse fork PR link '{pr_raw}'")
        student = students.get(author.lower())
        handle = author.lower()
        if student is None:
            problems.append(f"author '{author}' not in students.csv")
        elif pr is not None:
            fork_owner = urlparse(student["fork"]).path.strip("/").split("/")[0]
            if pr[0].lower() != fork_owner.lower():
                problems.append(f"PR owner '{pr[0]}' != fork owner '{fork_owner}'")

        labels = [l["name"] if isinstance(l, dict) else l for l in issue.get("labels", [])]
        label_state = pick_state(labels)
        derived, review_raw, review_at = ("", None, None)
        if label_state == "open":
            derived, review_raw, review_at = teacher_review_state(
                {"owner": pr[0], "repo": pr[1], "number": pr[2]} if pr else None,
                token,
            )

        # The red decision snapshots the reviewed head. If the student pushed new
        # commits to the PR afterwards, the decision is stale and the milestone
        # is really under review again -> surface it as `open` (yellow).
        decision = label_state if label_state != "open" else (derived or "open")
        label_at = head_at = None
        stale_redo = False
        if decision == "changes-requested" and token and pr is not None:
            head_at = pr_head_committed_at(token, *pr)
            if label_state == "changes-requested":
                decided_at = label_applied_at(token, REPO, issue["number"],
                                              LABEL_REDO)
                label_at = decided_at
            else:  # derived from the teacher's PR review
                decided_at = review_at
            if decided_at and head_at and head_at > decided_at:
                decision = "open"
                stale_redo = True

        submissions.append({
            "issue": issue["number"],
            "issue_url": issue["url"],
            "issue_title": issue["title"],
            "author": author,
            "student": student["name"] if student else None,
            "node": node_id,
            "node_valid": node is not None,
            "pr": {"owner": pr[0], "repo": pr[1], "number": pr[2],
                   "url": pr_raw} if pr else None,
            "state": decision,
            "state_source": "label" if label_state != "open" else
                            ("teacher-review" if derived else "default"),
            "teacher_review": review_raw,
            "labels": labels,
            "label_applied_at": label_at,
            "head_committed_at": head_at,
            "stale_changes_requested": stale_redo,
            "identity_ok": not problems,
            "problems": problems,
            "created_at": issue.get("createdAt"),
            "updated_at": issue.get("updatedAt"),
            "issue_state": issue.get("state"),
        })

    # Derive per-(student, node) grid status.
    # Best candidate per node wins: state rank first (accepted >
    # changes-requested > open); among equal ranks prefer an OPEN issue over a
    # closed one (closed + unaccepted = superseded submission, e.g. a student
    # closing #26 and resubmitting as #36), then the latest issue number.
    # gh issue list returns issues newest-first, so an explicit issue-number
    # tiebreak is required — relying on iteration order picks the oldest.
    rank = {"accepted": 2, "changes-requested": 1, "open": 0}
    grid = {handle: {} for handle in students}
    for s in submissions:
        handle = (s["author"] or "").lower()
        if handle not in grid or s["node"] not in nodes:
            continue
        # A closed issue without a decision label is a superseded/withdrawn
        # submission (student closed and resubmitted) — it must not represent
        # the node in the grid. Closed + accepted/changes-requested stays:
        # that's the normal "reviewed, labeled, closed" flow.
        if s["issue_state"] == "CLOSED" and s["state"] == "open":
            continue
        cand = {"state": s["state"], "issue": s["issue"],
                "pr_url": s["pr"]["url"] if s["pr"] else None,
                "via_review": s.get("state_source") == "teacher-review",
                "stale_changes_requested": s.get("stale_changes_requested", False),
                "_rank": (rank[s["state"]],
                          1 if s["issue_state"] == "OPEN" else 0,
                          s["issue"])}
        cur = grid[handle].get(s["node"])
        if cur is None or cand["_rank"] > cur["_rank"]:
            grid[handle][s["node"]] = cand
    for g in grid.values():
        for c in g.values():
            c.pop("_rank", None)

    # Cascade: accepting the most-advanced milestone of a submission chain
    # accepts all its `requires` ancestors too (students submit one issue per
    # PR, picking the most advanced node — prerequisites are approved with it).
    # changes-requested/open remain node-local: only accepted cascades.
    def ancestors(nid: str) -> set:
        out, stack = set(), [nid]
        while stack:
            cur = stack.pop()
            for r in nodes[cur]["requires"]:
                if r not in out:
                    out.add(r)
                    stack.append(r)
        return out

    for cells in grid.values():
        for nid, c in list(cells.items()):
            if c["state"] != "accepted":
                continue
            for anc in ancestors(nid):
                cur = cells.get(anc)
                # cascade fills empty cells and supersedes open submissions,
                # but never overwrites a direct accepted/changes-requested
                if cur is None or cur["state"] == "open":
                    cells[anc] = {"state": "accepted", "issue": c["issue"],
                                  "pr_url": c["pr_url"], "via": nid,
                                  "via_review": c.get("via_review", False)}

    state = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "repo": REPO,
        "nodes": [{"id": nid, "title": n["title"], "kind": n["kind"],
                   "requires": n["requires"], "points": n["points"]}
                  for nid, n in nodes.items()],
        "students": sorted(students.values(), key=lambda s: (s["group"], s["name"])),
        "submissions": sorted(submissions, key=lambda s: (s["node"], s["author"], s["issue"])),
        "grid": {h: {nid: v for nid, v in g.items()} for h, g in grid.items()},
    }

    out = here.parent / "site" / "state.json"
    out.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"state.json: {len(submissions)} submissions, {len(students)} students, "
          f"{len(nodes)} nodes -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
