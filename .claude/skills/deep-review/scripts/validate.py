#!/usr/bin/env python3
"""Validate the multi-agent review system: frontmatter, names, references, permissions, shared text.

    python3 validate.py                 check the project copy this script lives in
    python3 validate.py --root ~/.claude    check a global install
    python3 validate.py --sync          rewrite the shared standards block in every agent from
                                        references/review-standards.md (edits only our own agent files)

Exit status is 0 when there are no errors. Warnings (for example a possible name conflict with
another agent) never fail the run. Uses only the standard library.
"""
import argparse
import json
import re
import sys
from pathlib import Path

SPECIALISTS = {
    'code-review-specialist': 'CR', 'security-review-specialist': 'SEC', 'fork-compatibility-specialist': 'FORK',
    'regression-testing-specialist': 'REG', 'performance-specialist': 'PERF', 'ui-ux-review-specialist': 'UX',
}
ORCHESTRATOR = 'review-orchestrator'
SKILL = 'deep-review'
HOOK_FILE = 'review-readonly-bash.py'
GUARD_FILE = 'review-guard.sh'
WRITE_TOOLS = {'Edit', 'Write', 'NotebookEdit', 'MultiEdit'}
ALLOWED_AGENT_TOOLS = {'Read', 'Grep', 'Glob', 'Bash'}                  # all a specialist may use
ALLOWED_MODELS = {'inherit', 'sonnet', 'opus', 'haiku', 'best', 'sonnet[1m]', 'opus[1m]'}
SAFE_PERMISSION_MODES = {'default', 'plan'}
READ_ONLY_GIT = {'status', 'diff', 'log', 'show', 'remote', 'branch', 'rev-parse', 'merge-base', 'ls-files', 'blame',
                 'ls-tree', 'describe', 'shortlog', 'rev-list', 'cat-file', 'grep'}
BEGIN = '<!-- BEGIN review-standards'
END = '<!-- END review-standards -->'


# ------------------------------------------------------------------------- parsing
def parse_frontmatter(text):
    """Return (fields, body). Scalars become strings; an indented block under a bare key is kept as text."""
    if not text.startswith('---\n'):
        raise ValueError('no frontmatter (file must start with ---)')
    head, sep, body = text[4:].partition('\n---\n')
    if not sep:
        raise ValueError('frontmatter is not closed with ---')
    try:                                    # when PyYAML is installed, also require that a real YAML parser accepts it
        import yaml
    except ImportError:
        yaml = None
    if yaml is not None:
        try:
            if not isinstance(yaml.safe_load(head), dict):
                raise ValueError('frontmatter is not a YAML mapping')
        except yaml.YAMLError as error:
            raise ValueError(f'not valid YAML: {str(error).splitlines()[0]}') from error
    fields, key = {}, None
    for line in head.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if line[0] in ' \t':
            if key is None:
                raise ValueError(f'indented line outside a block: {line!r}')
            fields[key] = (fields[key] + '\n' + line) if isinstance(fields[key], str) else line
            continue
        match = re.fullmatch(r'([A-Za-z][\w-]*):\s*(.*)', line)
        if not match:
            raise ValueError(f'cannot read frontmatter line: {line!r}')
        key, value = match[1], match[2].strip()
        if key in fields:
            raise ValueError(f'duplicate frontmatter key {key!r}')
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
            value = value[1:-1]
        elif value and (': ' in value or ' #' in value or value[0] in '[{&*!|>%@`' or value.endswith(':')):
            # A plain (unquoted) YAML scalar cannot contain ': ' or ' #' or start with these characters.
            raise ValueError(f'value of {key!r} is not valid unquoted YAML; wrap it in double quotes')
        fields[key] = value
    return fields, body


def split_tools(value):
    """Split 'A, B(x, y), C' on top-level commas."""
    items, depth, current = [], 0, ''
    for char in value:
        depth += char == '('
        depth -= char == ')'
        if char == ',' and depth == 0:
            items.append(current.strip())
            current = ''
        else:
            current += char
    if current.strip():
        items.append(current.strip())
    return items


# ------------------------------------------------------------------------- checks
class Report:
    def __init__(self):
        self.errors, self.warnings, self.passed = [], [], []

    def error(self, message):
        self.errors.append(message)

    def warn(self, message):
        self.warnings.append(message)

    def ok(self, message):
        self.passed.append(message)


def standards_text(root):
    return (root / 'skills' / SKILL / 'references' / 'review-standards.md').read_text(encoding='utf-8').strip()


def standards_block(body):
    start, end = body.find(BEGIN), body.find(END)
    if start < 0 or end < start:
        return None
    first_line_end = body.index('\n', start)
    return body[first_line_end + 1:end].strip()


def sync_standards(root):
    """Rewrite the shared block in our own agent files. Returns the names of the files that changed."""
    shared, changed = standards_text(root), []
    for name in [*SPECIALISTS, ORCHESTRATOR]:
        path = root / 'agents' / f'{name}.md'
        if not path.exists():
            continue
        text = path.read_text(encoding='utf-8')
        start, end = text.find(BEGIN), text.find(END)
        if start < 0 or end < start:
            continue
        marker_end = text.index('\n', start)
        updated = text[:marker_end + 1] + shared + '\n' + text[end:]
        if updated != text:
            path.write_text(updated, encoding='utf-8')
            changed.append(path.name)
    return changed


def check_agent(root, name, report, orchestrator=False):
    path = root / 'agents' / f'{name}.md'
    label = f'agents/{name}.md'
    if not path.exists():
        report.error(f'{label}: file is missing')
        return None
    try:
        fields, body = parse_frontmatter(path.read_text(encoding='utf-8'))
    except ValueError as error:
        report.error(f'{label}: {error}')
        return None
    if fields.get('name') != name:
        report.error(f'{label}: name is {fields.get("name")!r}, expected {name!r} (it must match the file name)')
    if not re.fullmatch(r'[a-z][a-z0-9-]{0,63}', fields.get('name', '')):
        report.error(f'{label}: name must be lowercase letters, digits and hyphens')
    description = fields.get('description', '')
    if not description or '\n' in description:
        report.error(f'{label}: description is required and must be a single line')
    elif len(description) < 60:
        report.warn(f'{label}: description is very short; delegation relies on it')
    model = fields.get('model', 'inherit')
    if model not in ALLOWED_MODELS and not model.startswith('claude-'):
        report.error(f'{label}: invalid model {model!r}')
    mode = fields.get('permissionMode')
    if mode and mode not in SAFE_PERMISSION_MODES:
        report.error(f'{label}: permissionMode {mode!r} would weaken permissions; remove it')
    tools = split_tools(fields.get('tools', ''))
    denied = set(split_tools(fields.get('disallowedTools', '')))
    if not tools:
        report.error(f'{label}: tools must be listed explicitly (an omitted list inherits every tool, including writers)')
    for tool in tools:
        base = tool.split('(')[0]
        if base in WRITE_TOOLS:
            report.error(f'{label}: lists write tool {base}')
        if base == 'Agent' and not orchestrator:
            report.error(f'{label}: specialists must not launch other agents')
        if base not in ALLOWED_AGENT_TOOLS and base != 'Agent':
            report.error(f'{label}: tool {base!r} is not allowed for review agents')
    if not WRITE_TOOLS - {'MultiEdit'} <= denied:
        report.error(f'{label}: disallowedTools must include Edit, Write and NotebookEdit')
    if {t.split("(")[0] for t in tools} & denied:
        report.error(f'{label}: a tool is both allowed and disallowed')
    if not orchestrator:        # the orchestrator reads review-standards.md itself instead of embedding a copy
        shared = standards_block(body)
        if shared is None:
            report.error(f'{label}: shared standards block markers are missing')
        elif shared != standards_text(root):
            report.error(f'{label}: shared standards block is out of date (run validate.py --sync)')
    if not orchestrator:
        prefix = SPECIALISTS[name]
        if f'`{prefix}-`' not in body:
            report.error(f'{label}: does not declare its finding prefix `{prefix}-`')
        for heading in ('## You own', '## Method'):
            if heading not in body:
                report.error(f'{label}: missing section {heading!r}')
    return fields


def check_orchestrator(root, fields, report):
    if fields is None:
        return
    listed = re.search(r'Agent\(([^)]*)\)', fields.get('tools', ''))
    names = {n.strip() for n in listed[1].split(',')} if listed else set()
    if names != set(SPECIALISTS):
        report.error(f'agents/{ORCHESTRATOR}.md: Agent(...) lists {sorted(names)}; expected exactly {sorted(SPECIALISTS)}')
    body = (root / 'agents' / f'{ORCHESTRATOR}.md').read_text(encoding='utf-8')
    for name in SPECIALISTS:
        if name not in body.split('---', 2)[2]:
            report.error(f'agents/{ORCHESTRATOR}.md: body does not mention {name}')
    for needed in ('references/orchestration.md', 'routing.md', 'report-template.md'):
        if needed not in body:
            report.error(f'agents/{ORCHESTRATOR}.md: does not point at {needed}')


def check_skill(root, report):
    folder = root / 'skills' / SKILL
    path = folder / 'SKILL.md'
    if not path.exists():
        report.error(f'skills/{SKILL}/SKILL.md is missing')
        return
    try:
        fields, body = parse_frontmatter(path.read_text(encoding='utf-8'))
    except ValueError as error:
        report.error(f'skills/{SKILL}/SKILL.md: {error}')
        return
    if fields.get('name') != SKILL:
        report.error(f'skills/{SKILL}/SKILL.md: name must be {SKILL!r}')
    if not fields.get('description'):
        report.error(f'skills/{SKILL}/SKILL.md: description is required')
    if fields.get('disable-model-invocation') != 'true':
        report.warn('SKILL.md: disable-model-invocation is not true, so Claude may start a costly multi-agent review on its own')
    for tool in split_tools(fields.get('allowed-tools', '')):
        base = tool.split('(')[0]
        if base in WRITE_TOOLS:
            report.error(f'SKILL.md: allowed-tools grants write tool {base}')
        if base == 'Bash':
            match = re.fullmatch(r'Bash\(git ([a-z-]+):\*\)', tool)
            if not match or match[1] not in READ_ONLY_GIT:
                report.error(f'SKILL.md: Bash permission {tool!r} is not a read-only git command')
    for name in SPECIALISTS:
        if name not in body:
            report.error(f'SKILL.md: does not mention {name}')
    for reference in ('orchestration.md', 'routing.md', 'report-template.md', 'review-standards.md'):
        if f'references/{reference}' not in body:
            report.error(f'SKILL.md: does not reference references/{reference}')
        if not (folder / 'references' / reference).exists():
            report.error(f'skills/{SKILL}/references/{reference} is missing')
    for referenced in re.findall(r'`references/([\w.-]+)`', body):
        if not (folder / 'references' / referenced).exists():
            report.error(f'SKILL.md refers to references/{referenced}, which does not exist')
    routing = (folder / 'references' / 'routing.md')
    if routing.exists():
        text = routing.read_text(encoding='utf-8')
        for display in ('UI/UX', 'Security', 'Code Review', 'Regression', 'Performance', 'Fork Compatibility'):
            if display not in text:
                report.error(f'references/routing.md: never mentions {display}')


def guard_registered(root):
    """True when a settings file next to `root` registers the review guard as a PreToolUse Bash hook."""
    for name in ('settings.json', 'settings.local.json'):
        try:
            data = json.loads((root / name).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        for entry in (data.get('hooks') or {}).get('PreToolUse') or []:
            if isinstance(entry, dict) and entry.get('matcher') in ('Bash', '*', '', None):
                if any(GUARD_FILE in str(h.get('command', '')) for h in entry.get('hooks') or [] if isinstance(h, dict)):
                    return True
    return False


def check_guard(root, report, require_guard):
    """The read-only guard is what actually enforces read-only Bash, so it must exist, agree with the agents, and be registered."""
    wrapper, script = root / 'hooks' / GUARD_FILE, root / 'hooks' / HOOK_FILE
    for path in (wrapper, script):
        if not path.exists():
            report.error(f'hooks/{path.name} is missing')
    if wrapper.exists() and script.exists():
        names = set(SPECIALISTS) | {ORCHESTRATOR}
        shell = re.search(r"agents='([^']*)'", wrapper.read_text(encoding='utf-8'))
        python = re.search(r'REVIEW_AGENTS = \{(.*?)\}', script.read_text(encoding='utf-8'), re.S)
        if not shell or set(shell[1].split('|')) != names:
            report.error(f'hooks/{GUARD_FILE}: its agent list does not match the review agents')
        if not python or set(re.findall(r"'([a-z-]+)'", python[1])) != names:
            report.error(f'hooks/{HOOK_FILE}: REVIEW_AGENTS does not match the review agents')
    if guard_registered(root):
        report.ok('the read-only guard is registered in settings')
    elif require_guard:
        report.error(f'the read-only guard is not registered: settings.json needs a PreToolUse "Bash" hook running hooks/{GUARD_FILE}')
    else:
        report.warn(f'the read-only guard is NOT enabled in {root}/settings.json: review agents are limited only by your normal '
                    'permission prompts until you enable it (install.py --enable-guard, or see docs/multi-agent-review.md)')


def check_conflicts(root, report, include_home):
    """Same agent or skill name defined somewhere else would shadow, or be shadowed by, ours."""
    ours = {f'{n}.md' for n in [*SPECIALISTS, ORCHESTRATOR]}
    places = [root.parent / '.claude'] if root.name != '.claude' else []
    if include_home:
        places.append(Path.home() / '.claude')
    for place in places:
        if place.resolve() == root.resolve():
            continue
        agents = place / 'agents'
        if agents.is_dir():
            for file in agents.glob('*.md'):
                if file.name in ours:
                    report.warn(f'name conflict: {file} defines the same agent as this system; one will shadow the other')
        if (place / 'skills' / SKILL).exists():
            report.warn(f'name conflict: {place / "skills" / SKILL} already exists; one will shadow the other')
    extras = [p for p in (root / 'agents').glob('*.md') if p.name not in ours]
    for extra in extras:
        report.ok(f'left alone: your own agent agents/{extra.name}')


def check_prefixes(report):
    if len(set(SPECIALISTS.values())) != len(SPECIALISTS):
        report.error('finding prefixes are not unique')


def validate(root, include_home=True, require_guard=True):
    root = Path(root)
    report = Report()
    check_prefixes(report)
    if not (root / 'skills' / SKILL / 'references' / 'review-standards.md').exists():
        report.error('references/review-standards.md is missing')
        return report
    for name in SPECIALISTS:
        check_agent(root, name, report)
    check_orchestrator(root, check_agent(root, ORCHESTRATOR, report, orchestrator=True), report)
    check_skill(root, report)
    check_guard(root, report, require_guard)
    check_conflicts(root, report, include_home)
    if not report.errors:
        report.ok(f'{len(SPECIALISTS)} specialists, the orchestrator and the {SKILL} skill are consistent')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[3],
                        help='the .claude folder to check (default: the one this script is in)')
    parser.add_argument('--sync', action='store_true', help='rewrite the shared standards block in the agent files')
    parser.add_argument('--no-home', action='store_true', help='do not look for conflicts in ~/.claude')
    parser.add_argument('--no-require-guard', action='store_true', help='report a missing guard registration as a warning (global installs)')
    args = parser.parse_args()
    root = args.root.expanduser()
    if args.sync:
        if not (root / 'skills' / SKILL / 'references' / 'review-standards.md').exists():
            print(f'ERROR    cannot sync: {root}/skills/{SKILL}/references/review-standards.md is missing')
            return 1
        changed = sync_standards(root)
        print('synced standards block in: ' + (', '.join(changed) if changed else 'nothing to change'))
    report = validate(root, include_home=not args.no_home, require_guard=not args.no_require_guard)
    for line in report.passed:
        print(f'ok       {line}')
    for line in report.warnings:
        print(f'warning  {line}')
    for line in report.errors:
        print(f'ERROR    {line}')
    print(f'\n{len(report.errors)} error(s), {len(report.warnings)} warning(s)')
    return 1 if report.errors else 0


if __name__ == '__main__':
    sys.exit(main())
