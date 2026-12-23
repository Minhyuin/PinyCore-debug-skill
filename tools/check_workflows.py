#!/usr/bin/env python
"""Sanity-check the workflow files without a YAML parser.

PyYAML is not a dependency of this repository (nothing here is), and a workflow that fails to
parse costs a confusing red X on the very first push. This does what a parser would do for the
parts that actually break: every workflow must be present, name its triggers, declare jobs, and
pin actions to a version rather than a moving branch. Every YAML file under .github/ is also
scanned for a key that appears twice in one mapping: js-yaml (which actions/labeler uses) rejects
that with "duplicated mapping key", while PyYAML and GitHub's own workflow parser keep the last
value silently, so it only shows up when the action runs.

    python -X utf8 tools/check_workflows.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github' / 'workflows'

# Every workflow this repository is supposed to have. PinyCore's set has no analogue for `cd.yml`
# (a firmware build) or `request.yml`/`auto_assign.yml` (reviewer rotation across a team), so the
# expectation is written down here rather than inferred from whatever is on disk.
EXPECTED = ('ci.yml', 'labeler.yml', 'release.yml')

# A block-mapping key (any "- " sequence markers already removed): a plain or quoted key and a
# colon that ends the line or is followed by a space. Flow mappings (`{a: 1}`) are not looked into.
_KEY = re.compile(r"""(?P<key>"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^\s#'"{}\[\],&*!|>%@`-][^#]*?|-[^\s#][^#]*?)"""
                  r"""[ \t]*:(?:[ \t]+(?P<value>.*))?$""")
_DASHES = re.compile(r'(?:-(?:[ \t]+|$))+')
_BLOCK_SCALAR = re.compile(r'[|>][-+0-9]*$')


def _strip_comment(line):
    """Drop a trailing `# comment`, leaving a `#` inside quotes or glued to a word alone."""
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in '"\'' and (i == 0 or line[i - 1] in ' \t[{,:-'):
            quote = ch
        elif ch == '#' and (i == 0 or line[i - 1] in ' \t'):
            return line[:i].rstrip()
    return line.rstrip()


def _bracket_depth(text):
    depth, quote = 0, None
    for ch in text:
        if quote:
            if ch == quote:
                quote = None
        elif ch in '"\'':
            quote = ch
        elif ch in '[{':
            depth += 1
        elif ch in ']}':
            depth -= 1
    return depth


def _unquote(key):
    if len(key) >= 2 and key[0] == key[-1] == "'":
        return key[1:-1].replace("''", "'")
    if len(key) >= 2 and key[0] == key[-1] == '"':
        return key[1:-1]
    return key


def duplicate_keys(text):
    """Return (line, key, first_line) for every key repeated within one block mapping.

    Not a YAML parser: it follows indentation, which is all the block style used under .github/
    relies on. Block scalars (`run: |`) are skipped whole, so a script inside one is never read
    as keys, and so are continuation lines of a flow collection spread over several lines.
    """
    found = []
    scopes = []            # [(indent, {key: first line})], innermost last
    block_indent = None    # set while inside a block scalar: the indent of the line that opened it
    depth = 0              # open [ / { carried over from earlier lines
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.expandtabs()
        if block_indent is not None:
            if not line.strip() or len(line) - len(line.lstrip()) > block_indent:
                continue
            block_indent = None
        content = _strip_comment(line)
        if not content.strip():
            continue
        if depth > 0:
            depth = max(depth + _bracket_depth(content), 0)
            continue
        if content.strip() in ('---', '...'):
            scopes = []
            continue
        indent = len(content) - len(content.lstrip())
        body = content[indent:]
        dashes = _DASHES.match(body)
        if dashes:
            # A sequence item closes every mapping nested deeper than its dash; whatever follows
            # the dash is the first key of a new, empty mapping.
            scopes = [scope for scope in scopes if scope[0] <= indent]
            indent += dashes.end()
            body = body[dashes.end():]
            if not body:
                continue
            scopes.append((indent, {}))
        match = _KEY.match(body)
        if not match:
            depth = max(_bracket_depth(body), 0)
            continue
        scopes = [scope for scope in scopes if scope[0] <= indent]
        if not scopes or scopes[-1][0] < indent:
            scopes.append((indent, {}))
        key = _unquote(match.group('key').strip())
        keys = scopes[-1][1]
        if key in keys:
            found.append((number, key, keys[key]))
        else:
            keys[key] = number
        value = (match.group('value') or '').strip()
        if _BLOCK_SCALAR.match(value):
            block_indent = indent
        else:
            depth = max(_bracket_depth(value), 0)
    return found


def check_duplicate_keys(path, failures):
    text = path.read_text(encoding='utf-8')
    name = path.relative_to(ROOT).as_posix()
    for number, key, first in duplicate_keys(text):
        failures.append(f'{name}:{number}: duplicated mapping key {key!r} '
                        f'(first defined on line {first})')


def main():
    failures = []
    names = sorted(path.name for path in WORKFLOWS.glob('*.yml'))
    for expected in EXPECTED:
        if expected not in names:
            failures.append(f'.github/workflows/{expected} is missing')
    print('workflows present: ' + ', '.join(names))

    for path in sorted(WORKFLOWS.glob('*.yml')):
        text = path.read_text(encoding='utf-8')
        for key in ('name:', 'on:', 'jobs:'):
            if not re.search(r'^' + re.escape(key), text, re.MULTILINE):
                failures.append(f'{path.name}: no top-level {key!r}')
        if 'permissions:' not in text:
            failures.append(f'{path.name}: declares no permissions block')
        for match in re.finditer(r'uses:\s*(\S+)', text):
            action = match.group(1)
            if '@' not in action:
                failures.append(f'{path.name}: action {action!r} is not pinned to a version')
            elif re.search(r'@(main|master|HEAD)$', action):
                failures.append(f'{path.name}: action {action!r} tracks a moving branch')
        if 'pull_request_target' in text:
            # Nothing here needs the privileged trigger, and it is the classic way a public
            # repository leaks a token to a fork.
            failures.append(f'{path.name}: uses pull_request_target, which this repo does not need')
        check_duplicate_keys(path, failures)
    print(f'{len(names)} workflow file(s) checked')

    for path in sorted((ROOT / '.github').glob('*.yml')):
        text = path.read_text(encoding='utf-8')
        if not text.strip():
            failures.append(f'{path.name}: empty')
        check_duplicate_keys(path, failures)
        print('config present: ' + path.name)

    for path in sorted((ROOT / '.github').glob('*/*.yml')):
        if path.parent != WORKFLOWS:
            check_duplicate_keys(path, failures)

    for failure in failures:
        print('FAIL ' + failure)
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
