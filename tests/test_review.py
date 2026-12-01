import json
import subprocess

import pytest
from papers_please import model, review
from papers_please.checks import Ctx


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repo whose a.py has lines 2 and 3 changed, with its ledger under tmp_path."""
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "data"))
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("one\ntwo\nthree\nfour\n")
    for cmd in (["init", "-q"], ["add", "."], ["commit", "-qm", "base"]):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *cmd],
            cwd=root,
            check=True,
        )
    (root / "a.py").write_text("one\nTWO\nTHREE\nfour\n")
    return root


@pytest.fixture
def reviewer(monkeypatch):
    """Answers each review with the findings in `reviewer.findings`, recording the prompts."""

    class Reviewer:
        findings, prompts = [], []

        def ask(self, _root, prompt, valid, _notices):
            self.prompts.append(prompt)
            answer = f"Done.\n```json\n{json.dumps({'findings': self.findings})}\n```"
            return ("claude", answer) if valid(answer) else (None, "")

    r = Reviewer()
    monkeypatch.setattr(model, "ask", r.ask)
    return r


def _finding(category, line, problem, **more):
    return {
        "category": category,
        "file": "a.py",
        "line": line,
        "problem": problem,
    } | more


def _conversation(prompt):
    return prompt.split("## Conversation, most recent last\n")[1].split("\n\n## Patch")[
        0
    ]


def test_run_keeps_findings_on_changed_lines(repo, reviewer):
    reviewer.findings = [
        _finding("scope-creep", 2, "changed", fix="revert"),
        _finding("complexity", 4, "unchanged"),
        _finding("bug", 2, "no failure"),
    ]
    st, notices = {}, []
    out = review.run(Ctx(repo), "diff", {}, st, notices)
    assert out.endswith("\nF1 [scope-creep] a.py:2: changed\n  Fix: revert")
    assert [f["snippet"] for f in st["pending"]] == ["TWO"]
    assert notices == [
        "Dropped 2 review finding(s) on unchanged lines or claiming a bug without a failure."
    ]
    reviewer.findings = []
    assert review.run(Ctx(repo), "diff", {}, {}, []) == ""


def test_run_shows_the_conversation(repo, reviewer, tmp_path):
    messages = [
        {"type": "user", "text": "Add a flag"},
        {"type": "assistant", "content": [{"type": "text", "text": "Done."}]},
        {"type": "synthetic", "text": "another plugin's notice"},
        {
            "type": "synthetic",
            "text": "Code review requested changes",
            "metadata": {"source": "papers-please"},
        },
        {"type": "shell", "text": "make"},
    ]
    lines = [
        {
            "type": "user",
            "message": {"content": "Add <system-reminder>x</system-reminder>"},
        },
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "Ok."}]},
        },
        {"type": "user", "message": {"content": [{"type": "tool_result"}]}},
    ]
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("\n".join(map(json.dumps, lines)))
    for event in ({"messages": messages}, {"transcript_path": str(transcript)}, {}):
        review.run(Ctx(repo), "diff", event, {"prompts": ["first", "second"]}, [])
    assert list(map(_conversation, reviewer.prompts)) == [
        "### User\nAdd a flag\n\n### Agent\nDone.\n\n### Quality gate\nCode review requested changes",
        "### User\nAdd\n\n### Agent\nOk.",
        "first\n---\nsecond",
    ]


def test_later_reviews_see_what_the_agent_declined(repo, reviewer):
    reviewer.findings = [
        _finding("scope-creep", 2, "p2"),
        _finding("complexity", 3, "p3"),
    ]
    st = {}
    review.run(Ctx(repo), "diff", {}, st, [])
    (repo / "a.py").write_text("one\n2\nTHREE\nfour\n")
    reply = {"type": "assistant", "content": [{"type": "text", "text": "Kept\nthree."}]}
    review.settle(repo, {"messages": [reply]}, st)
    review.run(Ctx(repo), "diff", {}, st, [])
    assert (
        "> Kept\n> three.\n- [complexity] a.py:3: p3\n\n## Conversation"
        in reviewer.prompts[1]
    )
    assert "p2" not in reviewer.prompts[1]


def test_declined_findings_are_not_raised_again_in_the_session(repo, reviewer):
    reviewer.findings = [_finding("complexity", 3, "p3")]
    st = {}
    review.run(Ctx(repo), "diff", {}, st, [])
    review.settle(repo, {}, st)
    (repo / "a.py").write_text("zero\none\nTWO\nTHREE\nfour\n")
    reviewer.findings = [
        _finding("complexity", 3, "reworded", end=4),
        _finding("scope-creep", 4, "other concern"),
        _finding("complexity", 1, "elsewhere"),
    ]
    notices = []
    out = review.run(Ctx(repo), "diff", {}, st, notices)
    assert "reworded" not in out and "other concern" in out and "elsewhere" in out
    assert notices == [
        "Dropped 1 review finding(s) the agent declined earlier this session."
    ]
    # Once its lines change, the concern can be raised again.
    review.settle(repo, {}, st)
    (repo / "a.py").write_text("zero\none\nTWO\n3\nfour\n")
    reviewer.findings = [_finding("complexity", 4, "p3")]
    assert "p3" in review.run(Ctx(repo), "diff", {}, st, [])
