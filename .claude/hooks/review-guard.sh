#!/bin/sh
# Entry point for the review-agent Bash guard. Registered in settings.json (hooks.PreToolUse, matcher "Bash").
#
# It does one thing first: decide from the hook payload whether the caller is one of the review agents.
# Anyone else (you, other agents) is waved through without running Python, so this can never get in the way
# of normal Bash use, even if python3 or the guard script is missing.
# For a review agent it FAILS CLOSED: if python3 or the script is missing, or the guard crashes, the command
# is blocked (exit code 2 is the only code Claude Code treats as "block").
payload=$(cat)
agents='review-orchestrator|code-review-specialist|security-review-specialist|fork-compatibility-specialist|regression-testing-specialist|performance-specialist|ui-ux-review-specialist'
if ! printf '%s' "$payload" | grep -Eq "\"agent_type\" *: *\"($agents)\""; then
    [ "$REVIEW_GUARD_ALL" = "1" ] || exit 0
fi
here=$(cd "$(dirname "$0")" 2>/dev/null && pwd)
guard="$here/review-readonly-bash.py"
[ -n "$REVIEW_GUARD_SCRIPT" ] && guard="$REVIEW_GUARD_SCRIPT"
if ! command -v python3 >/dev/null 2>&1 || [ ! -f "$guard" ]; then
    echo "Blocked: the review guard cannot run (python3 or $guard is missing), so review agents may not use Bash." >&2
    exit 2
fi
printf '%s' "$payload" | python3 "$guard" || exit 2
