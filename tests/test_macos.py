#!/usr/bin/env python3
"""Tests for the macOS search space (scripts/piny_macos.py) and its dispatch from piny_tools.

These run on every platform, like the Linux ones: what they check is the search itself -- which
directories are walked, how an application bundle is resolved, which candidate wins -- against
directory trees the tests build. Whether SEGGER and Arm really install to those places on a given
Mac is not something a unit test can know; the first ``doctor --portable`` on a Mac with the tools
installed is that measurement (see references/portability.md).
"""
from __future__ import annotations

import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import piny_debug as d                                         # noqa: E402
import piny_linux as pl                                        # noqa: E402
import piny_macos as pm                                        # noqa: E402
import piny_tools as pt                                        # noqa: E402
import piny_view as v                                          # noqa: E402


def touch(path, mode=0o755):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'')
    try:
        path.chmod(mode)
    except OSError:                       # pragma: no cover - a filesystem without modes
        pass
    return path


class SearchSpaceTests(unittest.TestCase):
    def test_the_vendor_and_homebrew_locations_are_searched(self):
        for base in ('/Applications/SEGGER', '/Applications', '/opt/homebrew/bin', '/usr/local/bin'):
            self.assertIn(base, pm.INSTALL_BASES)

    def test_unset_home_drops_out_instead_of_being_searched_literally(self):
        with mock.patch.dict('os.environ', {}, clear=True):
            bases = pm.base_directories()
        self.assertTrue(all('%' not in b and '$' not in b for b in bases))

    def test_the_version_less_jlink_directory_wins_over_a_release_stamped_one(self):
        # /Applications/SEGGER/JLink is the name the user controls; JLink_V878 is whatever the last
        # installer left behind.
        with tempfile.TemporaryDirectory() as t:
            stamped = touch(Path(t) / 'JLink_V878' / 'JLinkGDBServerCLExe')
            plain = touch(Path(t) / 'JLink' / 'JLinkGDBServerCLExe')
            hits = pm.search_install_directories('jlink_gdb_server', bases=[t])
        self.assertEqual(hits[0][0], plain)
        self.assertIn(stamped, [path for path, _ in hits])
        self.assertIn('version-less', hits[0][1])

    def test_the_command_line_server_is_preferred_over_the_gui_build(self):
        with tempfile.TemporaryDirectory() as t:
            touch(Path(t) / 'JLink' / 'JLinkGDBServerExe')
            cli = touch(Path(t) / 'JLink' / 'JLinkGDBServerCLExe')
            touch(Path(t) / 'JLink' / 'JLinkDevices.xml')
            hits = pm.search_install_directories('jlink_gdb_server', bases=[t])
        self.assertEqual(hits[0][0], cli)
        self.assertNotIn('JLinkDevices.xml', [path.name for path, _ in hits])

    def test_systemview_is_found_inside_its_application_bundle(self):
        with tempfile.TemporaryDirectory() as t:
            program = touch(Path(t) / 'SystemView_V360e' / 'SystemView.app' / 'Contents' / 'MacOS'
                            / 'SystemView')
            hits = pm.search_install_directories('systemview', bases=[t])
        self.assertEqual(hits[0][0], program)
        self.assertIn('app bundle', hits[0][1])

    def test_the_arm_pkg_layout_is_found(self):
        with tempfile.TemporaryDirectory() as t:
            gdb = touch(Path(t) / 'ArmGNUToolchain' / '14.3.rel1' / 'arm-none-eabi' / 'bin'
                        / 'arm-none-eabi-gdb')
            with mock.patch.object(pl, 'python_bin_dirs', return_value=[]):
                hits = pm.search_install_directories('gdb', bases=[t])
        self.assertEqual(hits[0][0], gdb)
        self.assertIn('Arm .pkg', hits[0][1])

    def test_a_homebrew_bin_directory_is_searched_as_is(self):
        with tempfile.TemporaryDirectory() as t:
            gdb = touch(Path(t) / 'arm-none-eabi-gdb')
            with mock.patch.object(pl, 'python_bin_dirs', return_value=[]):
                hits = pm.search_install_directories('gdb', bases=[t])
        self.assertEqual(hits[0][0], gdb)

    def test_a_bundle_named_in_the_profile_resolves_to_the_program_inside_it(self):
        # Running SystemView.app itself fails with a permission error that names neither the key
        # nor the fix; the profile clearly meant the program in it.
        with tempfile.TemporaryDirectory() as t:
            bundle = Path(t) / 'SystemView.app'
            program = touch(bundle / 'Contents' / 'MacOS' / 'SystemView')
            report = pm.find_tool('systemview', str(bundle))
        self.assertTrue(report['exists'])
        self.assertEqual(report['source'], 'profile')
        self.assertEqual(report['path'], str(program))

    def test_a_profile_file_always_wins(self):
        with tempfile.TemporaryDirectory() as t:
            mine = touch(Path(t) / 'mine' / 'arm-none-eabi-gdb')
            with mock.patch.object(pm, 'search_path', return_value=Path('/opt/homebrew/bin/x')):
                report = pm.find_tool('gdb', str(mine))
        self.assertEqual(report['path'], str(mine))
        self.assertEqual(report['source'], 'profile')

    def test_a_missing_tool_reports_what_was_searched(self):
        with mock.patch.object(pm, 'search_path', return_value=None), \
             mock.patch.object(pm, 'search_install_directories', return_value=[]):
            report = pm.find_tool('jlink_gdb_server', 'C:/Program Files/SEGGER/JLink/x.exe')
        self.assertFalse(report['exists'])
        self.assertEqual(report['source'], 'profile value is not a file')
        self.assertEqual(report['searched'], ['profile', 'PATH', 'install-directories'])

    def test_companions_use_the_posix_spelling(self):
        self.assertIn('JLinkExe', pm.JLINK_COMPANIONS)
        self.assertNotIn('JLink.exe', pm.JLINK_COMPANIONS)

    def test_describe_names_the_platform(self):
        report = pm.describe()
        self.assertEqual(report['platform'], 'macos')
        self.assertIn('systemview', report['patterns'])


class DispatchTests(unittest.TestCase):
    def fake(self, name, platform):
        return mock.patch.multiple(pt, os=types.SimpleNamespace(name=name, path=pt.os.path),
                                   sys=types.SimpleNamespace(platform=platform))

    def test_a_mac_is_not_searched_with_the_linux_vocabulary(self):
        with self.fake('posix', 'darwin'):
            self.assertEqual(pt.platform_key(), 'darwin')
        with self.fake('posix', 'linux'):
            self.assertEqual(pt.platform_key(), 'posix')
        with self.fake('nt', 'win32'):
            self.assertEqual(pt.platform_key(), 'nt')

    def test_the_inventory_map_names_the_macos_module(self):
        self.assertEqual(pt.PLATFORM_INVENTORY['darwin'], 'piny_macos')
        self.assertIs(pt.inventory('darwin'), pm)
        self.assertIs(pt.inventory('posix'), pl, 'Linux must keep its own module')
        self.assertEqual(pt.default_bases('darwin'), pm.INSTALL_BASES)
        self.assertEqual(pt.path_names('jlink_gdb_server', 'darwin'),
                         pm.PATH_NAMES['jlink_gdb_server'])

    def test_a_mac_lookup_is_answered_by_the_macos_module_only(self):
        calls = []

        def fake_find(key, value=None, bases=None, with_registry=False):
            calls.append(key)
            return {'key': key, 'path': '/opt/homebrew/bin/' + key, 'source': 'PATH: x',
                    'exists': True, 'searched': ['profile', 'PATH', 'install-directories'],
                    'found': []}

        with mock.patch.object(pt, 'inventory', return_value=pm), \
             mock.patch.object(pm, 'find_tool', side_effect=fake_find), \
             mock.patch.object(pl, 'find_tool') as linux, \
             mock.patch.object(pt, 'search_install_directories') as windows:
            report = pt.find_tool('gdb')
        self.assertEqual(calls, ['gdb'])
        self.assertEqual(report['path'], '/opt/homebrew/bin/gdb')
        self.assertFalse(linux.called)
        self.assertFalse(windows.called)

    def test_the_registry_is_not_searched_on_a_mac(self):
        with mock.patch.object(pt, 'inventory', return_value=pm), \
             mock.patch.object(pm, 'search_path', return_value=None), \
             mock.patch.object(pm, 'search_install_directories', return_value=[]):
            report = pt.discover({'probe': 'jlink', 'gdb': '/x/arm-none-eabi-gdb',
                                  'jlink_gdb_server': '/x/JLinkGDBServerCLExe'})
        self.assertNotIn('registry', report['tools']['gdb']['searched'])


class SystemViewSampleTests(unittest.TestCase):
    def test_the_sample_beside_the_bundle_is_found_on_macos(self):
        # Measured on SystemView V4.12a for macOS: Sample/ is a sibling of SystemView.app, not of
        # the program inside it, so the Windows rule ("beside the executable") misses it.
        with tempfile.TemporaryDirectory() as t:
            root = Path(t) / 'SystemView_V412a'
            program = touch(root / 'SystemView.app' / 'Contents' / 'MacOS' / 'SystemView')
            sample = touch(root / 'Sample' / 'OS_IP_WebServer.SVDat', mode=0o644)
            self.assertEqual(d.systemview_sample(program), sample)

    def test_the_sample_beside_the_executable_still_wins_elsewhere(self):
        with tempfile.TemporaryDirectory() as t:
            program = touch(Path(t) / 'SystemView.exe')
            sample = touch(Path(t) / 'Sample' / 'OS_IP_WebServer.SVDat', mode=0o644)
            self.assertEqual(d.systemview_sample(program), sample)

    def test_a_missing_sample_names_the_conventional_place(self):
        with tempfile.TemporaryDirectory() as t:
            program = touch(Path(t) / 'X.app' / 'Contents' / 'MacOS' / 'SystemView')
            self.assertEqual(d.systemview_sample(program),
                             program.parent / 'Sample' / 'OS_IP_WebServer.SVDat')


class DoctorTests(unittest.TestCase):
    def profile(self, directory):
        payload = {'name': 'mac', 'project': directory, 'elf': 'build/app.elf', 'probe': 'jlink',
                   'gdb': '/gone/arm-none-eabi-gdb', 'jlink_gdb_server': '/gone/JLinkGDBServerCLExe',
                   'systemview': '/gone/SystemView.app'}
        path = Path(directory) / 'p.json'
        path.write_text(json.dumps(payload), encoding='utf-8')
        return d.load_profile(path, discover_tools=False)

    def test_a_missing_accessibility_permission_becomes_a_problem_with_a_place_to_fix_it(self):
        import piny_view_macos as mac
        with tempfile.TemporaryDirectory() as t:
            profile = self.profile(t)
            with mock.patch.object(v, 'backend', return_value=mac), \
                 mock.patch.object(mac, 'accessibility_trusted', return_value=False), \
                 mock.patch.object(mac, 'osascript_path', return_value='/usr/bin/osascript'), \
                 mock.patch.object(mac, '_run_script') as script, \
                 mock.patch.object(d, 'tick_symbol_from_elf', return_value=None):
                report = d.doctor(profile)
        self.assertFalse(script.called, 'doctor must not run an AppleScript (it can prompt)')
        self.assertEqual(report['license_dialog']['backend'], 'piny_view_macos')
        self.assertFalse(report['license_dialog']['ready'])
        joined = ' | '.join(report['problems'])
        self.assertIn('Privacy & Security > Accessibility', joined)

    def test_a_granted_permission_adds_no_problem(self):
        import piny_view_macos as mac
        with tempfile.TemporaryDirectory() as t:
            profile = self.profile(t)
            with mock.patch.object(v, 'backend', return_value=mac), \
                 mock.patch.object(mac, 'accessibility_trusted', return_value=True), \
                 mock.patch.object(mac, 'osascript_path', return_value='/usr/bin/osascript'), \
                 mock.patch.object(mac, 'available', return_value=True), \
                 mock.patch.object(d, 'tick_symbol_from_elf', return_value=None):
                report = d.doctor(profile)
        self.assertTrue(report['license_dialog']['ready'])
        self.assertFalse(any('Accessibility' in p for p in report['problems']))

    def test_no_backend_is_a_note_not_a_problem(self):
        # A headless Linux runner has no backend by design; doctor must not start flagging it.
        with tempfile.TemporaryDirectory() as t:
            profile = self.profile(t)
            with mock.patch.object(v, 'backend', return_value=None), \
                 mock.patch.object(d, 'tick_symbol_from_elf', return_value=None):
                report = d.doctor(profile)
        self.assertIsNone(report['license_dialog']['backend'])
        self.assertIn('answered by hand', report['license_dialog']['note'])
        self.assertFalse(any('dialog' in p for p in report['problems']))

    def test_the_portable_view_names_the_platform_and_its_search_space(self):
        with tempfile.TemporaryDirectory() as t:
            profile = self.profile(t)
            with mock.patch.object(pt, 'platform_key', return_value='darwin'), \
                 mock.patch.object(pt, 'inventory', return_value=pm), \
                 mock.patch.object(d, 'tick_symbol_from_elf', return_value=None):
                report = d.doctor(profile, portable=True)
        self.assertEqual(report['portable']['platform'], 'darwin')
        self.assertEqual(report['portable']['search_space']['platform'], 'macos')


if __name__ == '__main__':
    unittest.main()
