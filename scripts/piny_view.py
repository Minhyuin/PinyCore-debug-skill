#!/usr/bin/env python3
"""Answer SEGGER SystemView's blocking licence dialog, on Windows, Linux or macOS.

Why this module exists
----------------------
SystemView V3.60e shows a modal Qt dialog ("No Commercial-Use License | SEGGER SystemView
V3.60e") before its window is created. While that dialog is open the process never parses its
command line, so ``SystemView -load R.svd -export out.csv -quit`` simply hangs until it is
killed. The dialog therefore has to be answered by whoever drives the CLI, and it has no flag
to suppress it.

This file is the PLATFORM-NEUTRAL part: the titles and geometry both backends share, the choice
of backend, and one report shape for both. The two backends are deliberately separate files,
because the way a dialog is answered is the one thing that genuinely differs by platform:

  * ``piny_view_win32`` posts window messages. It works on a locked desktop, where a
    synthesised pointer move never lands (measured: a full-screen BitBlt comes back white and
    ``GetForegroundWindow`` returns 0), but ``PostMessageW`` still reaches its window.
  * ``piny_view_x11`` sends X events and, when that does not take, drives a real pointer click
    through XTest. X11 has no exact equivalent of ``PostMessage``, so the fallback is not
    optional there.
  * ``piny_view_macos`` reads the dialog's controls through System Events (``osascript``) and
    presses Accept by name with the Accessibility ``AXPress`` action, falling back to a click
    synthesised with CoreGraphics. Both need the Accessibility permission, which ``status()``
    reports without prompting.

Both report the same keys, so a caller never has to care which one ran. A platform with no
backend reports ``answered: False`` with a reason instead of pretending or raising: the caller
is expected to run SystemView by hand there and can still parse the export.

Python standard library only, like the rest of the package.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import os
import subprocess
import re
import sys
import time

#: This module, so a copy installed in a backend can read THIS file's current name instead of the
#: function it was handed. A caller who replaces ``piny_view.windows`` expects the backend's lookup
#: to use the replacement, and a copy that captured the original at install time would go on using
#: it -- see ``_Forwarder``.
_MODULE = sys.modules[__name__]

#: What each backend had under a pushed name BEFORE this module touched it, keyed by
#: ``(module, name)``. Both modules define a function of the same name -- ``piny_view.windows`` and
#: ``piny_view_x11.windows`` are different objects -- so "is this the backend's own function?" has
#: to be answered by remembering it, not by comparing identities.
_ORIGINAL = {}

#: Title of the blocking modal. Matched case-insensitively as a substring.
DIALOG_TITLE = 'No Commercial-Use License'
#: Window title of the SystemView main window (proves the modal is gone).
MAIN_TITLE = 'SEGGER SystemView'
#: Accept button position as a fraction of the dialog client area. SEGGER lays this
#: dialog out identically on every launch of a given version; measured across runs
#: the dialog rect was stable to the pixel (401,237)-(1135,627).
ACCEPT_FRACTION = (0.80, 0.90)
#: Default button of a SystemView message box as a fraction of its rectangle. The boxes
#: are small and single-button, so the middle of the bottom bar is the OK button.
DEFAULT_BUTTON_FRACTION = (0.50, 0.88)
#: One click press/release pair, kept short so the modal is not missed.
CLICK_SETTLE_S = 0.35
#: The dialog is measurable before it is responsive. Clicking the instant it exists has
#: been observed to land on the button without effect, so wait this long after first
#: sighting before the first press, and this long between retries.
DIALOG_ARM_S = 3.5
RETRY_INTERVAL_S = 3.0
#: Titles of the modal boxes SystemView raises over its main window. They are ordinary Qt
#: windows, not Win32 #32770 message boxes, so they are matched by title. While one is open
#: every later control command is ignored, which makes a recording run that leaves one behind
#: look exactly like a recorder that cannot reach the target.
_MESSAGEBOX_TITLES = ('System Information', 'SystemView Error', 'SEGGER SystemView Error')
#: License-dialog button layout. The padding values are measured on V3.60e and are toolkit
#: metrics rather than Windows metrics, so both backends use them.
BUTTON_PAD_PX = 14
BUTTON_GAP_PX = 10
BUTTON_EDGE_PX = 12
BUTTON_BOTTOM_PX = 12
BUTTON_HEIGHT_PX = 26
BUTTON_FONT_PX = 9

#: How long to let a freshly started SystemView settle before the first press, per platform.
#: The Windows value was measured against V3.60e; the X11 one has NOT been measured on a real
#: X session -- it is a deliberately generous starting point, and `accept_license` retries
#: every `RETRY_INTERVAL_S` while the dialog is up, so arriving early costs one retry rather
#: than the run. Lowering it on a real machine is a measurement, not a guess to copy from here.
ARM_SECONDS = {'nt': DIALOG_ARM_S, 'posix': 4.0, 'darwin': 4.0}
#: SystemView V4 keeps "Continue under SFL (120s)" disabled for a two-minute countdown on every
#: launch without a registered key (measured on V4.12a, macOS). The countdown is waited out, never
#: shortened; the extra second is for the button to become enabled.
V4_COUNTDOWN_S = 121.0
_VERSION = re.compile(r'SystemView\s+V(\d+)\.', re.I)


def countdown_seconds(title):
    """How long the accepting button of a dialog with this title stays disabled."""
    match = _VERSION.search(title or '')
    return V4_COUNTDOWN_S if match and int(match.group(1)) >= 4 else 0.0

#: Backend module per platform, most capable first. Resolved at call time rather than imported
#: at module level: a Windows-only backend imported here would make this file unimportable on
#: Linux, and each backend imports the constants above, so an eager import would also be a
#: circular one. The list is a tuple so a caller (or a test) can see the whole preference order
#: instead of having to infer it.
BACKENDS = {
    'nt': ('piny_view_win32',),
    'posix': ('piny_view_x11',),
    'darwin': ('piny_view_macos',),
}


def _platform():
    """``nt``, ``darwin`` or ``posix``: ``os.name`` says ``posix`` on a Mac too."""
    if os.name == 'nt':
        return 'nt'
    return 'darwin' if sys.platform == 'darwin' else 'posix'


def _candidates():
    """Backend module names for this platform, in preference order."""
    return BACKENDS.get(_platform(), ())


def backend():
    """The first backend module that can actually work here, or None.

    "Can work" is the backend's own answer, not a platform name: ``piny_view_x11`` reports
    False when there is no X display (a plain SSH session, a container), because a backend
    that cannot reach a display must not be chosen just because the platform matches.
    """
    import importlib
    for name in _candidates():
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue
        try:
            if module.available():
                return module
        except Exception:                    # a broken display is a reason, not a crash
            continue
    return None


def backend_name():
    """The backend that would be used, for a report. ``None`` when there is none."""
    module = backend()
    return module.__name__.rsplit('.', 1)[-1] if module is not None else None


def available():
    """True when this machine can answer the dialog without a human."""
    return backend() is not None


def _call(name, *args, **kwargs):
    """Call a backend function, or raise an error that says why it cannot be called.

    Raising is right for the functions that only run once a dialog has been found: by then the
    caller has already established that a dialog exists, so a missing backend is a genuine
    contradiction rather than a platform without support. The lookups that may legitimately
    find nothing (``find_dialog`` and friends) return None instead.
    """
    module = backend()
    if module is None:
        raise RuntimeError('License dialog handling needs a supported desktop session: on '
                           'Windows user32, on Linux an X display (and XTest), on macOS '
                           'osascript with the Accessibility permission. This session has none '
                           'of them, so the dialog has to be answered by hand.')
    _overlay(module)
    return getattr(module, name)(*args, **kwargs)


#: The backend surface this module forwards. A forwarding entry is a stand-in for a platform
#: function, so a caller (or a test) can replace it here -- ``piny_view.child_windows = fake`` --
#: without having to reach into the backend module by name. Only entries that were REPLACED are
#: pushed down; see ``_overlay``. ``_pid`` is deliberately absent: which process owns a window is
#: a genuinely per-platform question (``GetWindowThreadProcessId`` versus the ``_NET_WM_PID``
#: property, which X11 may not even have), so each backend answers it inside its own ``windows()``
#: rather than being forced into a shared shape.
_FORWARDED = ('_text_width', '_stable_rect', '_client_size', '_enumerate_windows',
              '_child_text', 'windows', 'child_windows', 'find_dialog', 'find_main_window',
              'find_message_box')

#: Public entry points that are NOT single forwarding calls but still have to see a replacement
#: made here. ``find_default_button`` is the case that proved it: it lives in each backend and
#: calls that module's own ``child_windows``, so a test that pins ``piny_view.child_windows``
#: changed nothing -- measured on the Ubuntu runner, where ``test_button_is_found_by_shape_in_the
#: _bottom_band`` failed with ``AssertionError: unexpectedly None`` because the backend went
#: looking at a real display instead of the fixture.
#:
#: The push is needed only when the backend calls a name that can be replaced HERE. ``button_layout``
#: calls the backend's own ``_stable_rect`` and ``_text_width``, which ``_overlay`` already proxies,
#: and pushing ``button_layout`` as well made the call ping-pong between the two modules -- so it is
#: deliberately absent, and a test that replaces ``button_layout`` reaches the backend through the
#: ``_call`` forwarding it already does.
_PUSH_ON_REPLACE = _FORWARDED + ('find_default_button',)


class _Copy:
    """The backend's own function under a name this module does not forward.

    ``find_default_button`` is the one such name: each backend has its own, and the dispatcher
    calls it through the backend. A copy is installed in the backend only so that code INSIDE the
    backend -- ``find_default_button`` reading the backend's own ``child_windows`` -- can be
    pointed back at this module. A call arriving here is therefore the original, unchanged: there
    is no replacement of this name to honour.
    """

    def __init__(self, module, name, original):
        self._module = module
        self._name = name
        self._original = original
        self._dispatch_forward = True
        self.__name__ = name

    def __call__(self, *args, **kwargs):
        if self._original is None:
            raise AttributeError(
                'the backend has no %s of its own to forward to' % self._name)
        return self._original(*args, **kwargs)


class _Forwarder(_Copy):
    """A copy of a name that IS this module's forwarding call.

    The backend's value is replaced only where a caller wants the BACKEND's behaviour changed --
    ``find_default_button`` reads ``child_windows`` from the backend's own module, so a caller
    pinning ``piny_view.child_windows`` used to change nothing (measured: the Ubuntu runner
    answered ``unexpectedly None``). Installing a forwarder makes the backend's search read this
    module, and at call time a replacement found here is what runs; otherwise the backend's own
    function does. Handing over a plain copy of the replacement instead made the copy outlive its
    caller -- the backend went on answering from a stand-in nobody owned, which is what a later
    X11 case saw when it asked about a display it had just made unreachable.
    """

    def __call__(self, *args, **kwargs):
        function = getattr(_MODULE, self._name, None)
        # A forwarding entry is this module's way of saying "ask the backend", so it is not a
        # replacement: calling it here would arrive straight back at this object.
        if function is not None and not getattr(function, '_dispatch_forward', False):
            return function(*args, **kwargs)
        return super().__call__(*args, **kwargs)


def _overlay(module):
    """Point ``module``'s forwarded names at this file, so a patch here reaches the backend.

    Two things are being balanced, and both have been got wrong in this file before.

    A name that IS this module's own forwarding call must not be copied down as-is: the copy would
    forward to the same name and the two modules would take turns until the stack ran out
    (``RecursionError`` in three ``test_view`` cases). ``_Forwarder`` is what goes down instead --
    it reads this module at call time and can therefore be taken out of the picture again by the
    caller who put it in.

    A name that is NOT a forwarding call (``find_default_button``) exists in each backend in its own
    right, and the copy installed there must never call this file's dispatcher: that is the same
    recursion from the other direction. ``_Copy`` calls the BACKEND's original, and exists only so
    that code inside the backend -- ``find_default_button`` reading its own module's
    ``child_windows`` -- reads this module instead.

    Nothing is installed over a value this module did not put there and that is not the backend's
    own: somebody else owns it (a test, or a caller pinning the backend's function) and it has to
    survive. Re-installing unconditionally, which this did at first, wiped out a patch made through
    the backend -- the X11 job showed it as ``test_a_message_box_is_not_the_main_window`` failing
    with ``TypeError``, because the patched ``piny_view_x11.windows`` had been replaced by a fresh
    proxy pointing back at this module's untouched forwarder.

    What is deliberately NOT done is retracting a copy later. The first design tried to, recorded
    every push in ``_PUSHED`` and restored ``original`` when this module's value changed back -- and
    it failed, because ``_overlay`` only runs from a dispatcher call, so nothing retracts anything
    after the caller stops going through the dispatcher. Live lookup is what actually solves it: a
    backend holding a ``_Forwarder`` stops seeing a stand-in the moment the caller's own value is
    back, with nothing to undo.
    """
    for name in _PUSH_ON_REPLACE:
        function = globals().get(name)
        if function is None:
            continue
        current = getattr(module, name, None)
        if isinstance(current, _Copy):
            continue                       # the backend already holds a copy of this name
        own = _ORIGINAL.setdefault((module, name), current)
        # The two modules define their own function under the same name, so identity cannot tell
        # them apart -- asking whether ``current is function`` skipped every name and installed
        # nothing at all. What has to survive is a value that is neither: a test, or a caller, that
        # patched the BACKEND directly. Those are recognised by not being the backend's own value.
        if current is not None and current is not own and current is not function:
            continue
        pushed = _Forwarder(module, name, current) if name in _FORWARDED \
            else _Copy(module, name, current)
        setattr(module, name, pushed)


def _text_width(text, extent=BUTTON_FONT_PX):
    """Measure a button label. Forwarded so a caller can pin the font metric."""
    return _call('_text_width', text, extent)
_text_width._dispatch_forward = True


def _optional(name, default, *args, **kwargs):
    """Call a backend function when there is one, else return ``default``."""
    module = backend()
    if module is None or not hasattr(module, name):
        return default
    _overlay(module)
    return getattr(module, name)(*args, **kwargs)


def windows(process_id=None):
    """Visible top-level windows, optionally filtered to one process id."""
    return _optional('windows', [], process_id)
windows._dispatch_forward = True


def find_dialog(process_id=None):
    """The licence dialog's window, or None."""
    return _optional('find_dialog', None, process_id)
find_dialog._dispatch_forward = True


def find_main_window(process_id=None, timeout=0.0, poll=0.25):
    """The SystemView main window, waiting up to ``timeout`` seconds for it to appear."""
    return _optional('find_main_window', None, process_id, timeout, poll)
find_main_window._dispatch_forward = True


def find_message_box(process_id=None):
    """A modal box raised over the main window, or None."""
    return _optional('find_message_box', None, process_id)
find_message_box._dispatch_forward = True


def child_windows(hwnd):
    """Child windows of ``hwnd``. Empty is the normal answer on both platforms."""
    return _optional('child_windows', [], hwnd)
child_windows._dispatch_forward = True


def find_default_button(window):
    """The dialog's default button, or None when the toolkit exposes no child controls."""
    return _optional('find_default_button', None, window)


def arm_seconds(platform=None):
    """The settle delay to use before the first press on this platform."""
    key = platform or _platform()
    return ARM_SECONDS.get(key, DIALOG_ARM_S)


def status():
    """What this session can do about the dialog, for ``doctor``. Runs nothing that can prompt.

    ``backend`` is None when nothing can answer the dialog here. A backend that knows more about
    its own readiness (the macOS one: is the Accessibility permission granted?) adds it through its
    own ``status()``; ``problems`` is a list of sentences that say what to do.
    """
    module = backend()
    report = {'backend': module.__name__.rsplit('.', 1)[-1] if module is not None else None,
              'platform': _platform(), 'ready': module is not None, 'problems': []}
    if module is None:
        # A note, not a problem: a headless Linux runner has no backend by design, and doctor
        # must not start reporting that as something to fix.
        report['note'] = ('no dialog backend in this session: the SystemView licence dialog has '
                          'to be answered by hand (--no-auto-accept-license)')
        return report
    extra = getattr(module, 'status', None)
    if callable(extra):
        try:
            report.update(extra())
        except Exception as exc:              # a status probe must never take doctor down
            report['problems'].append('could not read the dialog backend state: %s' % exc)
    return report


def _diagnosis():
    """The backend's own explanation of an empty lookup (a missing permission), or None."""
    module = backend()
    explain = getattr(module, 'diagnose', None) if module is not None else None
    if not callable(explain):
        return None
    try:
        return explain()
    except Exception:
        return None


def button_layout(window, client=None):
    """Where the dialog's buttons are, in window coordinates."""
    return _call('button_layout', window, client)


def post_click(window, point):
    """Press a point of a window directly, without moving the pointer."""
    return _call('post_click', window, point)


def post_enter(window):
    """Post Return to a window. Recorded as a dead end: it DECLINES the licence."""
    return _call('post_enter', window)


def click_point(window, point, settle=CLICK_SETTLE_S):
    """Press the pointer at a point of a window."""
    return _call('click_point', window, point, settle)


def click_accept(window, fraction=ACCEPT_FRACTION, process_id=None):
    """Press the dialog's Accept button, preferring a posted click over a real one."""
    return _call('click_accept', window, fraction, process_id)


#: What ``dismiss_message_box`` reports when there is no box to dismiss. A dict rather than None
#: because callers test it for truthiness and then read keys out of it -- ``piny_trace`` polls
#: exactly that way -- so "nothing was there" has to be a report, not an absence.
_MESSAGEBOX_ABSENT = {'seen': False, 'dismissed': False, 'title': None,
                      'note': 'no message box'}


def dismiss_message_box(process_id=None, fraction=None):
    """Dismiss a SystemView message box if one is up. Reports what it saw."""
    return _optional('dismiss_message_box', dict(_MESSAGEBOX_ABSENT), process_id, fraction)


def _alive(process_id):
    """True when ``process_id`` is still running. Used to tell refusal from acceptance.

    Kept here rather than in a backend because it needs no window system, and because both
    platforms have a case where a process that has just exited is still listed: Windows keeps a
    handle open (exit code 259 is STILL_ACTIVE) and Linux keeps a zombie entry in /proc.
    """
    if not process_id:
        return False
    if os.name == 'nt':
        process = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(process_id))
        if not process:
            return False
        try:
            code = ctypes.wintypes.DWORD()
            ctypes.windll.kernel32.GetExitCodeProcess(process, ctypes.byref(code))
            return code.value == 259
        finally:
            ctypes.windll.kernel32.CloseHandle(process)
    if sys.platform == 'darwin':
        # No /proc on macOS, and `kill(pid, 0)` succeeds on a zombie, so a process that has just
        # exited would read as alive -- which is exactly the declined-dialog case this guards.
        try:
            out = subprocess.run(['ps', '-o', 'stat=', '-p', str(int(process_id))],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, ValueError, subprocess.SubprocessError):
            out = None
        if out is not None:
            return bool(out) and not out.startswith('Z')
    try:
        with open('/proc/%d/stat' % int(process_id), 'rb') as handle:
            fields = handle.read().rsplit(b')', 1)[-1].split()
        return bool(fields) and fields[0] != b'Z'
    except (OSError, ValueError):
        pass
    try:
        os.kill(int(process_id), 0)
    except OSError as error:
        return getattr(error, 'errno', None) == 1        # EPERM: alive, just not ours
    except (TypeError, ValueError):
        return False
    return True


def accept_license(process_id=None, timeout=30.0, auto_accept=True, poll=0.25, fraction=None,
                   arm_seconds=None, retry_interval=RETRY_INTERVAL_S, main_window_timeout=0.0):
    """Answer the SystemView license dialog.

    Returns a report dict. ``answered`` is True when the dialog was seen and is gone from
    the screen at the end. When ``auto_accept`` is False the dialog is only observed: the
    caller has to click it and the routine reports what it saw. The press is retried every
    ``retry_interval`` seconds while the dialog remains, because a press that arrives
    before the modal is responsive is silently ignored by Qt.

    With ``main_window_timeout`` > 0 the main window is looked for after the dialog goes
    away, and the result is reported in ``main_window``. That is what distinguishes "the
    modal was dismissed" from "the application actually continued": an accepted dialog
    whose main window never appears means the launch is wedged and the caller should
    restart the process instead of waiting for an export that cannot happen.

    The loop lives here rather than in a backend because it encodes a trap that is the same on
    both platforms: the dialog vanishes for BOTH answers, so a missing dialog is not proof of
    consent. Enter (or Decline) withdraws it and SystemView then exits rc=1, which is why the
    process is checked before ``answered`` is set. Measured on Windows: posted Return -> dialog
    gone 1 s later, rc=1.

    With a licence installed there is no dialog: the main window opens within a second. That
    returns at once with ``licensed`` True, ``main_window`` filled in and ``answered`` False. A
    process that exits before either window is seen ends the wait too, with ``licensed`` False: a
    short job with a licence installed finishes that fast. Both need ``process_id``:
    without it the window could belong to another SystemView that was already open.
    """
    import time
    report = {'dialog_seen': False, 'auto_accept': bool(auto_accept), 'answered': False,
              'licensed': False, 'waited_seconds': 0.0, 'title': None, 'rect': None, 'clicks': [],
              'main_window': None, 'method': None, 'backend': backend_name(), 'note': None}
    if not available():
        report['note'] = ('no dialog backend for this session: answer the license dialog by '
                          'hand, or run SystemView with a display attached '
                          '(Windows: user32; Linux: an X display with XTest; macOS: osascript)')
        return report
    arm_seconds = arm_seconds if arm_seconds is not None else sys.modules[__name__].arm_seconds()
    start = time.monotonic()
    dialog = None
    main_seen = False
    while time.monotonic() - start < timeout:
        # The main window is read BEFORE the dialog, so "no dialog" is true after it was seen.
        window = find_main_window(process_id) if process_id is not None else None
        dialog = find_dialog(process_id)
        if dialog:
            break
        if window and main_seen:             # twice in a row: not a window that flashed at startup
            report['licensed'] = True
            report['main_window'] = {'title': window['title'], 'rect': list(window['rect'])}
            report['note'] = 'a license is installed: no license dialog, the main window is open'
        elif process_id is not None and not _alive(process_id):
            report['note'] = ('SystemView exited before a license dialog or its main window was seen; '
                              'a short job with a license installed ends like this too')
        if report['note']:
            report['waited_seconds'] = round(time.monotonic() - start, 2)
            return report
        main_seen = window is not None
        time.sleep(poll)
    if not dialog:
        report['waited_seconds'] = round(time.monotonic() - start, 2)
        report['note'] = ('no license dialog appeared within timeout; either it was already '
                          'answered for this session or SystemView failed to start')
        # On macOS a missing permission also reads as "no window", so ask the backend before
        # letting the user believe the dialog never appeared.
        reason = _diagnosis()
        if reason:
            report['note'] += '; or the window could not be read: ' + reason
        return report
    report['dialog_seen'] = True
    report['title'] = dialog['title']
    report['rect'] = list(dialog['rect'])
    if not auto_accept:
        report['note'] = 'auto-accept disabled; answer the dialog in the GUI'
    # `timeout` bounds the wait for the dialog and, after that, for the answer; the countdown is
    # the dialog's own and comes on top, or a V4 dialog could never be answered within 30 s.
    countdown = countdown_seconds(dialog['title'])
    report['countdown_seconds'] = countdown
    armed_at = time.monotonic() + max(arm_seconds, countdown)
    end = start + timeout + countdown
    next_press = 0.0
    hidden = False
    while time.monotonic() < end:
        current = find_dialog(process_id)
        if current is None:
            if process_id is not None and not _alive(process_id):
                report['note'] = ('the license dialog vanished but SystemView exited; the modal '
                                  'was DECLINED, not accepted (posting Return does this)')
                break
            if countdown and not report['clicks'] and find_main_window(process_id) is None:
                # Nobody can have pressed a button that is still disabled, and nothing was pressed
                # here: the dialog is only out of sight. MEASURED on macOS: switching to another
                # Space hid it, and that was reported as an accepted licence.
                hidden = True
                time.sleep(poll)
                continue
            report['answered'] = True
            break
        hidden = False
        now = time.monotonic()
        if auto_accept and now >= armed_at and now >= next_press:
            click = click_accept(current, fraction or ACCEPT_FRACTION, process_id)
            click['method'] = 'post-click' if click.get('confirmed') else 'mouse'
            report['clicks'].append(click)
            report['method'] = click['method']
            next_press = now + retry_interval
        time.sleep(poll)
    report['waited_seconds'] = round(time.monotonic() - start, 2)
    if report['answered']:
        report['note'] = 'license dialog accepted after %d press(es)' % len(report['clicks'])
    else:
        report['note'] = ((report['note'] + '; ') if report['note'] else '') + \
            ('license dialog not on screen (another Space or a full-screen app hides it)'
             if hidden else 'license dialog still present after timeout')
    if main_window_timeout > 0 and report['answered']:
        window = find_main_window(process_id, timeout=main_window_timeout)
        if window is None:
            report['note'] += ('; the SystemView main window did not appear within '
                              '%.1fs, so the launch is wedged' % main_window_timeout)
        else:
            report['main_window'] = {'title': window['title'], 'rect': list(window['rect'])}
    return report


def main():
    import argparse
    import json
    parser = argparse.ArgumentParser(description='Answer the SEGGER SystemView license dialog')
    parser.add_argument('--pid', type=int, default=None, help='only consider this process id')
    parser.add_argument('--timeout', type=float, default=30.0)
    parser.add_argument('--observe-only', action='store_true',
                        help='report the dialog without clicking (answer it by hand)')
    parser.add_argument('--fraction', nargs=2, type=float, default=list(ACCEPT_FRACTION),
                        metavar=('FX', 'FY'), help='Accept button position as a fraction of the window')
    parser.add_argument('--main-window-timeout', type=float, default=8.0,
                        help='after the dialog is gone, wait this long for the main window')
    args = parser.parse_args()
    result = accept_license(args.pid, args.timeout, auto_accept=not args.observe_only,
                            fraction=tuple(args.fraction),
                            main_window_timeout=args.main_window_timeout)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if (result['answered'] or not result['dialog_seen']) else 1


if __name__ == '__main__':
    raise SystemExit(main())
