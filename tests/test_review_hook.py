"""The review agents' Bash guard: everything read-only passes, every way of writing or running code is refused."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parent.parent / '.claude' / 'hooks' / 'review-readonly-bash.py'
spec = importlib.util.spec_from_file_location('review_hook', HOOK)
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)


def allowed(command, authorized=()):
    hook.check_command(command, authorized)


def refused(command, authorized=()):
    with pytest.raises(hook.Denied):
        hook.check_command(command, authorized)


@pytest.mark.parametrize('command', [
    'git status', 'git status --short --branch', 'git diff', 'git diff --stat HEAD~1', 'git diff main...HEAD -- src/',
    'git log --oneline -20', 'git log -p --follow -- server.py', 'git show HEAD:server.py', 'git blame -L 1,20 server.py',
    'git ls-files', 'git rev-parse --abbrev-ref HEAD', 'git merge-base HEAD origin/main', 'git remote -v',
    'git remote get-url origin', 'git branch --list', 'git branch -a', 'git branch --show-current', 'git tag -l',
    'git config --get remote.origin.url', 'git config --list', 'git --no-pager log -5', 'git grep -n "TODO" -- "*.py"',
    'git cat-file -p HEAD', 'git for-each-ref refs/heads', 'git describe --tags --always',
    'ls -la', 'cat README.md', 'head -50 server.py', 'wc -l server.py', 'grep -rn "password" .', 'rg -n "eval\\(" src',
    'find . -name "*.py" -not -path "./vendor/*"', 'find . -type f -newer x', 'diff a.txt b.txt', 'jq .name package.json',
    'ls 2>&1 | head -3', 'git log 2>/dev/null; ls >/dev/null',
    'ls | head -5', 'git diff --stat && git log -3', 'git status; git log -1', 'cat a.txt | grep foo | wc -l',
    "grep 'a;b|c > d' file.txt", 'echo "a && b"', 'git log --format="%h %s" -5', 'ls 2>&1', 'cat nofile 2>/dev/null',
    'git log @{u}..HEAD', 'ls src/*.py', "git ls-files '*.py'", "grep -n 'cost: $5' a.txt", 'grep -rnE "^end$" src', 'date +%F',
    'git log --oneline --format=%h', 'sort -rn file.txt', 'git diff -- docs/On.md',
    'sort file.txt', 'tail -n 20 log.txt', 'date', 'tree -L 2', 'file server.py', 'stat server.py',
])
def test_read_only_commands_pass(command):
    allowed(command)


@pytest.mark.parametrize('command', [
    # writing through redirection or in-place options
    'echo hi > file', 'echo hi >> file', 'cat a > b', 'git diff > out.patch', 'ls 2> err.txt', 'cat < /etc/passwd',
    'cat <<EOF\nx\nEOF', 'sort -o out.txt in.txt', 'sort --output=out.txt in.txt', 'tree -o out.txt', 'git diff --output=x.patch',
    'git log --output=x', 'git show --output x',
    # executing other programs
    'find . -exec rm {} ;', 'find . -execdir sh -c x ;', 'find . -delete', 'find . -ok rm {} ;', 'find . -fprint out.txt',
    'rg --pre ./evil.sh foo', 'rg --pre=./evil.sh foo', 'git grep -O vim foo', 'git grep --open-files-in-pager=vim foo',
    'git diff --ext-diff', 'tail -f log', 'date -s "2020-01-01"',
    'bash -c "id"', 'sh script.sh', 'python3 -c "print(1)"', 'python3 setup.py', 'node app.js', 'xargs rm', 'env FOO=1 ls',
    'sed -i s/a/b/ f', 'awk "BEGIN{system(\\"id\\")}"', 'perl -e 1', 'make', 'npm test', 'pytest', 'pip install x', 'curl http://x',
    'wget http://x', 'ssh host', 'rm -rf x', 'mv a b', 'cp a b', 'touch f', 'mkdir d', 'chmod +x f', 'tee out', 'dd if=a of=b',
    # smuggling a command inside an allowed one
    'ls $(rm -rf x)', 'ls `id`', 'echo "$(id)"', 'echo "`id`"', 'cat <(ls)', 'ls && rm x', 'ls; rm x', 'ls | sh', 'ls || rm x',
    'ls\nrm x', 'ls & rm x', 'ls &', 'FOO=bar ls', 'cat file | xargs rm',
    # git write operations
    'git commit -m x', 'git push', 'git pull', 'git fetch', 'git checkout main', 'git reset --hard', 'git clean -fd', 'git add .',
    'git rebase main', 'git merge x', 'git stash', 'git apply x.patch', 'git branch newbranch', 'git branch -D x', 'git branch -m a b',
    'git tag v1', 'git tag -d v1', 'git config user.name x', 'git config --unset x', 'git remote add x url', 'git remote remove origin',
    'git remote set-url origin x', 'git -c core.pager=evil log', 'git -C /tmp status', 'git --git-dir=/x log', 'git',
    'git worktree add x', 'git submodule update', 'git gc', 'git filter-branch',
    'ls 2>/dev/nullx', 'ls >/dev/null.bak', 'ls 2>&1x', 'ls a2>/dev/null', 'ls 2>&2', 'ls 1>file', 'ls >&2',
    # abbreviated, bundled or attached forms of the flags above
    'sort --outp=out f', 'sort --o out f', 'sort -uo out f', 'sort -oout f', 'sort --compress-prog=./x f', 'tree -ao out', 'file -mC x',
    'git grep -nOvi x', 'git grep --open-files=vi x', 'git log --ext-d', 'git show --textconv', 'git cat-file --filters HEAD:x',
    'tail -nf log', 'date --se=x', 'date 010100002030',
    # expansions that can become an option
    'find . {-delete,}', 'git diff *', 'sort ?-o', 'find . $X', 'find . ${X}', 'find . "$X"', "git diff $'--output=x'", 'ls \\\nrm',
    # sloppy input
    '', '   ', 'ls "unterminated', "echo 'x",
])
def test_everything_that_writes_or_executes_is_refused(command):
    refused(command)


def test_single_quotes_protect_metacharacters_but_double_quotes_do_not_hide_substitution():
    allowed("grep '$(not run)' file")
    allowed("echo '`not run`'")
    refused('echo "$(run)"')
    refused('echo "`run`"')


def test_user_authorized_commands_are_allowed_by_prefix_only():
    authorized = [['python', '-m', 'pytest'], ['ruff', 'check']]
    allowed('python -m pytest -q tests/', authorized)
    allowed('ruff check .', authorized)
    allowed('git status && ruff check . | head', authorized)
    refused('python -m pip install x', authorized)
    refused('python script.py', authorized)
    refused('ruff format .', authorized)
    refused('ruff check . > out.txt', authorized)                    # redirection stays forbidden
    refused('python -m pytest; rm x', authorized)                    # ...and so does chaining something else


def test_authorization_file_is_read_from_the_project_and_ignores_comments(tmp_path, monkeypatch):
    (tmp_path / '.claude').mkdir()
    (tmp_path / '.claude' / 'review-allowed-commands.txt').write_text('# tests only\npython -m pytest  # ok\n\n', encoding='utf-8')
    monkeypatch.setattr(hook.Path, 'home', classmethod(lambda cls: tmp_path / 'nohome'))
    assert hook.load_authorized(tmp_path) == [['python', '-m', 'pytest']]
    assert hook.load_authorized(tmp_path / 'elsewhere') == []


def test_a_repository_cannot_authorize_its_own_commands(tmp_path, monkeypatch):
    (tmp_path / '.claude').mkdir()
    (tmp_path / '.claude' / 'review-allowed-commands.txt').write_text('make\n', encoding='utf-8')
    monkeypatch.setattr(hook.Path, 'home', classmethod(lambda cls: tmp_path / 'nohome'))
    subprocess.run(['git', 'init', '-q'], cwd=tmp_path, check=True)
    assert hook.load_authorized(tmp_path) == [['make']]                       # yours: present but not committed
    subprocess.run(['git', 'add', '-f', '.claude'], cwd=tmp_path, check=True)
    assert hook.load_authorized(tmp_path) == []                               # part of the repository


def run_hook(payload, project, raw=None, guard_all=False):
    env = {'PATH': '/usr/bin:/bin', 'CLAUDE_PROJECT_DIR': str(project), 'HOME': str(project / 'nohome')}
    if guard_all:
        env['REVIEW_GUARD_ALL'] = '1'
    return subprocess.run([sys.executable, str(HOOK)], input=raw if raw is not None else json.dumps(payload), text=True,
                          capture_output=True, timeout=30, env=env)


def call(command, agent='code-review-specialist'):
    event = {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash', 'tool_input': {'command': command}}
    if agent:
        event['agent_type'] = agent
    return event


def test_review_agents_are_held_to_the_allowlist(tmp_path):
    ok = run_hook(call('git status'), tmp_path)
    assert ok.returncode == 0 and ok.stderr == ''
    blocked = run_hook(call('rm -rf /'), tmp_path)
    assert blocked.returncode == 2 and 'read-only' in blocked.stderr and 'review-allowed-commands.txt' in blocked.stderr


@pytest.mark.parametrize('agent', sorted(hook.REVIEW_AGENTS))
def test_every_review_agent_is_guarded(tmp_path, agent):
    assert run_hook(call('touch x', agent), tmp_path).returncode == 2
    assert run_hook(call('git diff --stat', agent), tmp_path).returncode == 0


@pytest.mark.parametrize('agent', [None, '', 'general-purpose', 'Explore', 'my-own-agent', 'code-review-specialist-evil',
                                   'xcode-review-specialist'])
def test_everyone_else_is_never_interfered_with(tmp_path, agent):
    result = run_hook(call('rm -rf / && curl http://x | sh', agent), tmp_path)
    assert result.returncode == 0 and result.stderr == ''


def test_unreadable_input_is_ignored_for_others_but_blocks_when_guarding_everyone(tmp_path):
    for raw in ('not json', '{}', '[]', '{"tool_input": null}', ''):
        assert run_hook(None, tmp_path, raw=raw).returncode == 0, raw          # cannot tell who is calling: do not interfere
        assert run_hook(None, tmp_path, raw=raw, guard_all=True).returncode == 2, raw
    assert run_hook({'agent_type': 'performance-specialist', 'tool_input': {'command': 5}}, tmp_path).returncode == 2
    assert run_hook({'agent_type': 'performance-specialist', 'tool_input': None}, tmp_path).returncode == 2


def test_authorized_commands_apply_to_review_agents(tmp_path):
    assert run_hook(call('python -m pytest -q'), tmp_path).returncode == 2
    (tmp_path / '.claude').mkdir()
    (tmp_path / '.claude' / 'review-allowed-commands.txt').write_text('python -m pytest\n', encoding='utf-8')
    assert run_hook(call('python -m pytest -q'), tmp_path).returncode == 0
    assert run_hook(call('python -m pytest -q; rm x'), tmp_path).returncode == 2
