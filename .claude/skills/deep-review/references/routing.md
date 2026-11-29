# Choosing which specialists to run

Run the *smallest* set that covers the change's real risks. Every specialist costs a full review's worth of tokens; an unnecessary one is a defect in the review, not a safety margin. Always say in the report which specialists were skipped and why.

| What the change touches | Run | Add when |
| --- | --- | --- |
| Docs, comments, formatting, renames with no behavior change | none (review inline) | a rename touches public API or config keys: Regression |
| UI only: markup, styles, components, copy | UI/UX, Code Review, Regression | it renders user-controlled data or builds HTML/URLs: Security |
| Authentication, sessions, permissions, crypto, secrets | Security, Code Review, Regression | it changes stored credentials or tokens: Fork (if a fork) |
| Custom fork, or any change in files that exist upstream | Fork Compatibility, Code Review, Security, Regression | it adds data-heavy code: Performance |
| Database schema, queries, caching, data access | Performance, Code Review, Regression | queries are built from input: Security; schema change: Fork (if a fork) |
| HTTP/API endpoints, request handling, parsers | Code Review, Security, Regression | large payloads or hot paths: Performance |
| Filesystem, subprocess, network client, IPC, plugins | Security, Code Review, Regression | it runs per request or per file: Performance |
| Dependencies, lockfiles, build or CI config | Security (supply chain), Regression | fork: Fork Compatibility |
| Configuration, defaults, data formats, migrations | Regression, Code Review | fork: Fork Compatibility; user data at risk: Security |
| Startup, background jobs, concurrency, memory | Performance, Code Review | shared state or locks: Regression |
| Large or cross-cutting change | every specialist whose area appears in the diff | |

**Triviality rule.** A single-file change of roughly 20 lines or fewer that is clearly docs, comment, formatting or a typo gets an inline look by the orchestrator and no delegation. If the inline look finds anything surprising, escalate using the table.

**Fork rule.** If the repository is an upstream-derived fork (see orchestration step 2), Fork Compatibility joins any change that edits a file present in the baseline, and is the first agent briefed.

**Ceiling.** At most six specialists run at once. Never invoke a specialist whose area the diff does not touch just to look thorough.

**Cross-validation targets.** When a finding needs a second opinion (orchestration step 7), send it to a specialist from a *different* area than the one that reported it:

| Reported by | Validated by |
| --- | --- |
| Security | Code Review |
| Code Review | Regression, or Security if it is security-relevant |
| Fork Compatibility | Regression |
| Regression | Code Review |
| Performance | Code Review |
| UI/UX | Code Review |
