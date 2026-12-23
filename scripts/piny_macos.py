#!/usr/bin/env python3
"""Where the host tools live on macOS, for the platform-independent search in piny_tools.

Why this is a separate module
-----------------------------
macOS looks like Linux to ``os.name`` -- both are ``posix`` -- but the places a tool ends up
are different enough that sharing one search space would make both of them worse:

  * SEGGER's macOS installers put J-Link under ``/Applications/SEGGER/JLink_V<release>`` with a
    version-less ``/Applications/SEGGER/JLink`` beside it, and spell the executables the way the
    Linux builds do (``JLinkGDBServerCLExe``, ``JLinkExe``, ``JLinkRTTLoggerExe``). The installer
    also offers to link those names into ``/usr/local/bin``.
  * SystemView is an application bundle. The program that parses the command line is
    ``SystemView.app/Contents/MacOS/SystemView``, so the bundle directory is never the right thing
    to run, and a profile that names the bundle should still work.
  * The Arm GNU Toolchain ``.pkg`` installs to
    ``/Applications/ArmGNUToolchain/<release>/arm-none-eabi/bin``; Homebrew installs a formula's
    binaries into ``/opt/homebrew/bin`` on Apple Silicon and ``/usr/local/bin`` on Intel.

The walk itself is borrowed from ``piny_linux`` -- the prefix rule, the executable-bit check, the
"version-less directory first" ordering and the same-file deduplication -- because those are
POSIX facts rather than Linux facts, and two copies of them would drift. Only the directories and
the bundle handling live here.

What is verified
----------------
The directories and spellings below come from the vendors' installers and from Homebrew's
layout, not from a Mac with all three tools installed. What IS verified is the search: the
globbing, the bundle resolution, the preference order and the dispatch from ``piny_tools`` are
unit-tested against directory trees the tests build themselves, and run on a macOS CI runner. A
wrong guess therefore reads as "tool not found, here is what I searched", never as the wrong
file being run.

Python standard library only, like the rest of the package.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import piny_linux

#: Directories walked for install patterns, in the order a user would expect them to win.
#: The SEGGER application folder comes first because that is where both SEGGER installers put
#: their files; Homebrew's two prefixes follow (Apple Silicon, then Intel), then the user's own
#: ``~/Applications``. ``%HOME%`` spellings are expanded at search time and vanish when unset.
INSTALL_BASES = (
    '/Applications/SEGGER',
    '/Applications',
    '/opt/homebrew/bin',
    '/opt/homebrew',
    '/usr/local/bin',
    '/usr/local',
    r'%HOME%/Applications',
    r'%HOME%/.local/bin',
)

#: Executable names on PATH, most preferred first. Same spellings as the Linux builds: SEGGER
#: ships one POSIX naming scheme for both.
PATH_NAMES = {
    'gdb': ('arm-none-eabi-gdb',),
    'jlink_gdb_server': ('JLinkGDBServerCLExe', 'JLinkGDBServerCL', 'JLinkGDBServerExe',
                         'JLinkGDBServer'),
    'systemview': ('SystemView',),
    'openocd': ('openocd',),
}

#: Executable-name prefixes per tool key, in preference order. The prefix rule (exact name, or the
#: name plus one of SEGGER's build suffixes) is ``piny_linux``'s, so ``JLinkGDBServerCLExe`` is
#: found and ``JLinkDevices.xml`` is not.
INSTALL_PATTERNS = {
    'gdb': (('arm-none-eabi-gdb', 'Arm GNU toolchain'),),
    'jlink_gdb_server': (('JLinkGDBServerCL', 'SEGGER J-Link GDB server'),
                         ('JLinkGDBServer', 'SEGGER J-Link GDB server (GUI build)')),
    'systemview': (('SystemView', 'SEGGER SystemView'),),
    'openocd': (('openocd', 'OpenOCD'),),
}

#: Directories globbed under each base, best first. A ``*`` is a release stamp
#: (``JLink_V878``, ``14.3.rel1``). The ``.app/Contents/MacOS`` entries are what make an
#: application bundle searchable at all: the executable inside it is the thing to run. An empty
#: entry is the base itself (``/opt/homebrew/bin``).
INSTALL_DIRS = (
    'JLink', 'JLink*',
    'SystemView/SystemView.app/Contents/MacOS', 'SystemView*/SystemView.app/Contents/MacOS',
    'SystemView.app/Contents/MacOS',
    'SEGGER/JLink', 'SEGGER/JLink*',
    'SEGGER/SystemView/SystemView.app/Contents/MacOS',
    'SEGGER/SystemView*/SystemView.app/Contents/MacOS',
    'ArmGNUToolchain/*/arm-none-eabi/bin', 'ArmGNUToolchain/*/bin',
    'arm-gnu-toolchain*/bin',
    'opt/arm-none-eabi-gdb/bin', 'opt/open-ocd/bin', 'opt/openocd/bin',
    '',
)

#: Labels per install directory glob, so a report can say whether a hit came from the version-less
#: directory the user controls or from whichever release the last installer left behind.
INSTALL_DIR_LABELS = {
    'JLink': 'version-less', 'JLink*': 'release-stamped',
    'SEGGER/JLink': 'version-less', 'SEGGER/JLink*': 'release-stamped',
    'SystemView/SystemView.app/Contents/MacOS': 'app bundle, version-less',
    'SystemView*/SystemView.app/Contents/MacOS': 'app bundle, release-stamped',
    'SEGGER/SystemView/SystemView.app/Contents/MacOS': 'app bundle, version-less',
    'SEGGER/SystemView*/SystemView.app/Contents/MacOS': 'app bundle, release-stamped',
    'SystemView.app/Contents/MacOS': 'app bundle',
    'ArmGNUToolchain/*/arm-none-eabi/bin': 'Arm .pkg, release-stamped',
    'ArmGNUToolchain/*/bin': 'Arm .pkg, release-stamped',
    'arm-gnu-toolchain*/bin': 'release-stamped',
    'opt/arm-none-eabi-gdb/bin': 'Homebrew formula',
    'opt/open-ocd/bin': 'Homebrew formula',
    'opt/openocd/bin': 'Homebrew formula',
    '': 'bin',
}

#: Executables that live beside the resolved J-Link server and are used by the trace path. SEGGER
#: spells them on macOS exactly as on Linux.
JLINK_COMPANIONS = piny_linux.JLINK_COMPANIONS

#: The name of the program inside an application bundle, per tool key. Used when a profile names
#: the bundle (``/Applications/SEGGER/SystemView/SystemView.app``) instead of the program in it.
BUNDLE_EXECUTABLES = {'systemview': ('SystemView',)}


def _expand(raw):
    """A base with ``~``/``%HOME%``/``$HOME`` expanded, or None when a variable is unset."""
    text = str(raw).replace('%HOME%', os.environ.get('HOME', '%HOME%'))
    expanded = os.path.expandvars(os.path.expanduser(text))
    if '%' in expanded or '$' in expanded:
        return None
    return expanded


def base_directories():
    """``INSTALL_BASES`` with ``$HOME`` spellings expanded and absent directories dropped."""
    resolved = []
    for raw in INSTALL_BASES:
        expanded = _expand(raw)
        if expanded and os.path.isdir(expanded) and expanded not in resolved:
            resolved.append(expanded)
    return resolved


def _directories(base):
    """Every existing directory this convention names under ``base``, as (path, label), best first."""
    found = []
    for relative in INSTALL_DIRS:
        if not relative:
            candidates = [Path(base)]
        elif '*' in relative:
            candidates = sorted(Path(base).glob(relative), key=piny_linux._version_less_first)
        else:
            candidates = [Path(base) / relative]
        for candidate in candidates:
            try:
                if candidate.is_dir() and all(candidate != known for known, _ in found):
                    found.append((candidate, INSTALL_DIR_LABELS.get(relative, 'install')))
            except OSError:
                continue
    return found


def search_install_directories(key, bases=None):
    """Every executable under ``bases`` whose name starts like this tool, as (path, label), best first.

    Prefix order is preference order, exactly as on Linux: the command-line J-Link server is asked
    for at every base before the GUI build is, so which directory happened to be walked first never
    decides which server runs.
    """
    prefixes = INSTALL_PATTERNS.get(key, ())
    if not prefixes:
        return []
    search_bases = list(bases) if bases is not None else base_directories()
    if key in ('gdb', 'systemview'):
        search_bases += piny_linux.python_bin_dirs()
    hits = []
    for prefix, label in prefixes:
        for raw_base in search_bases:
            expanded = _expand(raw_base)
            if not expanded or not os.path.isdir(expanded):
                continue
            for directory, where in _directories(expanded):
                try:
                    entries = sorted(directory.iterdir(), key=piny_linux._version_less_first)
                except OSError:
                    continue
                for entry in entries:
                    if piny_linux._matches_prefix(entry.name, prefix) and piny_linux._executable(entry):
                        hits.append((entry, label + ' (' + where + ')'))
    return piny_linux._deduplicate(hits)


def search_path(name):
    """The PATH hit for ``name``, if any. Wrapper kept separate so tests can patch one place."""
    hit = shutil.which(name)
    return Path(hit) if hit else None


def search_path_names(key):
    """One PATH hit per spelling, in preference order."""
    hits = []
    for name in PATH_NAMES.get(key, ()):
        hit = search_path(name)
        if hit is not None:
            hits.append((hit, 'PATH: ' + name))
    return hits


def resolve_bundle(key, path):
    """The program inside an application bundle, or None when ``path`` is not a usable bundle.

    ``SystemView.app`` is a directory; running it fails with a permission error that names neither
    the profile key nor the fix. A profile that names the bundle is clearly asking for the program
    in it, so that is what is used -- reported with source ``profile`` because the profile did say
    which install to use.
    """
    path = Path(path)
    if path.suffix != '.app' or not path.is_dir():
        return None
    names = BUNDLE_EXECUTABLES.get(key, ()) + (path.stem,)
    for name in names:
        candidate = path / 'Contents' / 'MacOS' / name
        if piny_linux._executable(candidate):
            return candidate
    return None


def find_tool(key, profile_value=None, bases=None, with_registry=False):
    """Locate one tool on macOS and say which step answered.

    Same contract and return shape as ``piny_tools.find_tool``: a profile value that is a real file
    always wins. A profile value that is an application bundle, or a directory holding the tool,
    is resolved to the program inside it. ``with_registry`` is accepted and ignored.
    """
    searched = ['profile', 'PATH', 'install-directories']
    explicit = None
    if profile_value:
        text = _expand(profile_value) or str(profile_value)
        candidate = Path(text)
        if candidate.is_file():
            explicit = candidate
        elif candidate.is_dir():
            explicit = resolve_bundle(key, candidate)
            if explicit is None:
                for name in PATH_NAMES.get(key, ()):
                    inner = candidate / name
                    if piny_linux._executable(inner):
                        explicit = inner
                        break
    if explicit is not None:
        return {'key': key, 'path': str(explicit), 'source': 'profile', 'exists': True,
                'searched': searched, 'found': []}
    found = piny_linux._deduplicate(search_path_names(key) + search_install_directories(key, bases))
    if found:
        path, label = found[0]
        return {'key': key, 'path': str(path), 'source': label, 'exists': True,
                'searched': searched,
                'found': [{'path': str(p), 'source': l} for p, l in found]}
    return {'key': key, 'path': str(profile_value) if profile_value else None,
            'source': 'not found' if not profile_value else 'profile value is not a file',
            'exists': False, 'searched': searched, 'found': []}


def describe():
    """What this platform search covers, for ``doctor --portable`` on a Mac."""
    return {'platform': 'macos', 'bases': base_directories(),
            'python_bin': piny_linux.python_bin_dirs(),
            'patterns': {k: [p for p, _ in v] for k, v in INSTALL_PATTERNS.items()}}
