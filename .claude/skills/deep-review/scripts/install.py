#!/usr/bin/env python3
"""Install the multi-agent review system into a user-level Claude Code folder (default ~/.claude).

    python3 install.py                  copy the agents, guard scripts and skill, then validate the result
    python3 install.py --enable-guard   also register the read-only guard in <dest>/settings.json (opt-in)
    python3 install.py --dry-run        show what would happen and change nothing
    python3 install.py --uninstall      remove only what this installer put there (files only if unmodified;
                                        the settings entry only if it is exactly the one --enable-guard added)

Safety: an existing file is never overwritten (it is reported and left alone) and nothing outside the
destination folder is touched. settings.json is never read or written unless you pass --enable-guard
(or --uninstall, to undo it); then it is backed up first, merged rather than replaced, and left alone if it
cannot be parsed. Without the guard registered, the review agents' Bash is limited only by your normal
permission prompts, so --enable-guard is recommended.
"""
import argparse
import importlib.util
import json
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
SOURCE = HERE.parents[3]                                   # the .claude folder this script is part of


def payload():
    """Relative paths of every file that makes up the system."""
    files = sorted((SOURCE / 'agents').glob('*.md'))
    files = [p for p in files if p.name in {'review-orchestrator.md', *(f'{n}.md' for n in specialists())}]
    files += [SOURCE / 'hooks' / 'review-guard.sh', SOURCE / 'hooks' / 'review-readonly-bash.py']
    files += sorted(p for p in (SOURCE / 'skills' / 'deep-review').rglob('*') if p.is_file() and '__pycache__' not in p.parts)
    return [p.relative_to(SOURCE) for p in files]


def specialists():
    spec = importlib.util.spec_from_file_location('review_validate', HERE.parent / 'validate.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SPECIALISTS


def render(relative, dest):
    """The bytes to install for one file: an exact copy."""
    return (SOURCE / relative).read_bytes()


def guard_command(dest):
    return f'sh "{dest / "hooks" / "review-guard.sh"}"'


def guard_entry(dest):
    return {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': guard_command(dest)}]}


def read_settings(path):
    """The parsed settings file ({} if absent). Raises ValueError for a file we cannot safely edit."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except ValueError as error:
        raise ValueError(f'{path} is not valid JSON ({error}); not touching it') from error
    if not isinstance(data, dict) or not isinstance(data.get('hooks', {}), dict):
        raise ValueError(f'{path} does not have the expected shape; not touching it')
    return data


def write_settings(path, data):
    if path.exists():
        backup = path.with_name(f'{path.name}.bak-{time.strftime("%Y%m%d-%H%M%S")}')
        shutil.copy2(path, backup)
        print(f'backed up {path.name} to {backup.name}')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')


def enable_guard(dest, dry_run):
    path = dest / 'settings.json'
    data = read_settings(path)
    entries = data.setdefault('hooks', {}).setdefault('PreToolUse', [])
    if any(e == guard_entry(dest) for e in entries):
        return 'already registered'
    if not dry_run:
        entries.append(guard_entry(dest))
        write_settings(path, data)
    return 'registered the guard'


def disable_guard(dest, dry_run):
    path = dest / 'settings.json'
    try:
        data = read_settings(path)
    except ValueError as error:
        return str(error)
    entries = (data.get('hooks') or {}).get('PreToolUse') or []
    if guard_entry(dest) not in entries:
        return 'no entry added by this installer'
    if not dry_run:
        entries.remove(guard_entry(dest))
        if not entries:
            del data['hooks']['PreToolUse']
        if not data['hooks']:
            del data['hooks']
        write_settings(path, data)
    return 'removed the guard entry'


def install(dest, dry_run):
    installed, skipped = [], []
    for relative in payload():
        target = dest / relative
        data = render(relative, dest)
        if target.exists():
            skipped.append((relative, 'already installed, identical' if target.read_bytes() == data
                            else 'exists and differs: left untouched'))
            continue
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            if relative.suffix == '.py':
                target.chmod(0o755)
        installed.append(relative)
    return installed, skipped


def uninstall(dest, dry_run):
    removed, kept = [], []
    for relative in payload():
        target = dest / relative
        if not target.exists():
            continue
        if target.read_bytes() != render(relative, dest):
            kept.append((relative, 'modified since install: left in place'))
            continue
        if not dry_run:
            target.unlink()
        removed.append(relative)
    if not dry_run:                                        # tidy folders we emptied, never anything else
        for folder in sorted({(dest / r).parent for r in removed}, key=lambda p: len(p.parts), reverse=True):
            try:
                folder.rmdir()
            except OSError:
                pass
    return removed, kept


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--dest', type=Path, default=Path.home() / '.claude', help='default: ~/.claude')
    parser.add_argument('--enable-guard', action='store_true', help='also register the read-only guard in <dest>/settings.json')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--uninstall', action='store_true')
    args = parser.parse_args()
    dest = args.dest.expanduser().resolve()
    if dest == SOURCE:
        parser.error('the destination is the folder this system already lives in')
    prefix = '[dry run] ' if args.dry_run else ''
    if args.uninstall:
        removed, kept = uninstall(dest, args.dry_run)
        for r in removed:
            print(f'{prefix}removed   {r}')
        for r, why in kept:
            print(f'{prefix}kept      {r}  ({why})')
        print(f'\n{prefix}{len(removed)} removed, {len(kept)} left in place. settings.json: {disable_guard(dest, args.dry_run)}.')
        return 0
    installed, skipped = install(dest, args.dry_run)
    for r in installed:
        print(f'{prefix}installed {r}')
    for r, why in skipped:
        print(f'{prefix}skipped   {r}  ({why})')
    print(f'\n{prefix}{len(installed)} installed, {len(skipped)} skipped.')
    if args.enable_guard:
        try:
            print(f'{prefix}settings.json: {enable_guard(dest, args.dry_run)}')
        except ValueError as error:
            print(f'ERROR    {error}')
            return 1
    else:
        print('settings.json was not touched. The read-only guard is NOT enabled; run again with --enable-guard to register it.')
    if args.dry_run:
        return 0
    sys.path.insert(0, str(HERE.parent))
    import validate
    report = validate.validate(dest, include_home=False, require_guard=args.enable_guard)
    for line in report.errors:
        print(f'ERROR    {line}')
    for line in report.warnings:
        print(f'warning  {line}')
    print('validation of the installed copy:', 'passed' if not report.errors else f'{len(report.errors)} problem(s)')
    print('Restart Claude Code (or start a new session) so it picks up the new agents and skill.')
    return 1 if report.errors else 0


if __name__ == '__main__':
    sys.exit(main())
