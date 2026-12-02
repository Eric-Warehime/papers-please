#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml==6.0.3"]
# ///
"""Entry point for the harness adapters (`gate.py session|prompt|edit|stop`, see papers_please/hook.py),
the doctor skill (`gate.py doctor`, see papers_please/doctor.py) and the PR watcher and skill
(`gate.py pr-watch|pr-feedback`, see papers_please/pr.py)."""

import sys

if sys.argv[1:2] == ["doctor"]:
    from papers_please.doctor import main
elif sys.argv[1:2] in (["pr-watch"], ["pr-feedback"]):
    from papers_please.pr import main
else:
    from papers_please.hook import main

main()
