"""Asking a reviewer model, one that isn't the coding agent, for the review stage and model-judged lints."""

import os
import shutil

from . import proc

_REVIEWERS = [
    ("gemini", ["gemini", "-p", "Follow the instructions given on stdin."]),
    ("codex", ["codex", "exec", "--sandbox", "read-only", "-"]),
    (
        "claude",
        [
            "claude",
            "-p",
            "--model",
            os.environ.get("CODER_REVIEW_MODEL", "sonnet"),
            "--tools",
            "Read,Grep,Glob",
            "--settings",
            '{"disableAllHooks": true}',
        ],
    ),
]


def reviewer():
    """The name of the first reviewer CLI installed, which ask tries first, or None."""
    return next((name for name, cmd in _REVIEWERS if shutil.which(cmd[0])), None)


def ask(root, prompt, valid, notices):
    """Sends prompt to the first reviewer CLI installed, moving to the next if one fails or its answer
    doesn't satisfy valid(answer). Returns the reviewer's name and answer, or (None, "")."""
    for name, cmd in _REVIEWERS:
        if not shutil.which(cmd[0]):
            continue
        # Claude Code refuses to start inside another Claude Code session unless this is unset.
        p = proc.run(cmd, root, env={"CLAUDECODE": None}, stdin=prompt)
        if p.returncode == 0 and valid(p.stdout):
            return name, p.stdout
        why = (
            "timed out"
            if p.returncode == proc.TIMED_OUT
            else f"failed (exit {p.returncode}) or answered out of format"
        )
        notices.append(f"{name} {why}; trying the next model")
    notices.append("No model answered; model checks skipped.")
    return None, ""
