# <img src="assets/papers-please.png" alt="" width="48" align="center"> papers-please

A Claude Code and OpenCode plugin that checks every patch an agent writes before it lets the turn end:
lint, complexity and test checks, then a review by a different model.

## Install

This repo is its own plugin marketplace:

```
claude plugin marketplace add Eric-Warehime/papers-please   # or the path to a local clone
claude plugin install papers-please@papers-please
```

Then, in a new Claude Code session in the repo you'll work in, run `/papers-please:doctor`
(`/papers-please:doctor --all` to set up every language at once). It checks that the tools the gate
needs work and installs the missing ones, asking first:

| | Needs |
|---|---|
| Always | [uv](https://docs.astral.sh/uv/), which runs the hooks with Python 3.11+; ast-grep; a reviewer CLI (`claude`, `codex` or `gemini`) for the model-judged lints and the review |
| Python | ruff, flake8 with flake8-cognitive-complexity |
| Go | Go, golangci-lint v2 |
| Rust | cargo, rustfmt and clippy (through rustup), lizard |

Python tools (ruff, flake8, lizard, ast-grep) run through uvx when they aren't on PATH, so the doctor
only fetches them into uv's cache. Others install with Homebrew or rustup; commands that need `sudo`
(apt, dnf) and toolchains without a package manager are left for you, with instructions.

### OpenCode

The same gate runs as an [OpenCode](https://opencode.ai) server plugin (OpenCode 2 and up). Clone this
repo and point `plugins` at its `harness/opencode` directory, in `~/.config/opencode/opencode.json` for every
project or in a project's `opencode.json`:

```json
{ "plugins": ["/path/to/papers-please/harness/opencode"] }
```

Then run `/papers-please:doctor` in an OpenCode session, as above. The plugin loads from the clone, so
edits apply when OpenCode next starts.

Installed Claude Code plugins are copied to the plugin cache, so after editing run
`claude plugin marketplace update papers-please && claude plugin update papers-please@papers-please`,
or test uninstalled changes with `claude --plugin-dir .` from the repo root. Run the tests with
`uv run pytest`.

## How it works

The gate is `gate/`, with no knowledge of any harness: `gate/gate.py` is the entry point for the hooks and
the doctor, run through `gate/run.sh`, which says so instead of failing when uv is missing. Each harness
gets an adapter in `harness/`. Claude Code's is `harness/claude-code/hooks.json`, which runs the gate from
its SessionStart, UserPromptSubmit, PostToolUse and Stop hooks. OpenCode's is `harness/opencode/`: a server plugin
(`index.ts`) that runs it at the matching points, namely a session's first prompt, each prompt, each `edit`/`write` tool
result (the feedback is appended to the result) and the moment a top-level session would go idle, which is OpenCode's
Stop. A block is posted as a synthetic message that keeps the session working. Anything else the gate has to say is
for you, not the model, so the TUI part (`tui.ts`) shows it as a toast. The code is in `gate/papers_please/`, with one
module per language (`python.py`, `go.py`, `rust.py`), each with two functions. Add a language by
adding a module.

- **`fix`** runs after every `Write`/`Edit` (`PostToolUse`), and at `Stop` on every changed file
  before the checks, which covers files written through Bash. It formats the file and applies safe
  fixes. When it changes a file, Claude is told which file and that line numbers refer to the new
  version: in the edit's feedback, in the gate's feedback if the Stop blocks, or at the next prompt
  if it passes. On a pass, you see the notice too. For Python it also reports remaining ruff
  findings to Claude straight away, except unused-name rules that fire on half-finished edits. An
  existing Python file keeps its style: only changed lines are formatted, and lint autofixes are
  skipped since they can rewrite any line.
- **`check`** runs at `Stop` on the changed files: linters, then the tests for those files.

On `Stop`, these stages run in order when the turn changed the working tree:

1. **Suppressions:** added `nolint`/`noqa`/`#[allow(`/skip markers or removed test functions.
2. **Checks:** `check` for each changed file's language, plus the ast-grep and script
   [custom lints](#custom-lints).
3. **Judged lints:** the model-judged custom lints.
4. **Review:** `gate/review-prompt.md` plus the patch and the session's recent messages (yours,
   Claude's replies and earlier gate feedback, from the transcript).

Stages 3 and 4 go to Gemini CLI, else Codex CLI, else `claude -p --model $CODER_REVIEW_MODEL`
(default `sonnet`). The review sees the session's messages: the Claude Code transcript, or in OpenCode
the session history, with the agent's replies labelled "Agent" and the gate's own feedback "Quality
gate".

A failure blocks the stop and feeds the output to Claude, headed by a fix strategy for each kind of
finding. It also asks Claude to end its next reply with its full summary of the turn, since the
gate's output scrolls the original out of view and no hook can run before it. Findings of every stage
but the checks can be rebutted by stopping again without changes, or one at a time by leaving the
flagged code unchanged. A finding declined this way isn't raised again for the rest of the session,
since an agent that declined once will decline again; changing the flagged code lets it come back. A
repeated review finding is one in the same category whose lines overlap the unchanged code of a
declined one. After 3 blocks per turn the gate gives up and reports to the user.

The review answers in JSON: each finding has a category, file, lines, problem and fix, and a `bug` a
concrete failure. Findings not on changed lines, and bugs without a failure, are dropped. Claude can
decline review findings one at a time by leaving their lines unchanged and saying why. At the next
Stop, each finding is logged as addressed (its flagged lines changed) or dismissed (with Claude's
reply) in a ledger per repository, shared by its worktrees, under `$CLAUDE_PLUGIN_DATA/reviews` (else
`~/.local/state/papers-please/reviews`). Later reviews of those files are shown the dismissed findings
and replies, and told not to raise them again unless the patch makes them worse or the reply
misunderstands them. Findings left open when a turn ends aren't logged.

Lint findings only count when the block they start on (the whole function, for a complexity finding)
contains a line the patch changed, so existing issues elsewhere in a touched file don't block. A
missing tool skips its checks. While a merge, rebase, cherry-pick or revert is stopped on conflicts,
the patch is measured from git's `AUTO_MERGE` (the merged tree with conflict markers), so only the
resolutions and later edits are checked; if one awaits its commit without conflicts, the gate skips. Missing tools are reported at session start (a quick PATH lookup, so
a wrong version only shows in the doctor) and at `Stop`, once per session, pointing to the doctor.

### Rules and precedence

Each linter's rules and settings come from three layers, later ones winning:

1. **Our defaults** in [gate/rules.toml](gate/rules.toml), below.
2. **The repo's own linter config:** everything it turns on runs, everything it turns off stays off
   (ruff `ignore`, golangci-lint `disable`, clippy `[lints.clippy]`), and its settings apply. Where it
   says nothing, our defaults apply. For golangci-lint, the repo's config plus our additions is written
   to a temporary file; for clippy, the same is done for `clippy.toml`.
3. **The harness config:** `~/.config/papers-please/config.toml` for all your repos, overridden by a
   repo's `.papers-please.toml`. It uses the tables of `rules.toml`, plus `disable`, and wins over the
   repo's config:

```toml
[golangci]
disable = ["dupl"]
settings = { gocognit.min-complexity = 20 }

[clippy]
enable = ["unwrap_used"]

[lints]
disable = ["module-is-shallow"]
```

| | Format | Cyclomatic | Cognitive | Also |
|---|---|---|---|---|
| Go | gofumpt, gci | gocyclo 15 | gocognit 15 | nestif, funlen 80, dupl, revive (early return, ≤5 args, ≤3 results, unused params), unparam, gocritic, errorlint, nilerr. Our revive rules are added to the repo's by name. |
| Python | ruff format | ruff C901 10 | flake8-cognitive-complexity 15 | Pylint size limits (PLR09), bugbear, simplify, return, unused arguments, commented-out code, blind excepts |
| Rust | rustfmt | lizard 15 | clippy 15 | Lines 80, arguments 5, nesting 5 (counting the `impl` block), redundant else, let-else, needless pass by value |

### Custom lints

Each file in [gate/lints](gate/lints) is a lint, on for every repo unless the harness config's
`[lints]` disables its id. Findings only count where they overlap changed lines.

- **ast-grep rules:** a YAML file with `id`, `language`, an [ast-grep](https://ast-grep.github.io)
  `rule` and a `message`. Runs with the checks.
- **Model-judged rules:** a YAML file with `ask`, modeled after [jev-lint](https://github.com/mizchi/jev-lint)'s
  rules. `ask` is a statement about a subject, decided with `criteria` (`true` and `false`) and
  `note`; `message` is shown to Claude with a finding, never to the model. `subject: file` judges each
  changed file whole, else each match of the optional ast-grep `rule`. One call to the review model
  judges every subject.
- **Executables:** run with the changed file paths; print `file:line: message` findings and exit 1
  if there are any. Run with the checks.

A YAML lint may only use the keys above, plus ast-grep's `constraints`, `utils` and `transform`;
any other key is reported as a config error.

[module-is-shallow](gate/lints/module-is-shallow.yml) asks whether a module's public interface is
wider than its job.

## PR feedback

While a session is open, papers-please watches the current branch's GitHub PR through `gh`, once a
minute (`gate.py pr-watch`, a plugin monitor in Claude Code and a child process of the OpenCode
plugin), following the session into a git worktree. When new feedback arrives, the agent is woken and told to run `/papers-please:pr-feedback`:

- **What counts:** unresolved review threads, reviews with a body and PR comments, from the repo's
  owners, members and collaborators, plus threads and reviews from known review bots (Copilot, Codex,
  Gemini, CodeRabbit, Claude, Greptile, Devin). Failed checks on the PR's head commit count too.
- **Each item once:** a per-PR ledger in the temp dir records what was seen, by id and text, so an
  edited comment comes back and a thread resolved before the agent gets to it doesn't.
- **What the agent does:** checks each item against the code, fixes the valid ones, and reports a
  reply for each. It doesn't commit, push, reply on GitHub or resolve threads; that's left to you.

## Not built yet

- A warning when a diff grows past a size budget.
- Asking before the agent edits tests while a test failure is outstanding.

## Disclaimer

This is an independently developed coding-agent plugin. It is not affiliated with, endorsed by, or
sponsored by the developer or publisher of the video game Papers, Please.

## License

MIT, see [LICENSE](LICENSE).
