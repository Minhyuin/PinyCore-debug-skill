"""Tests for the macOS licence-dialog backend (scripts/piny_view_macos.py).

Every ``osascript`` call and every CoreGraphics event is stubbed: these run on Windows and Linux as
well as on a Mac, and they never touch a real desktop -- a real System Events call can put a
permission prompt on the screen of whoever runs the suite. What they pin is the parsing of the
AppleScript output, the order of the staircase (AX press by name before any geometry), the report
shape, and the permission diagnosis. What they cannot pin is that a real SystemView dialog on a
real Mac is dismissed; that is a measurement nobody has made yet (see the module docstring).
"""
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import piny_view as v            # noqa: E402
import piny_view_macos as m      # noqa: E402

DIALOG_TITLE = 'No Commercial-Use License | SEGGER SystemView V3.60e'
#: One line per window, as the window script prints it: pid, index, x, y, width, height, title.
WINDOWS_OUT = ('4242\t1\t401\t237\t734\t390\t' + DIALOG_TITLE + '\n'
               '4242\t2\t37.0\t43.0\t1455\t774\tSEGGER SystemView V3.60e\n'
               'garbage line\n')


def dialog_entry():
    return {'hwnd': (4242, 1), 'title': DIALOG_TITLE, 'class': 'AXWindow',
            'rect': (401, 237, 1135, 627), 'pid': 4242}


class ContractTests(unittest.TestCase):
    def test_every_forwarded_name_exists(self):
        for name in v._FORWARDED:
            self.assertTrue(hasattr(m, name), 'the dispatcher forwards %r' % name)

    def test_the_public_api_matches_the_other_backends(self):
        import piny_view_x11 as x
        public = lambda module: {name for name in dir(module) if not name.startswith('_')}
        shared = {'windows', 'child_windows', 'find_dialog', 'find_main_window',
                  'find_message_box', 'button_layout', 'post_click', 'post_enter', 'click_point',
                  'click_accept', 'find_default_button', 'dismiss_message_box', 'available'}
        self.assertFalse((public(x) & shared) - public(m))

    def test_the_dispatcher_lists_this_backend_for_a_mac(self):
        self.assertEqual(v.BACKENDS['darwin'], ('piny_view_macos',))
        with mock.patch.object(v, 'sys', types.SimpleNamespace(platform='darwin', modules=sys.modules)), \
             mock.patch.object(v, 'os', types.SimpleNamespace(name='posix')):
            self.assertEqual(v._platform(), 'darwin')
            self.assertEqual(v._candidates(), ('piny_view_macos',))
        with mock.patch.object(v, 'sys', types.SimpleNamespace(platform='linux', modules=sys.modules)), \
             mock.patch.object(v, 'os', types.SimpleNamespace(name='posix')):
            self.assertEqual(v._candidates(), ('piny_view_x11',), 'Linux must keep X11')

    def test_not_available_off_a_mac_and_never_runs_a_script_to_find_out(self):
        with mock.patch.object(m, 'sys', types.SimpleNamespace(platform='linux')), \
             mock.patch.object(m, '_run_script') as script:
            self.assertFalse(m.available())
            self.assertEqual(m.windows(), [])
        self.assertFalse(script.called)


class ParsingTests(unittest.TestCase):
    def test_window_lines_become_entries_and_junk_is_skipped(self):
        entries = m._parse_windows(WINDOWS_OUT)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]['hwnd'], (4242, 1))
        self.assertEqual(entries[0]['rect'], (401, 237, 1135, 627))
        self.assertEqual(entries[0]['title'], DIALOG_TITLE)
        self.assertEqual(entries[1]['rect'], (37, 43, 1492, 817), 'reals are rounded, not rejected')

    def test_control_lines_carry_the_handle_needed_to_press_them(self):
        out = '3\tAXButton\t900\t590\t80\t26\tAccept\n7\tAXStaticText\t420\t300\t500\t20\t\n'
        controls = m._parse_children((4242, 1), out)
        self.assertEqual(controls[0]['hwnd'], (4242, 1, 3))
        self.assertEqual(controls[0]['class'], 'AXButton')
        self.assertEqual(controls[0]['text'], 'Accept')
        self.assertEqual(controls[1]['text'], '')


class LookupTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(m, 'available', return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_windows_asks_for_one_process_and_parses_the_answer(self):
        with mock.patch.object(m, '_run_script', return_value=(True, WINDOWS_OUT, '')) as script:
            entries = m.windows(4242)
        self.assertEqual(script.call_args[0][1:], (4242, m.PROCESS_NAME_HINT))
        self.assertEqual(len(entries), 2)

    def test_a_failed_script_is_an_empty_desktop_not_an_exception(self):
        with mock.patch.object(m, '_run_script', return_value=(False, '', 'error -25211')):
            self.assertEqual(m.windows(), [])
            self.assertIsNone(m.find_dialog())

    def test_the_dialog_and_the_main_window_are_told_apart(self):
        with mock.patch.object(m, '_run_script', return_value=(True, WINDOWS_OUT, '')):
            self.assertEqual(m.find_dialog(4242)['hwnd'], (4242, 1))
            self.assertEqual(m.find_main_window(4242)['hwnd'], (4242, 2))
            self.assertIsNone(m.find_message_box(4242))

    def test_a_handle_that_is_not_a_window_runs_no_script(self):
        with mock.patch.object(m, '_run_script') as script:
            self.assertEqual(m.child_windows(1), [])
        self.assertFalse(script.called)


class AcceptTests(unittest.TestCase):
    def setUp(self):
        for name, value in (('available', True), ('_stable_rect', (401, 237, 1135, 627))):
            patcher = mock.patch.object(m, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(m.time, 'sleep')
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_accept_is_pressed_by_name_and_decline_never_is(self):
        controls = [{'hwnd': (4242, 1, 2), 'class': 'AXButton', 'text': 'Decline',
                     'rect': (1050, 589, 1123, 615)},
                    {'hwnd': (4242, 1, 3), 'class': 'AXButton', 'text': 'Accept',
                     'rect': (970, 589, 1040, 615)}]
        pressed = []
        with mock.patch.object(m, 'child_windows', return_value=controls), \
             mock.patch.object(m, 'ax_press', side_effect=lambda c: pressed.append(c) or True), \
             mock.patch.object(m, 'find_dialog', return_value=None), \
             mock.patch.object(m, '_send_click') as click:
            report = m.click_accept(dialog_entry(), process_id=4242)
        self.assertEqual([c['text'] for c in pressed], ['Accept'])
        self.assertTrue(report['confirmed'])
        self.assertEqual(report['method'], 'ax-press')
        self.assertFalse(click.called, 'no geometry once the named press worked')

    def test_the_v4_sfl_button_is_accepted_and_the_others_are_not(self):
        # SystemView V4.12a's strings: "&Continue under SFL", "&Continue under SFL (%1s)",
        # "&Decline", "&License Manager". Only the first two spellings may ever be pressed.
        for title in ('&Continue under SFL', '&Continue under SFL (5s)', 'Accept'):
            self.assertIn(m._label(title), m.ACCEPT_LABELS, title)
        for title in ('&Decline', 'Decline', '&License Manager', 'License Manager...', ''):
            self.assertNotIn(m._label(title), m.ACCEPT_LABELS, title)
        controls = [{'hwnd': (4242, 1, 2), 'class': 'AXButton', 'text': '&Decline',
                     'rect': (1050, 589, 1123, 615)},
                    {'hwnd': (4242, 1, 3), 'class': 'AXButton', 'text': '&License Manager',
                     'rect': (800, 589, 900, 615)},
                    {'hwnd': (4242, 1, 4), 'class': 'AXButton', 'text': '&Continue under SFL (3s)',
                     'rect': (920, 589, 1040, 615)}]
        pressed = []
        with mock.patch.object(m, 'child_windows', return_value=controls), \
             mock.patch.object(m, 'ax_press', side_effect=lambda c: pressed.append(c) or True), \
             mock.patch.object(m, 'find_dialog', return_value=None):
            report = m.click_accept(dialog_entry(), process_id=4242)
        self.assertEqual([c['hwnd'] for c in pressed], [(4242, 1, 4)])
        self.assertEqual(report['method'], 'ax-press')

    def test_without_accessible_buttons_the_computed_accept_centre_is_clicked(self):
        clicks = []
        with mock.patch.object(m, 'child_windows', return_value=[]), \
             mock.patch.object(m, '_text_width', side_effect=lambda text, extent=13: 8 * len(text)), \
             mock.patch.object(m, '_send_click',
                               side_effect=lambda p, pid: clicks.append((p, pid)) or
                               ('cg-post-to-pid' if pid else 'cg-hid')), \
             mock.patch.object(m, 'find_dialog', return_value=None):
            report = m.click_accept(dialog_entry(), process_id=4242)
        layout = report['button']
        self.assertGreater(layout['Decline']['centre'][0], layout['Accept']['centre'][0])
        self.assertGreater(layout['Accept']['centre'][0], layout['License Manager']['centre'][0])
        self.assertEqual(clicks, [(layout['Accept']['centre'], 4242)],
                         'posted to the process first, at Accept, and nothing else once it worked')
        self.assertEqual(report['method'], 'cg-post-to-pid')
        self.assertEqual(report['where'], 'layout')

    def test_the_v4_dialog_has_its_own_measured_button_row(self):
        # Measured on V4.12a, macOS: Qt publishes no button to Accessibility there, and the row is
        # License Manager | Request License Key | Continue under SFL (120s) | Decline.
        window = {'hwnd': (4242, 1), 'title': 'No Commercial-Use License | SEGGER SystemView V4.12a',
                  'rect': (414, 300, 1034, 603), 'pid': 4242}
        layout = m.button_layout(window)
        x, y = layout['Accept']['centre']
        self.assertTrue(414 + 340 < x < 414 + 517 and 300 + 276 < y < 300 + 292, (x, y))
        order = [layout[n]['centre'][0] for n in
                 ('License Manager', 'Request License Key', 'Accept', 'Decline')]
        self.assertEqual(order, sorted(order))
        for left, right in zip(order, order[1:]):
            self.assertGreater(right - left, 60)

    def test_the_real_pointer_is_the_fallback_when_the_posted_click_does_not_take(self):
        methods = []
        gone = iter([False, True])
        with mock.patch.object(m, 'child_windows', return_value=[]), \
             mock.patch.object(m, '_text_width', side_effect=lambda text, extent=13: 8 * len(text)), \
             mock.patch.object(m, '_owner_at', return_value=4242), \
             mock.patch.object(m, '_send_click',
                               side_effect=lambda p, pid=None: methods.append(
                                   'cg-post-to-pid' if pid else 'cg-hid') or methods[-1]), \
             mock.patch.object(m, 'find_dialog', side_effect=lambda pid=None: None if next(gone) else {}):
            report = m.click_accept(dialog_entry(), process_id=4242)
        self.assertEqual(methods, ['cg-post-to-pid', 'cg-hid'])
        self.assertEqual(report['method'], 'cg-hid')

    def test_an_unmeasurable_label_means_no_layout_and_the_fraction_is_reported(self):
        with mock.patch.object(m, '_text_width', return_value=None):
            self.assertEqual(m.button_layout(dialog_entry()), {})
        with mock.patch.object(m, 'child_windows', return_value=[]), \
             mock.patch.object(m, '_text_width', return_value=None), \
             mock.patch.object(m, '_send_click', return_value='cg-post-to-pid'), \
             mock.patch.object(m, 'find_dialog', return_value=None):
            report = m.click_accept(dialog_entry(), process_id=4242)
        self.assertEqual(report['where'], 'fraction')

    def test_a_missing_permission_is_the_reason_given_when_nothing_worked(self):
        with mock.patch.object(m, 'child_windows', return_value=[]), \
             mock.patch.object(m, '_text_width', return_value=None), \
             mock.patch.object(m, '_send_click', return_value='cg-post-to-pid'), \
             mock.patch.object(m, 'find_dialog', return_value=dialog_entry()), \
             mock.patch.object(m, 'accessibility_trusted', return_value=False):
            report = m.click_accept(dialog_entry(), process_id=4242)
        self.assertFalse(report['confirmed'])
        self.assertIn('Accessibility', report['reason'])


class PointerGuardTests(unittest.TestCase):
    """The real pointer presses only what belongs to SystemView, never a window in front of it."""
    WINDOW = {'hwnd': (4242, 1), 'pid': 4242, 'title': 'System Information', 'rect': (0, 0, 500, 478)}

    def click(self, owner):
        with mock.patch.object(m, '_owner_at', return_value=owner), \
             mock.patch.object(m, '_send_click', return_value='cg-hid') as send:
            return m.click_point(self.WINDOW, (455, 454), settle=0), send.call_count

    def test_its_own_window_is_clicked(self):
        report, sent = self.click(4242)
        self.assertTrue(report['clicked'])
        self.assertEqual(sent, 1)

    def test_a_window_in_front_or_an_unknown_one_is_not(self):
        for owner in (77, None):
            report, sent = self.click(owner)
            self.assertFalse(report['clicked'])
            self.assertEqual(sent, 0)


class V4MessageBoxTests(unittest.TestCase):
    """Window titles and sizes as V4.12a showed them during the first recording on a Mac."""
    MAIN = {'hwnd': (4242, 4), 'pid': 4242, 'rect': (50, 33, 1420, 884),
            'title': 'SEGGER SystemView V4.12a - *New Recording - FreeRTOS | Non-Commercial Use'}
    INFO = {'hwnd': (4242, 2), 'pid': 4242, 'rect': (475, 207, 975, 685),
            'title': 'System Information | SEGGER SystemView V4.12a'}
    OVERFLOW = {'hwnd': (4242, 3), 'pid': 4242, 'rect': (515, 351, 935, 542), 'title': ''}
    SAVE = {'hwnd': (4242, 1), 'pid': 4242, 'rect': (541, 273, 911, 477), 'title': 'Save Recording'}
    UNKNOWN = {'hwnd': (4242, 5), 'pid': 4242, 'rect': (500, 300, 900, 500), 'title': ''}

    def dismiss(self, *shown):
        clicks = []
        with mock.patch.object(m, 'windows', return_value=list(shown)), \
             mock.patch.object(m, 'child_windows', return_value=[]), \
             mock.patch.object(m, 'click_point', side_effect=lambda w, p: clicks.append(p)):
            m.dismiss_message_box(4242)
        return clicks

    def test_the_information_box_is_closed_at_its_ok_button(self):
        self.assertEqual(self.dismiss(self.MAIN, self.INFO), [(930, 661)])

    def test_the_untitled_overflow_box_is_closed(self):
        self.assertEqual(self.dismiss(self.OVERFLOW, self.MAIN), [(873, 502)])

    def test_nothing_else_is_ever_pressed(self):
        self.assertEqual(self.dismiss(self.SAVE, self.UNKNOWN, self.MAIN), [])

    def test_the_information_box_is_not_the_main_window(self):
        with mock.patch.object(m, 'windows', return_value=[self.INFO, self.MAIN]):
            self.assertEqual(m.find_main_window(4242), self.MAIN)


class PermissionTests(unittest.TestCase):
    def tearDown(self):
        m._LAST_ERROR[0] = None

    def test_status_reads_the_permission_without_running_a_script(self):
        with mock.patch.object(m, 'accessibility_trusted', return_value=False), \
             mock.patch.object(m, 'osascript_path', return_value='/usr/bin/osascript'), \
             mock.patch.object(m, '_run_script') as script:
            report = m.status()
        self.assertFalse(script.called)
        self.assertFalse(report['ready'])
        self.assertIn(m.ACCESSIBILITY_HINT, report['problems'])

    def test_each_refusal_is_explained_by_where_to_fix_it(self):
        with mock.patch.object(m, 'accessibility_trusted', return_value=None):
            m._LAST_ERROR[0] = 'execution error: osascript is not allowed assistive access. (-25211)'
            self.assertEqual(m.diagnose(), m.ACCESSIBILITY_HINT)
            m._LAST_ERROR[0] = 'Not authorized to send Apple events to System Events. (-1743)'
            self.assertIn('Automation', m.diagnose())
            m._LAST_ERROR[0] = 'osascript timed out after 10s'
            self.assertIn('prompt', m.diagnose())
            m._LAST_ERROR[0] = None
            self.assertIsNone(m.diagnose())

    def test_a_missing_osascript_is_reported_not_raised(self):
        with mock.patch.object(m, 'osascript_path', return_value=None):
            ok, out, err = m._run_script('return 1')
        self.assertFalse(ok)
        self.assertIn('osascript', err)

    def test_a_hung_script_becomes_a_timeout_report(self):
        import subprocess
        with mock.patch.object(m, 'osascript_path', return_value='/usr/bin/osascript'), \
             mock.patch.object(m.subprocess, 'run',
                               side_effect=subprocess.TimeoutExpired('osascript', 10)):
            ok, _, err = m._run_script('return 1')
        self.assertFalse(ok)
        self.assertIn('timed out', err)

    def test_the_dispatcher_passes_a_permission_reason_on_when_no_dialog_is_seen(self):
        # Missing permission and missing dialog look the same from the poll loop, so the
        # dispatcher has to ask before telling the user the dialog never appeared.
        backend = types.SimpleNamespace(__name__='piny_view_macos', available=lambda: True,
                                        diagnose=lambda: m.ACCESSIBILITY_HINT)
        with mock.patch.object(v, 'backend', return_value=backend), \
             mock.patch.object(v, 'find_dialog', return_value=None):
            report = v.accept_license(timeout=0.05, poll=0.01)
        self.assertFalse(report['dialog_seen'])
        self.assertIn('Privacy & Security > Accessibility', report['note'])

    def test_the_dispatcher_status_merges_the_backend_state(self):
        backend = types.SimpleNamespace(__name__='piny_view_macos', available=lambda: True,
                                        status=lambda: {'ready': False, 'problems': ['grant it']})
        with mock.patch.object(v, 'backend', return_value=backend):
            report = v.status()
        self.assertEqual(report['backend'], 'piny_view_macos')
        self.assertFalse(report['ready'])
        self.assertEqual(report['problems'], ['grant it'])


class MessageBoxTests(unittest.TestCase):
    def test_a_published_button_is_preferred_over_a_same_shaped_widget(self):
        window = {'hwnd': (4242, 3), 'rect': (696, 289, 1214, 786)}
        controls = [{'hwnd': (4242, 3, 1), 'class': 'AXGroup', 'text': '',
                     'rect': (1000, 745, 1080, 773)},
                    {'hwnd': (4242, 3, 2), 'class': 'AXButton', 'text': 'OK',
                     'rect': (1108, 745, 1201, 773)}]
        with mock.patch.object(m, 'child_windows', return_value=controls):
            button = m.find_default_button(window)
        self.assertEqual(button['rect'], [1108, 745, 1201, 773])


if __name__ == '__main__':
    unittest.main()
