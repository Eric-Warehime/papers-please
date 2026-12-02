"""Review feedback on the current branch's GitHub PR.

`pr-watch` polls the PR and prints one line whenever new feedback arrives: an unresolved review thread
comment, a review with a body, a PR comment, or a failed check on the head commit. The harness turns
the line into a prompt. `pr-feedback` prints the feedback not yet shown and marks it shown.
Feedback is keyed by id plus a hash of its text, so an edited comment counts as new, in a per-PR ledger.
"""

import hashlib
import json
import os
import sys
import time

from .checks import SCRATCH
from .proc import run

_INTERVAL = 60
_TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}
# Review bots whose threads and reviews count as feedback. Their PR comments are left out: those are
# mostly summaries and walkthroughs, not requests.
_REVIEW_BOTS = {
    "copilot-pull-request-reviewer",
    "chatgpt-codex-connector",
    "gemini-code-assist",
    "coderabbitai",
    "claude",
    "greptile-apps",
    "devin-ai-integration",
}
_FAILED = {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ERROR"}
_QUERY = """
query($owner: String!, $name: String!, $n: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $n) {
      state headRefOid
      reviewThreads(first: 100) { nodes { isResolved path line
        comments(first: 50) { nodes { id body url authorAssociation author { login __typename } } } } }
      reviews(last: 50) { nodes { id state body url authorAssociation author { login __typename } } }
      comments(last: 50) { nodes { id body url authorAssociation author { login __typename } } }
      commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100) { nodes {
        __typename
        ... on CheckRun { name conclusion detailsUrl }
        ... on StatusContext { context state targetUrl } } } } } } }
    }
  }
}
"""


def _gh(cwd, *args):
    """gh's parsed JSON output, or None if it fails."""
    p = run(["gh", *args], cwd)
    return None if p.returncode else json.loads(p.stdout)


def _trusted(node, bots_ok):
    author = node.get("author") or {}
    if author.get("__typename") == "Bot":
        return bots_ok and author.get("login") in _REVIEW_BOTS
    return node.get("authorAssociation") in _TRUSTED


def _comment(node, kind, where=""):
    return {
        "key": node["id"],
        "kind": kind,
        "author": (node.get("author") or {}).get("login", "ghost"),
        "where": where,
        "body": node["body"].strip(),
        "url": node["url"],
    }


def _items(pr):
    """The open feedback on a PR, from trusted authors."""
    items = []
    for t in pr["reviewThreads"]["nodes"]:
        if not t["isResolved"]:
            where = f"{t['path']}:{t['line']}" if t["line"] else t["path"]
            items += [
                _comment(c, "review thread", where)
                for c in t["comments"]["nodes"]
                if _trusted(c, True)
            ]
    items += [
        _comment(r, f"review ({r['state'].lower()})")
        for r in pr["reviews"]["nodes"]
        if r["body"].strip() and r["state"] != "APPROVED" and _trusted(r, True)
    ]
    items += [
        _comment(c, "PR comment") for c in pr["comments"]["nodes"] if _trusted(c, False)
    ]
    return items + _failed_checks(pr)


def _failed_checks(pr):
    """The failed checks on the PR's head commit, keyed by commit so a rerun that fails again on a new
    push is new."""
    commits = pr["commits"]["nodes"]
    rollup = commits[0]["commit"]["statusCheckRollup"] if commits else None
    return [
        {
            "key": f"check:{pr['headRefOid']}:{c.get('name') or c.get('context')}",
            "kind": "failed check",
            "author": "",
            "where": c.get("name") or c.get("context"),
            "body": "",
            "url": c.get("detailsUrl") or c.get("targetUrl") or "",
        }
        for c in (rollup["contexts"]["nodes"] if rollup else [])
        if (c.get("conclusion") or c.get("state")) in _FAILED
    ]


def _poll(cwd):
    """Records new feedback on the current branch's open PR as pending. Returns the PR's number, its
    feedback, the newly pending items and the ledger's path, or None without an open PR."""
    view = _gh(cwd, "pr", "view", "--json", "number,url,state")
    if not view or view["state"] != "OPEN":
        return None
    owner, name = view["url"].split("/")[3:5]
    n = view["number"]
    data = _gh(
        cwd, "api", "graphql", "-f", f"query={_QUERY}",
        "-F", f"owner={owner}", "-F", f"name={name}", "-F", f"n={n}",
    )  # fmt: skip
    if not data:
        return None
    items = _items(data["data"]["repository"]["pullRequest"])
    # Not CLAUDE_PLUGIN_DATA: Claude Code passes it to neither monitors nor the skill's Bash calls.
    SCRATCH.mkdir(parents=True, exist_ok=True)
    path = SCRATCH / f"pr-{owner}-{name}-{n}.json"
    ledger = (
        json.loads(path.read_text()) if path.exists() else {"seen": {}, "pending": {}}
    )
    new = []
    for i in items:
        h = hashlib.sha256(i["body"].encode()).hexdigest()
        if ledger["seen"].get(i["key"]) != h:
            ledger["seen"][i["key"]] = h
            ledger["pending"][i["key"]] = i
            new.append(i)
    _write(path, json.dumps(ledger))
    return n, items, new, path


def _write(path, text):
    # Replaced atomically, since another process may read or write it at the same time.
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(text)
    tmp.replace(path)


def _summary(items):
    counts = {}
    for i in items:
        counts[i["kind"].split(" (")[0]] = counts.get(i["kind"].split(" (")[0], 0) + 1
    return ", ".join(f"{c} {k}{'s' if c > 1 else ''}" for k, c in counts.items())


def record_cwd(session, cwd):
    """Records the session's working directory, called from its hooks, for _cwd."""
    SCRATCH.mkdir(parents=True, exist_ok=True)
    _write(SCRATCH / f"cwd-{session}", cwd)


def _cwd():
    """The working directory the session's hooks last recorded, or None before they record one. Claude
    Code starts monitors in the project root, which a session working in a git worktree has left.
    Outside Claude Code, this process's."""
    if not (session := os.environ.get("CLAUDE_CODE_SESSION_ID")):
        return os.getcwd()
    try:
        return (SCRATCH / f"cwd-{session}").read_text()
    except OSError:
        return None


def _watch():
    while True:
        if (cwd := _cwd()) and (polled := _poll(cwd)) and polled[2]:
            n, _, new, _ = polled
            print(
                f"PR #{n} has new feedback ({_summary(new)}). "
                "Use the papers-please:pr-feedback skill to address it.",
                flush=True,
            )
        time.sleep(_INTERVAL)


def _feedback(cwd):
    """Prints the pending feedback that is still open, and clears it."""
    if not (polled := _poll(cwd)):
        print("This branch has no open GitHub PR, or gh can't read it.")
        return
    n, items, _, path = polled
    ledger = json.loads(path.read_text())
    open_keys = {i["key"] for i in items}
    pending = [i for k, i in ledger["pending"].items() if k in open_keys]
    ledger["pending"] = {}
    _write(path, json.dumps(ledger))
    if not pending:
        print(f"PR #{n} has no new feedback.")
        return
    print(f"New feedback on PR #{n}:\n")
    for i in pending:
        who = f" from {i['author']}" if i["author"] else ""
        where = f" on {i['where']}" if i["where"] else ""
        print(
            f"## {i['kind']}{who}{where}\n{i['url']}\n\n{i['body']}\n".rstrip() + "\n"
        )


def main():
    _watch() if sys.argv[1] == "pr-watch" else _feedback(os.getcwd())
