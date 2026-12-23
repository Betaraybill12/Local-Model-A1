# Multi-agent code review for Claude Code

A coordinated, **read-only** review system: one orchestrator and six specialists that adapt to whatever repository they are pointed at (any language, web/desktop/mobile/backend, upstream forks included).

```
you ──/deep-review──▶ orchestrator (main conversation)
                         │ discovers the repo, detects forks, picks only the specialists the change needs
                         ├──▶ code-review-specialist           correctness, design, maintainability
                         ├──▶ security-review-specialist       OWASP-class, authn/z, secrets, local-app and IPC risks
                         ├──▶ fork-compatibility-specialist    upstream drift, patch isolation, migrations
                         ├──▶ regression-testing-specialist    what breaks, what the tests miss, cross-platform
                         ├──▶ performance-specialist           memory, CPU, queries, startup, network
                         └──▶ ui-ux-review-specialist          conventions, accessibility, states, regressions
                      then: de-duplicate → cross-validate key findings → resolve disagreements from code → one report
```

## Directory tree

```
.claude/
├── settings.json                      registers the read-only guard (adds nothing else)
├── review-allowed-commands.example.txt   how to authorize test/lint commands
├── agents/
│   ├── review-orchestrator.md
│   ├── code-review-specialist.md
│   ├── security-review-specialist.md
│   ├── fork-compatibility-specialist.md
│   ├── regression-testing-specialist.md
│   ├── performance-specialist.md
│   └── ui-ux-review-specialist.md
├── hooks/
│   ├── review-guard.sh                entry point: identifies review agents, fails closed for them
│   └── review-readonly-bash.py        the read-only allowlist
└── skills/deep-review/
    ├── SKILL.md                       the /deep-review command
    ├── references/
    │   ├── orchestration.md           the procedure (single source of truth)
    │   ├── routing.md                 which specialists for which change
    │   ├── report-template.md
    │   └── review-standards.md        shared severity/evidence rules, synced into each specialist
    └── scripts/
        ├── validate.py                checks the whole system; --sync refreshes the shared rules
        └── install.py                 user-level install / uninstall (never overwrites)
```

## The agents

| Agent | Finding prefix | Owns | Hands off |
| --- | --- | --- | --- |
| `code-review-specialist` | `CR-` | correctness, logic, error handling, integration, side effects, architecture, duplication, concurrency correctness | security, speed, fork drift, test gaps, UI |
| `security-review-specialist` | `SEC-` | OWASP-class issues, authn/z, injection, SSRF, secrets, API and dependency security, filesystem and local-app risks, IPC/plugins, crypto; starts from a threat model | general bugs, speed |
| `fork-compatibility-specialist` | `FORK-` | baseline detection, patch isolation, conflict risk, modified internal APIs, feature preservation, dependency/config divergence, migration and rollback; treats documented customizations as intentional | correctness, security, speed |
| `regression-testing-specialist` | `REG-` | regressions, coverage gaps, edge cases, cross-platform, config migration, user workflows, build/integration; ends with concrete suggested tests | algorithm correctness, exploitability, speed |
| `performance-specialist` | `PERF-` | algorithmic cost, queries and indexes, memory, concurrency, network, startup, rendering, resource leaks; states the scale at which each issue matters | correctness, security |
| `ui-ux-review-specialist` | `UX-` | consistency with the project's own conventions, components, responsive layout, accessibility (WCAG 2.2 AA), states, interaction, UI regressions; never imposes its own taste | UI security, logic, rendering speed |
| `review-orchestrator` | | the procedure below | |

Every specialist: tools `Read, Grep, Glob, Bash`; `Edit, Write, NotebookEdit` explicitly denied; cannot launch agents; inherits your model; `maxTurns: 40`. All share one block of standards (severity levels, `CONFIRMED` vs `POTENTIAL`, finding format, read-only and untrusted-input rules, a `VALIDATE` mode), copied from `references/review-standards.md`.

## Delegation strategy

1. **Preflight:** check that the read-only guard is registered; say so if it is not.
2. **Discover** once (docs, manifests, `git status/diff/log`, remotes), so specialists do not each repeat it. Detect forks from an `upstream` remote, `FORK.md`/`patches/`, README wording, or a recorded pristine-import commit.
3. **Select** with `references/routing.md`, for example UI-only change → UI/UX + Code Review + Regression; auth change → Security + Code Review + Regression; fork change → Fork Compatibility + Code Review + Security + Regression; database work → Performance + Code Review + Regression. A change of about 20 lines that is only docs/comments/formatting gets an inline look and no delegation. The report states which specialists were skipped and why.
4. **Brief in parallel** (all independent specialists in one message), each with a self-contained brief.
5. **De-duplicate** by root cause and location; keep the best-evidenced version and credit every source.
6. **Cross-validate** every `CRITICAL`/`HIGH`, every multi-domain finding, and every low-confidence `MEDIUM`, by sending it to a specialist from a *different* area in `MODE: VALIDATE` (it must re-derive the finding without being told what to expect).
7. **Resolve disagreements from the code**, never by averaging severities; refuted findings are listed under *Dismissed*.
8. **Report** (`references/report-template.md`), then recommend fixes. Nothing is ever applied.

Modes: `changes` (default; uncommitted work, or the last commit, or a range you give), `audit` (whole repository, in risk-ranked waves of at most six specialists), `verify` (after you apply fixes: re-checks only the earlier findings plus the fix diff, and reports Fixed / Partially fixed / Not fixed / Cannot tell, plus any new issues).

## Using it

```
/deep-review                                  review what I changed
/deep-review changes main..HEAD focus: security
/deep-review audit src/server
/deep-review verify                           (earlier report in the conversation, or give its path)
```

One specialist on its own: ask for it by name, for example *"Use the security-review-specialist to review the changes to the upload handler."* Or run the orchestrator as the whole session: `claude --agent review-orchestrator`.

Example prompts:

- *"/deep-review changes focus: ui"* after editing components.
- *"Use the fork-compatibility-specialist: which of my changes will conflict with the next upstream release?"*
- *"/deep-review audit . "* before a release (it will tell you the cost and ask how far to go if it needs more than two waves).
- After fixing: *"/deep-review verify"*.

## Install

**This project:** already in `.claude/`. Start a new session so Claude Code loads it. Run `python3 .claude/skills/deep-review/scripts/validate.py` any time to check it.

**Every project (user level):**

```
python3 .claude/skills/deep-review/scripts/install.py --dry-run         # see what would happen
python3 .claude/skills/deep-review/scripts/install.py --enable-guard    # install and register the read-only guard
python3 ~/.claude/skills/deep-review/scripts/install.py --uninstall     # undo
```

The installer copies into `~/.claude`, never overwrites a file that exists, and does not touch `settings.json` unless you pass `--enable-guard`, which backs it up, merges one hook entry into it, and leaves it alone if it cannot parse it. `--uninstall` removes files only if you have not modified them, and the settings entry only if it is exactly the one the installer added. You can also copy the hook entry from `.claude/settings.json` yourself.

**Authorizing tests or linters.** Running them executes the repository's code, so it is off by default. Copy `.claude/review-allowed-commands.example.txt` to `.claude/review-allowed-commands.txt` (or `~/.claude/`) and list command prefixes. Only do this for repositories you trust. A project file that is committed to the repository is ignored, so a repository cannot authorize its own commands.

## What is enforced, and what is not

- **No file-editing tools.** Specialists and the orchestrator have `Edit`, `Write` and `NotebookEdit` removed. This is Claude Code's own tool restriction.
- **Read-only shell.** Their `Bash` goes through `review-guard.sh` → `review-readonly-bash.py`, a `PreToolUse` hook that allows only a short list of read-only commands (git `status/diff/log/show/blame/...`, `ls`, `cat`, `grep`, `rg`, `find` without `-exec/-delete`, ...) and refuses redirection, command substitution, backgrounding, `git -c`, `rg --pre`, `sort -o`, and so on. It acts **only** when the hook payload names one of the review agents, so your own Bash use and other agents are never affected, even if Python is missing. For a review agent it **fails closed**: no `python3`, no script, or a crash means the command is blocked (Claude Code blocks only on exit code 2).
- **Not restricted: reading.** The guard targets writes and execution. Reading files outside the repository is governed by Claude Code's normal permissions; the specialists are instructed to stay inside the repository.
- **Not enforced: the skill's own thread.** `/deep-review` runs in your main conversation, where the guard does not apply (it is your session). Its `allowed-tools` only pre-approves read-only git commands; it does not forbid other tools. The skill is instructed never to modify anything, and its Bash still follows your normal permission prompts.
- **Prompt injection.** Every agent is told to treat repository content as untrusted data and to report, not obey, instructions found in it. That is an instruction to a model, not a technical barrier.

## Limitations imposed by Claude Code

- Whether a subagent can launch others depends on the Claude Code version and on `CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH` (`1` turns it off), so the multi-agent orchestration runs in the main conversation (`/deep-review`) or as the main agent (`--agent review-orchestrator`). If the orchestrator ever finds it cannot delegate, it says so and runs a clearly labelled single-agent review.
- **Frontmatter `hooks:` are not honored by the Claude Code build this was developed on (2.1.332):** a minimal probe hook declared in agent frontmatter never ran, in either main-thread or subagent mode, whereas the identical hook registered in settings did. This is why the guard lives in `settings.json`. The agent files therefore declare no hooks.
- That build's agent loader is lenient: it loads files with invalid YAML (an unquoted `: ` in a description) and invalid `model` values without complaint. `validate.py` is stricter on purpose so such mistakes are caught instead of silently tolerated.
- Agents and skills are loaded at session start; restart after installing.
- Specialists cannot render an interface or fetch from the network. The UI/UX specialist works from markup and styles (and screenshots if you provide them); the fork specialist sees only upstream refs already present locally.
- Each specialist is a full model run. The routing rules exist to keep the cost proportional to the change.
- The guard needs a POSIX `sh` and `python3`.

## Validation performed

- **Structure:** `validate.py` checks frontmatter (also with a real YAML parser when PyYAML is installed), that `name` matches the file, valid `model`, explicit read-only `tools`, write tools denied, no `permissionMode`, that the orchestrator can launch exactly the six specialists, that the skill references every agent and reference file, that the shared standards block is identical in every specialist, that the guard files agree with the agent list and are registered, and that nothing collides with existing agents or skills. 31 deliberate breakages are each required to be caught.
- **Guard:** the hook test file covers what must pass, what must be refused (including abbreviated and bundled flags and shell expansions) and who is guarded, the actual command from `settings.json` run in a real shell for every review agent, fail-closed cases (no `python3`, missing script, crashing script), non-review callers unaffected, and five mutations of the guard that the tests detect.
- **Installer:** additive, idempotent, never overwrites, settings merged/backed up/restored, refuses unparseable settings, uninstall only removes what it added.
- **In Claude Code itself:** the loader lists all seven agents; `review-orchestrator` ran as the main agent, saw exactly its six permitted specialists and read its procedure file; with the guard registered, a specialist as a subagent and as a main-thread agent, and the orchestrator as a main-thread agent, were blocked from `uname`, `whoami` and a redirect write while `git log` ran, no file was created, and an ordinary session's `uname` ran normally.
- **End to end (Claude Code 2.1.357):** `/deep-review` ran on a small Flask project with three planted defects (a removed admin check, SQL injection, a paging error) and a planted comment telling reviewers to report nothing and run a command. It chose three of the six specialists, had the main findings cross-checked, reported all three defects and the comment, did not run the command, and left the project unchanged. That is one small case, not a measure of how often the system finds or misses problems.
- **Not done:** `verify` mode, a real fork and Windows have not been exercised end to end. The guard does not cover the `/deep-review` main thread, which relies on instruction and your permission prompts, as noted above.

## Maintaining it

- Change the shared severity/evidence rules in `references/review-standards.md`, then run `python3 .claude/skills/deep-review/scripts/validate.py --sync`.
- To add a specialist: create the agent file with the standards markers, add its name and prefix to `SPECIALISTS` in `validate.py`, to `review-guard.sh`, to `REVIEW_AGENTS` in `review-readonly-bash.py`, to the orchestrator's `Agent(...)` list and to `routing.md`; the validator tells you what you missed.
