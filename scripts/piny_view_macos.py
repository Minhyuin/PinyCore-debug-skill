#!/usr/bin/env python3
"""Answer SEGGER SystemView's blocking licence dialog on a macOS desktop session.

Why this exists
---------------
SystemView V3.60e shows a modal Qt dialog ("No Commercial-Use License | SEGGER SystemView
V3.60e") before its window is created, and while that dialog is open the process never parses
its command line -- so ``SystemView -load R.svd -export out.csv -quit`` hangs until it is killed.
An agent that wants a CPU-load number therefore has to answer the dialog itself.

macOS has neither ``PostMessageW`` nor XTest, and the platform's own window API (AppKit) is not
reachable from the standard library. What IS there on every Mac is ``osascript`` driving
System Events, which reads other applications' windows and controls through the Accessibility
API, and CoreGraphics, which ``ctypes`` can load to synthesise a mouse event. This backend is a
staircase built from those two, and the report says which step was used:

1. ``ax-press`` -- System Events lists the dialog's controls; a button whose title is ``Accept``
   (V3.60e) or ``Continue under SFL`` (V4.12a, see ``ACCEPT_LABELS``) is pressed with the
   ``AXPress`` action. No geometry is involved, so nothing can land on
   Decline by being a few pixels off. This needs Qt to publish its widgets to Accessibility,
   which Qt does on macOS -- but the Windows measurement found NO accessible children on this
   dialog, so this step may well find nothing here too.
2. ``cg-post-to-pid`` -- a left click at the computed centre of Accept, posted to the SystemView
   process with ``CGEventPostToPid``. Like the Windows posted message, it does not move the
   pointer. The centre comes from the same right-to-left layout the Windows backend measured.
3. ``cg-hid`` -- the same click through the HID event tap, which moves the real pointer, the way
   a person would. Needs the session to be unlocked and on screen.
4. An honest failure, with the reason (usually a missing permission).

Permissions
-----------
Every step needs the app that runs this script (Terminal, iTerm, the IDE hosting the agent) to be
allowed under System Settings > Privacy & Security > Accessibility; without it System Events
refuses to list controls (error -25211 / -1719) and CoreGraphics silently drops the events. The
first ``osascript`` call that talks to System Events also asks, once, for Automation permission.
``status()`` reads the Accessibility state WITHOUT prompting (``AXIsProcessTrusted``), and
``doctor`` turns a missing permission into a sentence that says where to grant it.

What is NOT verified here
-------------------------
No real SystemView dialog has been answered on a Mac yet. The unit tests pin the parsing, the
staircase order, the report shape and the permission diagnosis with every ``osascript`` and
CoreGraphics call stubbed. The dialog title, whether Qt exposes the buttons to Accessibility,
and the macOS button metrics (font, padding) are assumptions until the first real run measures
them -- exactly as the Windows numbers were measured rather than assumed.

Python standard library only (subprocess + ctypes), like the rest of the package.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import re
import shutil
import subprocess
import sys
import time

#: ``osascript`` lives here on every macOS release; PATH is consulted first in case it does not.
_OSASCRIPT = '/usr/bin/osascript'
#: Long enough for System Events to walk a dialog's controls, short enough that a first-run
#: Automation prompt nobody is looking at turns into a reported timeout instead of a hang.
SCRIPT_TIMEOUT_S = 10.0
#: When no process id is given, only processes whose name contains this are listed. Walking every
#: process's windows takes seconds and nothing here is looking for anything but SystemView.
PROCESS_NAME_HINT = 'SystemView'
#: Qt's default push-button font on macOS is the system font at 13 pt. The padding constants in
#: ``piny_view`` were measured on Windows; whether Qt's macOS style uses the same ones is NOT
#: measured -- that is why AX press is tried before any geometry.
BUTTON_FONT_PT = 13

_FRAMEWORKS = '/System/Library/Frameworks/'
_CG_PATH = _FRAMEWORKS + 'CoreGraphics.framework/CoreGraphics'
_CF_PATH = _FRAMEWORKS + 'CoreFoundation.framework/CoreFoundation'
_AS_PATH = _FRAMEWORKS + 'ApplicationServices.framework/ApplicationServices'

#: CoreGraphics event constants (CGEventTypes.h).
_LEFT_DOWN, _LEFT_UP, _MOUSE_MOVED = 1, 2, 5
_LEFT_BUTTON = 0
_HID_TAP = 0
_CLICK_STATE_FIELD = 1
_RETURN_KEYCODE = 36

#: Titles of the button that ACCEPTS the licence, compared after ``_label`` has removed the Qt
#: mnemonic ``&`` and a countdown suffix. V3.60e (the release the Windows numbers were measured on)
#: says ``Accept``. V4.12a -- read out of the macOS binary's strings, not yet seen on screen -- says
#: ``&Continue under SFL`` (SEGGER's Friendly License, for non-commercial use), with a
#: ``&Continue under SFL (%1s)`` variant that suggests a countdown before it can be pressed; the
#: dispatcher's retry loop covers that. Decline and License Manager are deliberately never here.
ACCEPT_LABELS = ('accept', 'continue under sfl')

_COUNTDOWN = re.compile(r'\s*\(\s*\d+\s*s?\s*\)\s*$')

#: The error text of the last ``osascript`` call that failed, for ``diagnose``.
_LAST_ERROR = [None]

_CG = None
_CG_FAILED = False


class CGPoint(ctypes.Structure):
    _fields_ = [('x', ctypes.c_double), ('y', ctypes.c_double)]


# --------------------------------------------------------------------------- session and permission

def osascript_path():
    """The ``osascript`` executable, or None."""
    found = shutil.which('osascript')
    if found:
        return found
    return _OSASCRIPT if os.path.isfile(_OSASCRIPT) else None


def available():
    """True on a Mac that has ``osascript``. Never runs a script, so it never prompts.

    Permission is a separate question (``accessibility_trusted``): a backend without it is still
    the right backend, and the report it gives -- "grant Accessibility here" -- is the useful one.
    """
    return sys.platform == 'darwin' and osascript_path() is not None


def accessibility_trusted():
    """Whether the hosting app may use Accessibility, read without prompting. None if unknown.

    ``AXIsProcessTrusted`` answers for the process that macOS holds responsible for this one --
    the terminal or IDE that launched Python -- which is exactly the app the user has to allow.
    """
    if sys.platform != 'darwin':
        return None
    try:
        services = ctypes.cdll.LoadLibrary(_AS_PATH)
        services.AXIsProcessTrusted.restype = ctypes.c_bool
        services.AXIsProcessTrusted.argtypes = []
        return bool(services.AXIsProcessTrusted())
    except (OSError, AttributeError):
        return None


#: What ``doctor`` prints when Accessibility is not granted. A sentence with a place to click.
ACCESSIBILITY_HINT = ('macOS: allow the app that runs these scripts (Terminal, iTerm, or the IDE '
                      'hosting the agent) under System Settings > Privacy & Security > '
                      'Accessibility, then restart that app. Without it the SystemView licence '
                      'dialog cannot be answered automatically: System Events cannot list its '
                      'buttons and CoreGraphics drops synthetic clicks.')
AUTOMATION_HINT = ('macOS: the first automatic answer asks once for permission to control '
                   '"System Events" (Privacy & Security > Automation); allow it, or answer the '
                   'dialog by hand with --no-auto-accept-license.')


def status():
    """What ``doctor`` reports about this backend. Read-only: no script is run, nothing prompts."""
    trusted = accessibility_trusted()
    problems = []
    if trusted is False:
        problems.append(ACCESSIBILITY_HINT)
    return {'backend': 'piny_view_macos', 'osascript': osascript_path(),
            'accessibility_trusted': trusted, 'ready': bool(available() and trusted),
            'problems': problems, 'notes': [AUTOMATION_HINT]}


def diagnose():
    """Why a lookup may have found nothing, as one sentence, or None when nothing is known.

    A missing permission and a missing dialog look identical from the dispatcher's loop -- both are
    "no window" -- so the dispatcher asks here before telling the user the dialog never appeared.
    """
    error = _LAST_ERROR[0] or ''
    if accessibility_trusted() is False or '-25211' in error or '-1719' in error \
            or 'assistive access' in error.lower():
        return ACCESSIBILITY_HINT
    if '-1743' in error or 'not authorized to send apple events' in error.lower():
        return AUTOMATION_HINT.replace('the first automatic answer asks once for',
                                       'this app was refused')
    if 'timed out' in error:
        return ('osascript timed out talking to System Events; macOS may be waiting for an '
                'Automation permission prompt on screen. ' + AUTOMATION_HINT)
    return None


def _run_script(script, *args, timeout=SCRIPT_TIMEOUT_S):
    """Run one AppleScript, return ``(ok, stdout, stderr)``. Never raises.

    The single primitive every lookup goes through, so a test can stub one name and the whole
    module reads as a desktop with whatever windows the test describes.
    """
    executable = osascript_path()
    if executable is None:
        _LAST_ERROR[0] = 'osascript not found'
        return False, '', 'osascript not found'
    try:
        proc = subprocess.run([executable, '-e', script] + [str(a) for a in args],
                              capture_output=True, text=True, errors='replace', timeout=timeout)
    except subprocess.TimeoutExpired:
        _LAST_ERROR[0] = 'osascript timed out after %.0fs' % timeout
        return False, '', _LAST_ERROR[0]
    except OSError as exc:
        _LAST_ERROR[0] = str(exc)
        return False, '', str(exc)
    if proc.returncode != 0:
        _LAST_ERROR[0] = (proc.stderr or '').strip() or ('osascript exit %d' % proc.returncode)
        return False, proc.stdout, proc.stderr
    _LAST_ERROR[0] = None
    return True, proc.stdout, proc.stderr


# --------------------------------------------------------------------------- AppleScript sources

_WINDOWS_SCRIPT = '''on run argv
	set wanted to item 1 of argv
	set hint to item 2 of argv
	set out to ""
	tell application "System Events"
		if wanted is "" then
			set procs to every process whose name contains hint
		else
			set procs to every process whose unix id is (wanted as integer)
		end if
		repeat with p in procs
			set procId to unix id of p
			set n to count of windows of p
			repeat with i from 1 to n
				try
					set w to window i of p
					set {x, y} to position of w
					set {ww, hh} to size of w
					set t to name of w
					if t is missing value then set t to ""
					set out to out & procId & tab & i & tab & x & tab & y & tab & ww & tab & hh & tab & t & linefeed
				end try
			end repeat
		end repeat
	end tell
	return out
end run'''

#: Front-to-back owners of the on-screen windows holding a point. JXA, because CoreGraphics returns
#: the list as CoreFoundation objects. Reads geometry only, so it needs no screen-recording grant.
_OWNER_SCRIPT = '''ObjC.import("CoreGraphics");
function run(argv) {
  const x = parseFloat(argv[0]), y = parseFloat(argv[1]);
  const all = ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo(17, 0)));
  const hit = all.filter(w => w.kCGWindowLayer >= 0 && w.kCGWindowAlpha > 0 &&
    ["Window Server", "Dock"].indexOf(w.kCGWindowOwnerName) < 0 &&
    x >= w.kCGWindowBounds.X && x < w.kCGWindowBounds.X + w.kCGWindowBounds.Width &&
    y >= w.kCGWindowBounds.Y && y < w.kCGWindowBounds.Y + w.kCGWindowBounds.Height);
  return hit.length ? String(hit[0].kCGWindowOwnerPID) : "";
}'''

_CHILDREN_SCRIPT = '''on run argv
	set procId to (item 1 of argv) as integer
	set winIndex to (item 2 of argv) as integer
	set out to ""
	tell application "System Events"
		set p to first process whose unix id is procId
		set elems to entire contents of window winIndex of p
		set j to 0
		repeat with e in elems
			set j to j + 1
			try
				set r to role of e
				set t to ""
				try
					set t to name of e
				end try
				if t is missing value then set t to ""
				set {x, y} to position of e
				set {ww, hh} to size of e
				set out to out & j & tab & r & tab & x & tab & y & tab & ww & tab & hh & tab & t & linefeed
			end try
		end repeat
	end tell
	return out
end run'''

_PRESS_SCRIPT = '''on run argv
	set procId to (item 1 of argv) as integer
	set winIndex to (item 2 of argv) as integer
	set itemIndex to (item 3 of argv) as integer
	tell application "System Events"
		set p to first process whose unix id is procId
		perform action "AXPress" of item itemIndex of (entire contents of window winIndex of p)
	end tell
	return "pressed"
end run'''

_TEXT_WIDTH_SCRIPT = '''use framework "AppKit"
use scripting additions
on run argv
	set label to item 1 of argv
	set pts to (item 2 of argv) as real
	set f to current application's NSFont's systemFontOfSize:pts
	set attrs to current application's NSDictionary's dictionaryWithObject:f forKey:(current application's NSFontAttributeName)
	set s to current application's NSString's stringWithString:label
	set sz to s's sizeWithAttributes:attrs
	try
		return (width of sz) as text
	on error
		return (item 1 of sz) as text
	end try
end run'''


# --------------------------------------------------------------------------- parsing

def _number(text):
    return int(round(float(text.strip().replace(',', '.'))))


def _parse_windows(text):
    """Entries from the window script's tab-separated lines. Malformed lines are skipped."""
    found = []
    for line in (text or '').splitlines():
        fields = line.split('\t', 6)
        if len(fields) < 6:
            continue
        try:
            pid, index = int(fields[0]), int(fields[1])
            x, y, width, height = (_number(f) for f in fields[2:6])
        except ValueError:
            continue
        title = fields[6].strip() if len(fields) > 6 else ''
        found.append({'hwnd': (pid, index), 'title': title, 'class': 'AXWindow',
                      'rect': (x, y, x + width, y + height), 'pid': pid})
    return found


def _parse_children(hwnd, text):
    """Control entries from the children script, with ``hwnd`` = (pid, window, item)."""
    found = []
    for line in (text or '').splitlines():
        fields = line.split('\t', 6)
        if len(fields) < 6:
            continue
        try:
            item = int(fields[0])
            x, y, width, height = (_number(f) for f in fields[2:6])
        except ValueError:
            continue
        found.append({'hwnd': (hwnd[0], hwnd[1], item), 'class': fields[1].strip(),
                      'text': fields[6].strip() if len(fields) > 6 else '',
                      'rect': (x, y, x + width, y + height)})
    return found


def _window_handle(hwnd):
    """``(pid, window index)`` out of a handle, or None for anything that is not one."""
    if isinstance(hwnd, (tuple, list)) and len(hwnd) >= 2:
        try:
            return int(hwnd[0]), int(hwnd[1])
        except (TypeError, ValueError):
            return None
    return None


# --------------------------------------------------------------------------- window lookups

def windows(process_id=None):
    """Top-level windows of SystemView (or of ``process_id``), as entries. Empty on any failure."""
    if not available():
        return []
    ok, out, _ = _run_script(_WINDOWS_SCRIPT, '' if process_id is None else int(process_id),
                             PROCESS_NAME_HINT)
    return _parse_windows(out) if ok else []


def _enumerate_windows(lib=None):
    """Every candidate top-level window. ``lib`` is the dispatcher's forwarding signature."""
    return windows()


def child_windows(hwnd):
    """The controls inside a window, as entries with role in ``class`` and title in ``text``.

    Unlike X11, a Mac CAN read another application's controls -- through Accessibility -- so this is
    the list the AX press step chooses from. Empty means either a toolkit that publishes nothing or
    a missing permission; ``diagnose`` tells the two apart.
    """
    handle = _window_handle(hwnd)
    if handle is None or not available():
        return []
    ok, out, _ = _run_script(_CHILDREN_SCRIPT, handle[0], handle[1])
    return _parse_children(handle, out) if ok else []


def _child_text(parent):
    """The titles of a window's controls, newline-joined. '' when none are published."""
    return '\n'.join(child['text'] for child in child_windows(parent) if child.get('text'))


def find_dialog(process_id=None):
    """The licence dialog's window, or None."""
    from piny_view import DIALOG_TITLE
    marker = DIALOG_TITLE.casefold()
    for entry in windows(process_id):
        if marker in (entry['title'] or '').casefold():
            return entry
    return None


#: V4.12a boxes as measured on macOS: the button centre from the RIGHT and BOTTOM edge, in points.
#: Qt publishes no button there, and theirs sits bottom right, not in the middle.
V4_INFO_BUTTON = (45, 24)
#: "SystemView overflow events recorded." has no title; its size is the only thing that names it.
V4_OVERFLOW_SIZE = (420, 191)
V4_OVERFLOW_BUTTON = (62, 40)


def _is_overflow_box(entry):
    left, top, right, bottom = entry['rect']
    return not (entry['title'] or '').strip() and \
        abs(right - left - V4_OVERFLOW_SIZE[0]) <= 2 and abs(bottom - top - V4_OVERFLOW_SIZE[1]) <= 2


def find_message_box(process_id=None):
    """A modal box raised over the main window, or None. Matched by title, as on X11.

    V4 appends " | SEGGER SystemView V4.12a" to the box titles, so the known names are looked for
    first: a test for the main window's title would skip every V4 box. Any other window, such as a
    save panel or an unknown question, is not a message box and is never pressed.
    """
    from piny_view import _MESSAGEBOX_TITLES
    for entry in windows(process_id):
        folded = (entry['title'] or '').casefold()
        if any(folded.startswith(known.casefold()) for known in _MESSAGEBOX_TITLES) or \
                _is_overflow_box(entry):
            return entry
    return None


def find_main_window(process_id=None, timeout=0.0, poll=0.25):
    """The SystemView main window, waiting up to ``timeout`` seconds for it to appear."""
    from piny_view import DIALOG_TITLE, MAIN_TITLE, _MESSAGEBOX_TITLES
    main, dialog = MAIN_TITLE.casefold(), DIALOG_TITLE.casefold()
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        for entry in windows(process_id):
            folded = (entry['title'] or '').casefold()
            if main in folded and dialog not in folded and \
                    not any(folded.startswith(known.casefold()) for known in _MESSAGEBOX_TITLES):
                return entry
        if time.monotonic() >= deadline:
            return None
        time.sleep(min(poll, 0.25))


def _rect_now(window):
    handle = _window_handle(window.get('hwnd'))
    if handle is None:
        return None
    for entry in windows(handle[0]):
        if entry['hwnd'] == handle:
            return entry['rect']
    return None


def _stable_rect(window, timeout=5.0, interval=0.15):
    """Wait until the window's rectangle stops changing, then return it (None once it is gone)."""
    previous = None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = _rect_now(window)
        if current is None:
            return previous
        if current == previous:
            return current
        previous = current
        time.sleep(interval)
    return previous


def _client_size(window):
    """The window's size in points. The title bar is included; the layout is bottom-anchored."""
    rect = window.get('rect')
    if not rect:
        return None
    return rect[2] - rect[0], rect[3] - rect[1]


def _text_width(text, extent=BUTTON_FONT_PT):
    """Width of ``text`` in the macOS system font at ``extent`` points, or None.

    Measured by AppKit through AppleScriptObjC, which needs no permission. None rather than a guess
    when it cannot be measured: this feeds a click position, and an invented width moves a press
    somewhere it was never verified to land.
    """
    if not text:
        return None
    ok, out, _ = _run_script(_TEXT_WIDTH_SCRIPT, text, extent)
    if not ok:
        return None
    try:
        return int(round(float(out.strip().replace(',', '.'))))
    except ValueError:
        return None


#: V4.12a's button row, measured on macOS from a 620x303 pt dialog: (left, right) of each button
#: from the dialog's RIGHT edge and (top, bottom) from its BOTTOM edge. V4 has a fourth button, and
#: its accepting one is much wider, so the V3.60e rule below does not describe this row.
V4_BUTTONS = {'Decline': (83, 11), 'Accept': (284, 99), 'Request License Key': (451, 300),
              'License Manager': (609, 481)}
V4_BUTTON_ROW = (30, 9)


def button_layout(window, client=None):
    """Where the licence dialog's three buttons are, in SCREEN points (top-left origin).

    The layout rule is the one measured on Windows -- right to left Decline, Accept, License
    Manager, each as wide as its label plus padding -- computed with the macOS system font. The
    font is a macOS fact; the padding is still the Windows measurement, so on a Mac this is an
    assumption. An empty dict means a label could not be measured and no position is offered.
    """
    from piny_view import (BUTTON_BOTTOM_PX, BUTTON_EDGE_PX, BUTTON_GAP_PX, BUTTON_HEIGHT_PX,
                           BUTTON_PAD_PX, countdown_seconds)
    rect = window.get('rect')
    if not rect:
        return {}
    left, top, right, bottom = rect
    width, height = client or (right - left, bottom - top)
    if width < 100 or height < 60:
        return {}
    if countdown_seconds(window.get('title')):
        y = bottom - sum(V4_BUTTON_ROW) // 2
        return {name: {'centre': (right - (far + near) // 2, y), 'span': [right - far, right - near],
                       'client': [width, height],
                       'label': 'Continue under SFL' if name == 'Accept' else name}
                for name, (far, near) in V4_BUTTONS.items()}
    result = {}
    x = width - BUTTON_EDGE_PX
    for name in ('Decline', 'Accept', 'License Manager'):
        label = _text_width(name)
        if label is None:
            return {}
        span = label + 2 * BUTTON_PAD_PX
        x -= span
        centre = (left + x + span // 2, top + height - BUTTON_BOTTOM_PX - BUTTON_HEIGHT_PX // 2)
        result[name] = {'centre': centre, 'span': [left + x, left + x + span],
                        'client': [width, height], 'label': name}
        x -= BUTTON_GAP_PX
    return result


# --------------------------------------------------------------------------- input

def _coregraphics():
    """CoreGraphics with the few signatures used here declared, or None when it cannot load."""
    global _CG, _CG_FAILED
    if _CG is not None or _CG_FAILED:
        return _CG
    try:
        cg = ctypes.cdll.LoadLibrary(_CG_PATH)
        cf = ctypes.cdll.LoadLibrary(_CF_PATH)
        cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
        cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, CGPoint,
                                               ctypes.c_uint32]
        cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
        cg.CGEventSetIntegerValueField.restype = None
        cg.CGEventSetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                                   ctypes.c_int64]
        cg.CGEventPostToPid.restype = None
        cg.CGEventPostToPid.argtypes = [ctypes.c_int, ctypes.c_void_p]
        cg.CGEventPost.restype = None
        cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        cf.CFRelease.restype = None
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cg.CFRelease = cf.CFRelease
        _CG = cg
    except (OSError, AttributeError):
        _CG_FAILED = True
    return _CG


def _send_click(point, pid=None):
    """One left press/release at ``point``. Posted to ``pid`` when given, else through the HID tap.

    Returns the method name, or None when CoreGraphics is unavailable. CoreGraphics gives no
    delivery receipt -- an event dropped for want of Accessibility permission looks the same as one
    delivered -- so the caller confirms by looking for the dialog afterwards, never by this value.
    """
    cg = _coregraphics()
    if cg is None:
        return None
    where = CGPoint(float(point[0]), float(point[1]))
    if pid is None:
        moved = cg.CGEventCreateMouseEvent(None, _MOUSE_MOVED, where, _LEFT_BUTTON)
        if moved:
            cg.CGEventPost(_HID_TAP, moved)
            cg.CFRelease(moved)
    for kind in (_LEFT_DOWN, _LEFT_UP):
        event = cg.CGEventCreateMouseEvent(None, kind, where, _LEFT_BUTTON)
        if not event:
            return None
        cg.CGEventSetIntegerValueField(event, _CLICK_STATE_FIELD, 1)
        if pid is None:
            cg.CGEventPost(_HID_TAP, event)
        else:
            cg.CGEventPostToPid(int(pid), event)
        cg.CFRelease(event)
        time.sleep(0.05)
    return 'cg-hid' if pid is None else 'cg-post-to-pid'


def _owner_at(point):
    """The pid whose window is frontmost at a screen point, or None when that is unknown."""
    osascript = osascript_path()
    if osascript is None:
        return None
    try:
        done = subprocess.run([osascript, '-l', 'JavaScript', '-e', _OWNER_SCRIPT,
                               str(point[0]), str(point[1])],
                              capture_output=True, text=True, timeout=SCRIPT_TIMEOUT_S)
        return int(done.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _pointer_click(window, point):
    """Click with the real pointer, but only where this window is what the user would hit.

    MEASURED: while the user worked in a full-screen app on another Space, the dialog was not on
    screen and a pointer click at its position would have landed in the user's own window.
    """
    if _owner_at(point) != _window_pid(window):
        return None
    return _send_click(point)


def _window_pid(window):
    handle = _window_handle(window.get('hwnd'))
    return handle[0] if handle else window.get('pid')


def post_click(window, point):
    """Click a point of a window by posting to its process, without moving the pointer."""
    method = _send_click(point, _window_pid(window))
    return {'clicked': method is not None, 'x': int(point[0]), 'y': int(point[1]),
            'method': method, 'confirmed': False}


def post_enter(window):
    """Post Return to a window's process. Recorded as a dead end: it DECLINES the licence.

    Kept for the same reason as on the other platforms: the dialog disappears for both answers, so
    a script that posts Return and sees it go concludes it succeeded while SystemView exits rc=1.
    """
    cg = _coregraphics()
    pid = _window_pid(window)
    if cg is None or pid is None:
        return {'posted': False, 'method': None, 'reason': 'CoreGraphics or the pid is unavailable'}
    for down in (True, False):
        event = cg.CGEventCreateKeyboardEvent(None, _RETURN_KEYCODE, down)
        if event:
            cg.CGEventPostToPid(int(pid), event)
            cg.CFRelease(event)
    return {'posted': True, 'keydown': True, 'keyup': True, 'hwnd': window.get('hwnd'),
            'method': 'cg-return-declines'}


def click_point(window, point, settle=0.35):
    """Press the real pointer at a point of the screen, the way a user would."""
    time.sleep(settle)
    method = _pointer_click(window, point)
    return {'clicked': method is not None, 'x': int(point[0]), 'y': int(point[1]),
            'method': method, 'confirmed': method is not None}


def ax_press(control):
    """Press a control found by ``child_windows`` with the Accessibility ``AXPress`` action."""
    handle = control.get('hwnd')
    if not (isinstance(handle, (tuple, list)) and len(handle) == 3):
        return False
    ok, _, _ = _run_script(_PRESS_SCRIPT, int(handle[0]), int(handle[1]), int(handle[2]))
    return ok


def _label(text):
    """A button title reduced to what ``ACCEPT_LABELS`` lists: no ``&``, no ``(5s)``, casefolded."""
    return _COUNTDOWN.sub('', (text or '').replace('&', '')).strip().casefold()


def _accept_control(window):
    """The dialog's accepting button as published to Accessibility, or None.

    Matched by title only (``ACCEPT_LABELS``). A button with any other title is never pressed by
    this step, which is the whole point of trying it first: the measured trap on this dialog is that
    the button a position guess reaches is Decline.
    """
    for child in child_windows(window['hwnd']):
        if 'button' in (child.get('class') or '').casefold() and \
                _label(child.get('text')) in ACCEPT_LABELS:
            return child
    return None


def _gone(process_id, window):
    """True once the dialog is no longer listed."""
    time.sleep(0.35)
    pid = process_id if process_id is not None else _window_pid(window)
    return find_dialog(pid) is None


def click_accept(window, fraction=(0.80, 0.90), process_id=None):
    """Press the dialog's Accept button through the staircase in the module docstring.

    Each step is confirmed by the dialog going away before the next one is tried, and every attempt
    is listed in ``attempts`` so a failed run says what was tried and in which order.
    """
    attempts = []
    control = _accept_control(window)
    if control is not None:
        pressed = ax_press(control)
        attempts.append({'method': 'ax-press', 'ok': pressed, 'rect': list(control['rect'])})
        if pressed and _gone(process_id, window):
            return {'clicked': True, 'method': 'ax-press', 'confirmed': True, 'where': 'ax',
                    'x': (control['rect'][0] + control['rect'][2]) // 2,
                    'y': (control['rect'][1] + control['rect'][3]) // 2, 'attempts': attempts}
    rect = _stable_rect(window) or window.get('rect')
    if not rect:
        return {'clicked': False, 'method': None, 'confirmed': False,
                'reason': 'the dialog disappeared', 'attempts': attempts}
    measured = dict(window, rect=rect)
    layout = button_layout(measured)
    points = []
    if 'Accept' in layout:
        points.append((layout['Accept']['centre'], 'layout'))
    else:
        left, top, right, bottom = rect
        points.append(((left + int((right - left) * fraction[0]),
                        top + int((bottom - top) * fraction[1])), 'fraction'))
    pid = _window_pid(window)
    for point, where in points:
        # Posted to the process first (no pointer movement), then the real pointer.
        steps = ([(pid, 'cg-post-to-pid')] if pid is not None else []) + [(None, 'cg-hid')]
        for target, name in steps:
            method = _send_click(point, target) if target is not None else \
                _pointer_click(window, point)
            attempts.append({'method': method or name, 'ok': method is not None,
                             'point': [int(point[0]), int(point[1])], 'where': where})
            if method and _gone(process_id, window):
                return {'clicked': True, 'x': int(point[0]), 'y': int(point[1]),
                        'method': method, 'confirmed': True, 'where': where,
                        'button': layout or None, 'attempts': attempts}
    report = {'clicked': any(a['ok'] for a in attempts), 'method': None, 'confirmed': False,
              'attempts': attempts, 'button': layout or None}
    reason = diagnose()
    if reason:
        report['reason'] = reason
    elif _coregraphics() is None:
        report['reason'] = 'CoreGraphics could not be loaded, so no click could be sent'
    return report


def find_default_button(window):
    """The button-like control of a box, as a point at its centre, or None.

    The same shape rule as the other backends, deliberately (a button is 50 px or wider, 15-60 px
    tall, between 1:1 and 8:1, in the bottom 30 % of the window; the SMALLEST qualifying control
    wins). A control whose role says it is a button is preferred when Accessibility publishes one.
    """
    rect = window.get('rect') or _stable_rect(window)
    if rect is None:
        return None
    left, top, right, bottom = rect
    height = bottom - top
    candidates = []
    for child in child_windows(window['hwnd']):
        c_left, c_top, c_right, c_bottom = child['rect']
        width, child_height = c_right - c_left, c_bottom - c_top
        if width < 50 or child_height < 15 or child_height > 60:
            continue
        if not 1.0 <= width / child_height <= 8.0:
            continue
        if c_top < bottom - height * 0.3:
            continue
        is_button = 'button' in (child.get('class') or '').casefold()
        candidates.append((not is_button, width * child_height, child['rect']))
    if not candidates:
        return None
    _, _, (c_left, c_top, c_right, c_bottom) = min(candidates)
    return {'point': ((c_left + c_right) // 2, (c_top + c_bottom) // 2),
            'rect': [c_left, c_top, c_right, c_bottom]}


def dismiss_message_box(process_id=None, fraction=None):
    """Read and close one open SystemView message box. Returns None when there is none."""
    from piny_view import countdown_seconds
    box = find_message_box(process_id)
    if box is None:
        return None
    children = child_windows(box['hwnd'])
    report = {'title': box['title'], 'text': _child_text(box['hwnd']), 'rect': list(box['rect']),
              'child_windows': len(children), 'button': None, 'dismissed': None}
    button = find_default_button(box)
    report['button'] = button
    if button is not None:
        report['dismissed'] = click_point(box, button['point'])
    elif _is_overflow_box(box) or countdown_seconds(box['title']):
        dx, dy = V4_OVERFLOW_BUTTON if _is_overflow_box(box) else V4_INFO_BUTTON
        report['dismissed'] = click_point(box, (box['rect'][2] - dx, box['rect'][3] - dy))
    else:
        left, top, right, bottom = box['rect']
        fx, fy = fraction or (0.5, 0.88)
        report['dismissed'] = click_point(box, (left + int((right - left) * fx),
                                                top + int((bottom - top) * fy)))
    return report


def main():
    import argparse
    import json
    parser = argparse.ArgumentParser(description='Answer the SEGGER SystemView license dialog')
    parser.add_argument('--pid', type=int, default=None, help='only consider this process id')
    parser.add_argument('--timeout', type=float, default=30.0)
    parser.add_argument('--observe-only', action='store_true',
                        help='report the dialog without clicking (answer it by hand)')
    parser.add_argument('--status', action='store_true',
                        help='only report the permission state; runs no script')
    args = parser.parse_args()
    if args.status:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
        return 0
    from piny_view import accept_license
    result = accept_license(args.pid, args.timeout, auto_accept=not args.observe_only,
                            main_window_timeout=8.0)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if (result['answered'] or not result['dialog_seen']) else 1


if __name__ == '__main__':
    raise SystemExit(main())
