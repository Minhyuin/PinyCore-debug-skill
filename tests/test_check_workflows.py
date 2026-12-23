#!/usr/bin/env python3
"""Tests for the duplicate-key scan in tools/check_workflows.py.

The scan exists because `.github/labeler.yml` carried two `documentation:` keys from the first
commit on, and nothing noticed until the labeler action first ran on a pull request: js-yaml, which
actions/labeler uses, refuses the file ("duplicated mapping key (19:1)"), while the old checker,
GitHub's workflow parser and PyYAML all accept it. These tests pin what counts as a duplicate --
the same key twice in ONE block mapping -- and what must not: the same key in sibling list items,
at another nesting level, or inside a `run: |` script.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('check_workflows',
                                               ROOT / 'tools' / 'check_workflows.py')
cw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cw)


def dups(text):
    return cw.duplicate_keys(textwrap.dedent(text))


class DuplicateKeyTests(unittest.TestCase):
    def test_the_labeler_regression_is_caught_with_both_line_numbers(self):
        found = dups("""\
            bug:
              - head-branch: ['^fix/']
            documentation:
              - head-branch: ['^doc/', '^docs/']

            # by content
            workflow:
              - changed-files:
                  - any-glob-to-any-file: ['.github/**']
            documentation:
              - changed-files:
                  - any-glob-to-any-file: ['**/*.md']
            """)
        self.assertEqual(found, [(10, 'documentation', 3)])

    def test_the_same_key_in_sibling_list_items_is_not_a_duplicate(self):
        self.assertEqual(dups("""\
            steps:
              - uses: actions/checkout@v4
              - uses: actions/setup-python@v5
                with:
                  python-version: '3.13'
              - name: one
                run: echo 1
              - name: two
                run: echo 2
            """), [])

    def test_a_compact_sequence_at_the_parent_indent_still_separates_items(self):
        self.assertEqual(dups("""\
            steps:
            - name: one
              run: echo 1
            - name: two
              run: echo 2
            after: 1
            """), [])

    def test_the_same_key_at_another_nesting_level_is_not_a_duplicate(self):
        self.assertEqual(dups("""\
            name: CI
            jobs:
              tests:
                name: tests
                steps:
                  - name: step
            """), [])

    def test_a_duplicate_inside_one_list_item_is_caught(self):
        self.assertEqual(dups("""\
            steps:
              - name: one
                run: echo 1
                name: again
              - name: two
            """), [(4, 'name', 2)])

    def test_a_key_repeated_after_a_nested_block_is_caught(self):
        self.assertEqual(dups("""\
            on:
              push:
                branches: [main]
              pull_request:
                types: [opened]
              push:
                branches: [master]
            """), [(6, 'push', 2)])

    def test_a_block_scalar_is_skipped_but_the_keys_after_it_are_not(self):
        self.assertEqual(dups("""\
            - name: script
              run: |
                python - <<'PY'
                assert a: b
                key: value
                key: value
                PY
              shell: bash
            - name: folded
              run: >-
                key: one
                key: two
              name: dup
            """), [(13, 'name', 9)])

    def test_quoted_and_plain_spellings_of_one_key_collide(self):
        self.assertEqual(dups("""\
            'on': push
            on: pull_request
            "jobs": {}
            jobs: {}
            """), [(2, 'on', 1), (4, 'jobs', 3)])

    def test_comments_urls_and_quoted_colons_are_not_keys(self):
        self.assertEqual(dups("""\
            # name: not a key
            name: CI  # name: still a comment
            url: https://example.com/a:b
            items:
              - 'name: quoted, not a key'
              - "name: also quoted"
            """), [])

    def test_a_flow_sequence_spread_over_lines_is_not_read_as_keys(self):
        self.assertEqual(dups("""\
            portability:
              - changed-files:
                  - any-glob-to-any-file: ['scripts/a.py',
                                           'name: odd but quoted',
                                           'profiles/**']
            tracing:
              - changed-files:
                  - any-glob-to-any-file: ['scripts/b.py']
            """), [])

    def test_a_document_separator_starts_a_fresh_mapping(self):
        self.assertEqual(dups("""\
            name: one
            ---
            name: two
            """), [])

    def test_every_yaml_file_under_dot_github_is_clean(self):
        files = sorted((ROOT / '.github').rglob('*.yml'))
        self.assertTrue(files)
        for path in files:
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                self.assertEqual(cw.duplicate_keys(path.read_text(encoding='utf-8')), [])


class MainReportsDuplicatesTests(unittest.TestCase):
    WORKFLOW = textwrap.dedent("""\
        name: x
        on: push
        permissions:
          contents: read
        jobs:
          a:
            runs-on: ubuntu-latest
            steps:
              - uses: actions/checkout@v4
        """)

    def run_main(self, labeler):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workflows = root / '.github' / 'workflows'
            workflows.mkdir(parents=True)
            for name in cw.EXPECTED:
                (workflows / name).write_text(self.WORKFLOW, encoding='utf-8')
            (root / '.github' / 'labeler.yml').write_text(labeler, encoding='utf-8')
            out = io.StringIO()
            with mock.patch.object(cw, 'ROOT', root), mock.patch.object(cw, 'WORKFLOWS', workflows), \
                    contextlib.redirect_stdout(out):
                code = cw.main()
        return code, out.getvalue()

    def test_a_duplicated_label_fails_the_check_and_names_the_line(self):
        code, out = self.run_main('docs:\n  - head-branch: [a]\ndocs:\n  - head-branch: [b]\n')
        self.assertEqual(code, 1)
        self.assertIn("FAIL .github/labeler.yml:3: duplicated mapping key 'docs' "
                      "(first defined on line 1)", out)

    def test_a_clean_tree_passes(self):
        code, out = self.run_main('docs:\n  - head-branch: [a]\n  - head-branch: [b]\n')
        self.assertEqual(code, 0, out)
        self.assertNotIn('FAIL', out)


if __name__ == '__main__':
    unittest.main()
