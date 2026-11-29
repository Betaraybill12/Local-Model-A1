# Report template

Use this shape for every review. Keep it scannable; put detail in the findings, not the summary.

```
# Review report
Mode: changes | audit | verify        Scope: <files / range / modules>
Reviewed commit: <git rev-parse HEAD> (+ uncommitted changes: yes/no)       Date: <date>
Repository: <name>   Stack: <languages, frameworks, platforms>   Fork: yes (baseline: <ref>) | no | unknown
Read-only guard: active | NOT DETECTED (specialist shell commands limited only by normal permission prompts)

## Summary
<3-6 sentences: what was reviewed, how many findings at each severity, the one or two that matter most.
Never write that the code is "secure" or "correct"; say what was and was not found within what was checked.>

| Severity | Confirmed | Potential |
| --- | --- | --- |
| CRITICAL | n | n |  (one row per severity)

## Review coverage
| Specialist | Ran | Why / why not |
| --- | --- | --- |
Checked: <what the specialists examined, combined>
Not checked: <what none of them examined, and why (no network, tests not run, runtime behavior, rendering ...)>

## Findings (most severe first)
### F-1 [HIGH] <title>        (from SEC-002, CR-004)
Status: CONFIRMED | POTENTIAL   Confidence: High | Medium | Low   Validated by: <specialist> -> CONFIRMED | not validated
Location: path:line
Description / Evidence / Impact / Remediation   (as in the specialists' format, merged and de-duplicated)

## Dismissed
<findings raised and refuted or dropped on validation, one line each with the reason. Omit if none.>

## Suggested follow-ups that need your authorization
<exact commands that would settle open questions, for example the test command or a linter, and why. State that none were run.>

## Recommended fix order
1. <finding IDs and why first>

No files were modified by this review.
```

**Verify mode** replaces *Findings* with:
```
## Verification of <previous report date / commit>
Fix range reviewed: <old sha>..<new sha> (+ uncommitted)
| Finding | Previous | Now | Evidence |
| --- | --- | --- | --- |
| F-1 | HIGH | Fixed | path:line, what changed |    (Fixed | Partially fixed | Not fixed | Cannot tell)
## New issues introduced by the fixes     (same finding format; empty section if none)
## Still open
```
