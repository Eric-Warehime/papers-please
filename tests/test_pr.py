import json

from papers_please import pr


def _node(id, body, assoc="MEMBER", login="alice", typename="User", **extra):
    return {
        "id": id,
        "body": body,
        "url": f"u/{id}",
        "authorAssociation": assoc,
        "author": {"login": login, "__typename": typename},
        **extra,
    }


def _pr(threads=(), reviews=(), comments=(), checks=()):
    return {
        "headRefOid": "abc",
        "reviewThreads": {"nodes": list(threads)},
        "reviews": {"nodes": list(reviews)},
        "comments": {"nodes": list(comments)},
        "commits": {
            "nodes": [
                {"commit": {"statusCheckRollup": {"contexts": {"nodes": list(checks)}}}}
            ]
        },
    }


def test_items_keep_open_trusted_feedback():
    data = _pr(
        threads=[
            {
                "isResolved": False,
                "path": "a.py",
                "line": 3,
                "comments": {"nodes": [_node("t1", "fix")]},
            },
            {
                "isResolved": True,
                "path": "b.py",
                "line": 1,
                "comments": {"nodes": [_node("t2", "done")]},
            },
        ],
        reviews=[
            _node(
                "r1",
                "nit",
                state="COMMENTED",
                login="copilot-pull-request-reviewer",
                typename="Bot",
            ),
            _node("r2", "lgtm", state="APPROVED"),
            _node("r3", "spam", state="COMMENTED", login="randobot", typename="Bot"),
        ],
        comments=[
            _node("c1", "please", assoc="OWNER"),
            _node("c2", "drive-by", assoc="NONE"),
            _node("c3", "walkthrough", login="coderabbitai", typename="Bot"),
        ],
        checks=[
            {
                "__typename": "CheckRun",
                "name": "test",
                "conclusion": "FAILURE",
                "detailsUrl": "d",
            },
            {
                "__typename": "CheckRun",
                "name": "lint",
                "conclusion": "SUCCESS",
                "detailsUrl": "d",
            },
            {
                "__typename": "StatusContext",
                "context": "ci/x",
                "state": "ERROR",
                "targetUrl": "t",
            },
        ],
    )
    keys = [i["key"] for i in pr._items(data)]
    assert keys == ["t1", "r1", "c1", "check:abc:test", "check:abc:ci/x"]


def _fake_gh(monkeypatch, tmp_path, data):
    monkeypatch.setattr(pr, "SCRATCH", tmp_path)

    def gh(_cwd, *args):
        if args[:2] == ("pr", "view"):
            return {
                "number": 7,
                "url": "https://github.com/o/r/pull/7",
                "state": "OPEN",
            }
        return {"data": {"repository": {"pullRequest": data}}}

    monkeypatch.setattr(pr, "_gh", gh)


def test_feedback_is_shown_once_and_again_when_edited(monkeypatch, tmp_path, capsys):
    data = _pr(comments=[_node("c1", "please")])
    _fake_gh(monkeypatch, tmp_path, data)
    assert [i["key"] for i in pr._poll(".")[2]] == ["c1"]
    assert pr._poll(".")[2] == []
    pr._feedback(".")
    assert "please" in capsys.readouterr().out
    pr._feedback(".")
    assert "no new feedback" in capsys.readouterr().out
    data["comments"]["nodes"][0]["body"] = "please, edited"
    pr._feedback(".")
    assert "please, edited" in capsys.readouterr().out


def test_feedback_resolved_before_shown_is_dropped(monkeypatch, tmp_path, capsys):
    thread = {
        "isResolved": False,
        "path": "a.py",
        "line": 1,
        "comments": {"nodes": [_node("t1", "fix")]},
    }
    data = _pr(threads=[thread])
    _fake_gh(monkeypatch, tmp_path, data)
    pr._poll(".")
    thread["isResolved"] = True
    pr._feedback(".")
    assert "no new feedback" in capsys.readouterr().out
    assert json.loads((tmp_path / "pr-o-r-7.json").read_text())["pending"] == {}


def test_cwd_follows_the_session_into_a_worktree(monkeypatch, tmp_path):
    monkeypatch.setattr(pr, "SCRATCH", tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    assert pr._cwd() == str(tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    assert pr._cwd() is None
    pr.record_cwd("s1", "/repo/.claude/worktrees/wt")
    pr.record_cwd("s2", "/repo")
    assert pr._cwd() == "/repo/.claude/worktrees/wt"
