#!/usr/bin/env python3
"""PreToolUse hook that keeps the review agents' Bash tool read-only.

Registered in settings (`hooks.PreToolUse`, matcher `Bash`) through review-guard.sh. Claude Code passes the
tool call as JSON on stdin, including `agent_type` when the caller is an agent. For one of the review
agents this exits 2 (blocking the call, reason on stderr) unless every command in the line is on a short
allowlist of read-only commands. For any other caller (you, or another agent) it does nothing and exits 0.
Set REVIEW_GUARD_ALL=1 to enforce for every caller, which is how the tests exercise it.

What is refused, on purpose: redirection to files, command substitution, backgrounding, any
command that is not on the list, and flags that make an otherwise read-only command write or run
something (find -exec/-delete, git --output, rg --pre, sort -o, ...).

Running tests, builds or linters executes repository code, so it is never allowed by default. To
authorize a command, add it (one prefix per line) to `.claude/review-allowed-commands.txt` in the
project or `~/.claude/review-allowed-commands.txt`; `#` starts a comment. A project file that is committed to the
repository is ignored, so a repository under review cannot authorize its own commands. Example line:
    python -m pytest
"""
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

# --------------------------------------------------------------------------- allowlist
PLAIN = {
    'ls', 'pwd', 'cat', 'head', 'tail', 'wc', 'file', 'stat', 'du', 'tree', 'which', 'type', 'echo', 'printf',
    'grep', 'egrep', 'fgrep', 'rg', 'find', 'diff', 'cmp', 'jq', 'basename', 'dirname', 'realpath', 'readlink',
    'date', 'nl', 'tac', 'cut', 'tr', 'column', 'sort', 'sha256sum', 'sha1sum', 'md5sum', 'true', 'false',
}
GIT_READ = {
    'status', 'diff', 'log', 'show', 'blame', 'ls-files', 'ls-tree', 'rev-parse', 'rev-list', 'merge-base',
    'describe', 'shortlog', 'cat-file', 'grep', 'diff-tree', 'name-rev', 'for-each-ref', 'count-objects',
    'show-ref', 'check-ignore', 'whatchanged', 'range-diff', 'cherry',
}
# Flags that turn an allowed command into a writer or an executor. Matched as exact or `flag=value`; long flags also
# match any abbreviation (`--outp`), because GNU tools and git accept those.
DENY_FLAGS = {
    'find': {'-exec', '-execdir', '-ok', '-okdir', '-delete', '-fprint', '-fprint0', '-fprintf', '-fls'},
    'rg': {'--pre', '--pre-glob', '--hostname-bin'},
    'sort': {'-o', '--output', '--compress-program'},
    'tree': {'-o'},
    'tail': {'-f', '-F', '--follow'},
    'date': {'-s', '--set'},
    'file': {'-C', '--compile'},
    'git': {'--output', '--ext-diff', '-O', '--open-files-in-pager', '--exec', '--upload-pack', '--textconv', '--filters'},
}
# The same flags bundled with others or with their value attached: `sort -uo out`, `git grep -nOvi x`.
DENY_BUNDLES = {'sort': 'o', 'tree': 'o', 'file': 'C', 'tail': 'fF', 'date': 's', 'git grep': 'O'}
GIT_BRANCH_OK = {'--list', '-l', '-a', '--all', '-r', '--remotes', '-v', '-vv', '--verbose', '--show-current',
                 '--contains', '--merged', '--no-merged', '--sort', '--format'}
GIT_TAG_OK = {'-l', '--list', '-n', '--sort', '--format', '--contains', '--points-at', '--merged', '--no-merged'}
GIT_CONFIG_OK = {'--get', '--get-all', '--get-regexp', '--list', '-l', '--show-origin', '--local', '--global', '--system'}
GIT_REMOTE_OK = {'-v', '--verbose', 'get-url'}
GIT_GLOBAL_OK = {'--no-pager', '--no-optional-locks', '--no-replace-objects'}
SAFE_REDIRECTS = ('2>&1', '2>/dev/null', '>/dev/null', '&>/dev/null')
SEPARATORS = ('&&', '||', ';', '|', '\n')


class Denied(Exception):
    pass


# ----------------------------------------------------------------------------- parsing
def safe_redirect(command, i):
    """The harmless redirection (2>&1, >/dev/null, ...) starting at i, or None. It must be a whole word:
    `2>/dev/nullx` writes a file, so a match that is followed by more text does not count."""
    for candidate in SAFE_REDIRECTS:
        if command.startswith(candidate, i):
            end = i + len(candidate)
            if end == len(command) or command[end].isspace() or command[end] in ';|&':
                if i == 0 or command[i - 1].isspace():
                    return candidate
    return None


def split_segments(command):
    """Split a shell line into simple commands, refusing anything that could hide a write or an
    execution (substitution, redirection, backgrounding). Quote-aware."""
    segments, current, quote, i, n = [], [], None, 0, len(command)
    while i < n:
        c = command[i]
        if quote == "'":
            current.append(c)
            quote = None if c == "'" else quote
            i += 1
            continue
        if command.startswith('\\\n', i):
            raise Denied('line continuations are not allowed')
        if c == '\\' and i + 1 < n:
            current.append(command[i:i + 2])
            i += 2
            continue
        if c == '`' or command.startswith(('$(', '<(', '>('), i):
            raise Denied('command substitution is not allowed')
        if c == '$' and i + 1 < n and (command[i + 1].isalnum() or command[i + 1] in '_{@*#?!$-' or (not quote and command[i + 1] in '\'"')):
            raise Denied('shell variables are not allowed, because they can expand to an option; use single quotes for a literal $')
        if quote == '"':
            current.append(c)
            quote = None if c == '"' else quote
            i += 1
            continue
        # Expansions that could turn into an option: {-delete,} or a file named --output=x
        if c == '{' and not (i and command[i - 1] == '@'):
            raise Denied('brace expansion is not allowed; quote it')
        if c in '*?[' and (i == 0 or command[i - 1].isspace()):
            raise Denied('a pattern at the start of a word is not allowed; quote it or start it with ./')
        if c in ('"', "'"):
            quote = c
            current.append(c)
            i += 1
            continue
        safe = safe_redirect(command, i)
        if safe:
            i += len(safe)
            continue
        if c in '<>' or (c == '&' and not command.startswith('&&', i)):
            if c == '&':
                raise Denied('background execution (&) is not allowed')
            raise Denied('redirection and heredocs are not allowed; use the Read tool')
        sep = next((s for s in SEPARATORS if command.startswith(s, i)), None)
        if sep:
            segments.append(''.join(current))
            current = []
            i += len(sep)
            continue
        current.append(c)
        i += 1
    if quote:
        raise Denied('unterminated quote')
    segments.append(''.join(current))
    return [s.strip() for s in segments if s.strip()]


def flag_hit(args, banned, bundled=''):
    for arg in args:
        if arg == '--':
            break
        base = arg.split('=', 1)[0]
        if base in banned or (len(base) > 2 and base.startswith('-O') and '-O' in banned):
            return base
        if len(base) > 2 and base.startswith('--') and any(flag.startswith(base) for flag in banned):
            return base
        if bundled and re.match(rf'-[^-]*[{bundled}]', arg):
            return base
    return None


def check_git(args):
    rest = list(args)
    while rest and rest[0].startswith('-'):
        if rest[0] not in GIT_GLOBAL_OK:
            raise Denied(f'git option {rest[0]} is not allowed before the subcommand')
        rest.pop(0)
    if not rest:
        raise Denied('git with no subcommand')
    sub, tail = rest[0], rest[1:]
    bad = flag_hit(tail, DENY_FLAGS['git'], DENY_BUNDLES.get(f'git {sub}', ''))
    if bad:
        raise Denied(f'git {sub} {bad} can write or run programs')
    if sub in GIT_READ:
        return
    only = {'branch': GIT_BRANCH_OK, 'tag': GIT_TAG_OK, 'config': GIT_CONFIG_OK, 'remote': GIT_REMOTE_OK}.get(sub)
    if only is None:
        raise Denied(f'git {sub} is not on the read-only list')
    flags = [a for a in tail if a.startswith('-')] if sub != 'remote' else [a for a in tail if a.startswith('-') or a == 'get-url']
    positional = [a for a in tail if not a.startswith('-')]
    if sub == 'remote':
        if positional and positional[0] != 'get-url':
            raise Denied('git remote is limited to -v and get-url')
    elif sub in ('branch', 'tag') and positional and not any(f in ('--contains', '--merged', '--no-merged', '--list', '-l',
                                                                     '--points-at', '--sort', '--format') for f in flags):
        raise Denied(f'git {sub} <name> would create something; only listing is allowed')
    elif sub == 'config' and not flags:
        raise Denied('git config needs --get or --list (reading only)')
    unknown = [f for f in flags if f.split('=', 1)[0] not in only]
    if unknown:
        raise Denied(f'git {sub} {unknown[0]} is not on the read-only list')


def check_segment(segment, authorized):
    try:
        argv = shlex.split(segment)
    except ValueError as error:
        raise Denied(f'cannot parse command: {error}') from error
    if not argv:
        return
    if '=' in argv[0] and not argv[0].startswith(('-', '/', '.')):
        raise Denied('inline environment assignments are not allowed')
    if any(argv[:len(prefix)] == prefix for prefix in authorized):
        return
    name = os.path.basename(argv[0]) if '/' not in argv[0] else None
    if name is None or (name not in PLAIN and name != 'git'):
        raise Denied(f'{argv[0]!r} is not on the read-only allowlist')
    if name == 'git':
        return check_git(argv[1:])
    bad = flag_hit(argv[1:], DENY_FLAGS.get(name, set()), DENY_BUNDLES.get(name, ''))
    if bad:
        raise Denied(f'{name} {bad} can write or run programs')
    if name == 'date' and any(not a.startswith(('+', '-')) for a in argv[1:]):
        raise Denied('date with a value can set the clock')


def is_committed(path):
    """True unless git clearly says the file is not tracked (or this is not a repository)."""
    try:
        done = subprocess.run(['git', 'ls-files', '--error-unmatch', '--', path.name], cwd=path.parent, capture_output=True, timeout=10)
    except FileNotFoundError:
        return False
    except (OSError, subprocess.SubprocessError):
        return True
    return done.returncode == 0


def load_authorized(project_dir):
    """Command prefixes the user has explicitly authorized (see the module docstring)."""
    found = []
    for base in (Path(project_dir) / '.claude', Path.home() / '.claude'):
        path = base / 'review-allowed-commands.txt'
        if base != Path.home() / '.claude' and path.is_file() and is_committed(path):
            continue                                # supplied by the repository, not by the user
        try:
            lines = path.read_text(encoding='utf-8').splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.split('#', 1)[0].strip()
            if line:
                try:
                    found.append(shlex.split(line))
                except ValueError:
                    continue
    return found


def check_command(command, authorized=()):
    """Raise Denied unless the whole command line is read-only (or user-authorized)."""
    if not isinstance(command, str) or not command.strip():
        raise Denied('empty command')
    for segment in split_segments(command):
        check_segment(segment, authorized)


REVIEW_AGENTS = {
    'review-orchestrator', 'code-review-specialist', 'security-review-specialist', 'fork-compatibility-specialist',
    'regression-testing-specialist', 'performance-specialist', 'ui-ux-review-specialist',
}


def main():
    try:
        event = json.loads(sys.stdin.read())
    except ValueError:
        event = None
    agent = event.get('agent_type') if isinstance(event, dict) else None
    if agent not in REVIEW_AGENTS and os.environ.get('REVIEW_GUARD_ALL') != '1':
        return 0                                    # not one of ours: never interfere with anyone else's Bash
    try:
        command = (event.get('tool_input') or {}).get('command')
        project = os.environ.get('CLAUDE_PROJECT_DIR') or os.getcwd()
        check_command(command, load_authorized(project))
    except Denied as error:
        sys.stderr.write(
            f'Blocked: review agents are read-only ({error}). Use Read/Grep/Glob for files. To run a test, build or '
            'lint command, ask the user to approve it by adding its prefix to .claude/review-allowed-commands.txt.\n')
        return 2
    except Exception as error:                      # anything unexpected: a review agent is blocked, never waved through
        sys.stderr.write(f'Blocked: the review guard could not check this command ({type(error).__name__}).\n')
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
