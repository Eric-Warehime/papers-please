"""The review stage: a reviewer model judges the patch against what the session asked for, and a ledger per
repository records what the agent did about each finding, so later reviews don't raise again what it
declined. The ledger is stored outside the repo, so it never joins the patch."""

import hashlib
import json
import os
import re
import textwrap
import time
from pathlib import Path

from . import model
from .proc import git

_PROMPT = Path(__file__).resolve().parent.parent / "review-prompt.md"
_MAX_REVIEW_DIFF = 150_000
_MAX_CONVERSATION = 40_000
_MAX_MESSAGE = 6_000
_JSON = re.compile(r"```json\s*(.*?)```", re.DOTALL)
_DECLINED = (
    "Earlier reviews raised these on files in this patch, and the agent left the flagged code unchanged, "
    "replying as quoted (line numbers are from then). Don't raise the same concern again unless the patch "
    "makes it worse or the reply misunderstands it. The user's word in the conversation overrides the agent's."
)
_MAX_REASON = 1000
_MAX_SHOWN = 15


def _path(root):
    """The ledger of the repository at root, shared by its worktrees."""
    repo = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    state = os.environ.get("CLAUDE_PLUGIN_DATA") or (
        Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        / "papers-please"
    )
    key = hashlib.sha256((repo or str(root)).encode()).hexdigest()[:12]
    return Path(state) / "reviews" / f"{key}.jsonl"


def _source(root, rel):
    try:
        return (Path(root) / rel).read_text(errors="replace").splitlines()
    except OSError:
        return []


def _pending(root, finding):
    """The finding with the source lines it flags, by which _resolve tells whether the agent changed them."""
    lines = _source(root, finding["file"])[finding["line"] - 1 : finding["end"]]
    return finding | {"snippet": "\n".join(lines)}


def _at(root, d):
    """The lines that dismissed finding d's snippet spans in its file now, or an empty range if it is gone."""
    text = "\n".join(_source(root, d["file"]))
    if not d["snippet"].strip() or (i := text.find(d["snippet"])) < 0:
        return range(0)
    start = text.count("\n", 0, i) + 1
    return range(start, start + d["snippet"].count("\n") + 1)


def _resolve(root, findings, reply):
    """Records each pending finding as addressed if its flagged lines have changed since the review, else
    as dismissed with the agent's reply as the reason. Returns the dismissed findings."""
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    dismissed = [f for f in findings if _at(root, f)]
    with path.open("a") as out:
        for f in findings:
            kept = f in dismissed
            record = {k: v for k, v in f.items() if k != "snippet"} | {
                "outcome": "dismissed" if kept else "addressed",
                "reason": reply[:_MAX_REASON] if kept else "",
                "at": int(time.time()),
            }
            out.write(json.dumps(record) + "\n")
    return dismissed


def _dismissed(root, files):
    """The most recent findings in any of files that the agent dismissed."""
    try:
        records = map(json.loads, _path(root).read_text().splitlines())
    except OSError:
        return []
    return [r for r in records if r["outcome"] == "dismissed" and r["file"] in files][
        -_MAX_SHOWN:
    ]


def _message(line):
    """Returns the speaker and text of a transcript line, or None for tool calls, tool results, metadata
    and unparseable lines. System reminders injected into user turns are dropped."""
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    content = (entry.get("message") or {}).get("content")
    if entry.get("type") not in ("user", "assistant") or not content:
        return None
    blocks = (
        [content]
        if isinstance(content, str)
        else [b.get("text", "") for b in content if b.get("type") == "text"]
    )
    text = re.sub(
        r"<system-reminder>.*?</system-reminder>",
        "",
        "\n".join(blocks),
        flags=re.DOTALL,
    ).strip()
    if text.startswith("Stop hook feedback"):
        return "Quality gate", text
    if not text or entry.get("isMeta"):
        return None
    return ("Agent" if entry["type"] == "assistant" else "User"), text


def _opencode_message(entry):
    """Returns the speaker and text of an OpenCode session message, or None for shell runs, other plugins'
    notices and everything else. An assistant message's text parts are kept; tool calls are dropped."""
    kind, text = entry.get("type"), entry.get("text", "")
    if kind == "user":
        return "User", text
    if kind == "assistant":
        parts = [
            c.get("text", "")
            for c in entry.get("content", [])
            if c.get("type") == "text"
        ]
        return "Agent", "\n".join(parts).strip()
    if (
        kind == "synthetic"
        and (entry.get("metadata") or {}).get("source") == "papers-please"
    ):
        return "Quality gate", text
    return None


def _messages(event):
    """The session's (speaker, text) messages, most recent last: the OpenCode messages in event["messages"]
    if present, else the Claude Code transcript (JSONL) at event["transcript_path"]; [] if neither is
    available."""
    if "messages" in event:
        parsed = map(_opencode_message, event["messages"])
    else:
        try:
            parsed = map(
                _message, Path(event.get("transcript_path")).read_text().splitlines()
            )
        except (OSError, TypeError):
            return []
    return [m for m in parsed if m and m[1]]


def _last_reply(event):
    """The agent's most recent message, or ""."""
    return next((t for who, t in reversed(_messages(event)) if who == "Agent"), "")


def _conversation(event, prompts):
    """What the session asked for: its messages, keeping as many recent ones as fit in _MAX_CONVERSATION
    characters, or the recorded user `prompts` when the event has none."""
    kept, size = [], 0
    for who, text in reversed(_messages(event)):
        if len(text) > _MAX_MESSAGE:
            text = text[:_MAX_MESSAGE] + "\n[message truncated]"
        size += len(text)
        if size > _MAX_CONVERSATION:
            break
        kept.append(f"### {who}\n{text}")
    return "\n\n".join(reversed(kept)) or "\n---\n".join(prompts)


def _findings(answer, root):
    """The findings in the answer's last ```json block, with repo-relative paths and an `end` line, or None
    if it has none in the shape review-prompt.md asks for."""
    try:
        found = json.loads(_JSON.findall(answer)[-1])["findings"]
        return [
            f
            | {
                "file": _relative(root, f["file"]),
                "line": int(f["line"]),
                "end": int(f.get("end") or f["line"]),
            }
            for f in found
            if f["problem"]
        ]
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def _relative(root, path):
    root = Path(root).resolve()
    p = (root / path).resolve()
    return p.relative_to(root).as_posix() if p.is_relative_to(root) else path


def _declined(findings):
    """The prompt section listing findings the agent dismissed before, grouped by its reply."""
    if not findings:
        return ""
    by_reason = {}
    for f in findings:
        by_reason.setdefault(f["reason"], []).append(
            f"- [{f.get('category')}] {f['file']}:{f['line']}: {f['problem']}"
        )
    groups = "\n\n".join(
        f"Agent's reply:\n{textwrap.indent(reason, '> ', lambda _: True)}\n"
        + "\n".join(fs)
        for reason, fs in by_reason.items()
    )
    return f"## Findings declined before\n{_DECLINED}\n\n{groups}\n\n"


def _review(root, diff, context, declined, notices):
    """Has a reviewer model judge the patch against the `context` from _conversation, told about the
    `declined` ledger records. Returns the reviewer's name and its findings (see _findings), or (None, [])
    if no reviewer answered."""
    if len(diff) > _MAX_REVIEW_DIFF:
        diff = (
            diff[:_MAX_REVIEW_DIFF] + "\n[diff truncated; read the files for the rest]"
        )
    prompt = (
        f"{_PROMPT.read_text()}\n\n{_declined(declined)}"
        f"## Conversation, most recent last\n{context or '(not recorded)'}\n\n## Patch\n{diff}"
    )
    name, out = model.ask(
        root, prompt, lambda a: _findings(a, root) is not None, notices
    )
    return name, (_findings(out, root) if name else [])


def _repeats(root, f, dismissed):
    """Whether finding f raises a category of concern the agent dismissed this session on lines it left
    unchanged. The reviewer words and bounds a concern differently each time, so this matches it by
    category and overlap rather than by problem text."""
    return any(
        d["file"] == f["file"]
        and d.get("category") == f.get("category")
        and set(_at(root, d)) & set(range(f["line"], f["end"] + 1))
        for d in dismissed
    )


def run(ctx, diff, event, st, notices):
    """Reviews the patch. Returns the findings on changed lines for the agent, or "" on a pass. A bug finding
    needs a failure scenario, and findings repeating one the agent dismissed this session are dropped. The
    findings are held in the session state `st` until settle."""
    name, found = _review(
        ctx.root,
        diff,
        _conversation(event, st.get("prompts", [])),
        _dismissed(ctx.root, ctx.changes.lines),
        notices,
    )
    kept = [
        f
        for f in found
        if ctx.changes.overlaps(f["file"], range(f["line"], f["end"] + 1))
        and (f.get("category") != "bug" or f.get("failure"))
    ]
    if dropped := len(found) - len(kept):
        notices.append(
            f"Dropped {dropped} review finding(s) on unchanged lines or claiming a bug without a failure."
        )
    fresh = [f for f in kept if not _repeats(ctx.root, f, st.get("dismissed", []))]
    if repeated := len(kept) - len(fresh):
        notices.append(
            f"Dropped {repeated} review finding(s) the agent declined earlier this session."
        )
    if not fresh:
        return ""
    st["pending"] = [_pending(ctx.root, f) for f in fresh]
    return (
        f"Code review ({name}) requested changes. Address each finding, or if you disagree with one, leave its "
        "lines unchanged and say why in your reply; it won't be raised again this session.\n"
        + "\n".join(_text(i, f) for i, f in enumerate(fresh, 1))
    )


def settle(root, event, st):
    """Records in the ledger what the agent did about the findings held by run, and keeps those it dismissed
    in `st` for the rest of the session."""
    if pending := st.pop("pending", None):
        st["dismissed"] = st.get("dismissed", []) + _resolve(
            root, pending, _last_reply(event)
        )


def _text(i, f):
    lines = f"{f['line']}-{f['end']}" if f["end"] > f["line"] else f["line"]
    extra = [("Fails when", f.get("failure")), ("Fix", f.get("fix"))]
    return f"F{i} [{f.get('category')}] {f['file']}:{lines}: {f['problem']}" + "".join(
        f"\n  {k}: {v}" for k, v in extra if v
    )
