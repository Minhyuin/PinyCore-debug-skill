# Migrating PinyCore-debug to another machine (Windows, Linux or macOS)

The package was developed against one rig. This file is what to do on the next one, and what
"portable" does and does not mean here.

## The short version

```powershell
$skill = '<the skill directory on this machine>'
$tool  = Join-Path $skill 'scripts\piny_debug.py'

# 1. What does this machine have? Nothing is written, nothing is connected.
python $tool doctor --portable

# 2. Start a profile from the template.
Copy-Item (Join-Path $skill 'profiles\pinycore.example.json') (Join-Path $skill 'profiles\my-rig.json')
#    ...edit "project", "elf", "jlink_device", "jlink_serial" ...

# 3. If doctor found the tools, write those paths in -- only when you ask for it by name.
python $tool doctor --profile (Join-Path $skill 'profiles\my-rig.json') `
                    --write-profile (Join-Path $skill 'profiles\my-rig.json')
```

```bash
# The same three steps on Linux/macOS-style shells.
skill=<the skill directory on this machine>
tool=$skill/scripts/piny_debug.py

python "$tool" doctor --portable
cp "$skill/profiles/pinycore.example.json" "$skill/profiles/my-rig.json"
python "$tool" doctor --profile "$skill/profiles/my-rig.json" \
                    --write-profile "$skill/profiles/my-rig.json"
```

`usable: true` and an empty `problems[]` in the doctor output is the goal. Everything below
explains what the report means.

## What is actually machine-bound

Nothing in the scripts. The only absolute path in the host code is

```python
SYSTEMVIEW_INI = Path.home()/'AppData'/'Roaming'/'SEGGER'/'SEGGER SystemView.ini'   # piny_trace.py:261
```

which is correct on any Windows installation because it starts from `Path.home()`. On Linux and
macOS that file does not exist, so the `LoadDataOnStart` guard described in SKILL.md is skipped
there; where SystemView keeps its settings on those platforms has not been measured. Every other
path is read out of the profile named by `--profile`. So the machine-specific surface is exactly
one file: `profiles/<rig>.json`.

Since 2026-10-13 that file no longer has to carry the silicon facts either. A profile that states
`"chip": "stm32f407ighx"` gets the part's CPUID, DBGMCU id address, reset-cause register and bit
names, RAM ranges and clock from `scripts/piny_chips.py`; a second board of the same part number
needs no new numbers, and a profile that states a value anyway still wins.

## Discovery order

`doctor` and every session resolve a tool through `piny_tools.find_tool`, which tries, in order:

1. **The profile's own value**, whenever it points at a file that exists. An explicit
   configuration always wins, and discovery never rewrites a working profile behind your back.
2. **PATH** (`shutil.which`), under the usual names: `arm-none-eabi-gdb`, `JLinkGDBServerCL`,
   `JLinkGDBServer`, `SystemView`, `openocd` -- and on Linux and macOS also `JLinkGDBServerCLExe`,
   which is what SEGGER ships for its POSIX J-Link installs.
3. **The conventional install directories.** On Windows these are `%ProgramFiles%`,
   `%ProgramFiles(x86)%`, `%ProgramW6432%`, `%ProgramData%`, `%LOCALAPPDATA%\Programs`,
   `%USERPROFILE%\scoop\apps`, `%ChocolateyInstall%` and the literal `C:\Program Files*`; on Linux
   `/usr/local/bin`, `/usr/bin`, `/opt/SEGGER`, `/opt`, `/usr/local`, `/snap/bin`, `/app`,
   `~/.local/bin`, `~/.local/opt` and `$XDG_DATA_HOME`; on macOS `/Applications/SEGGER`,
   `/Applications`, Homebrew's `/opt/homebrew` (Apple Silicon) and `/usr/local` (Intel),
   `~/Applications` and `~/.local/bin` (see "macOS" below). Windows and Linux are matched against the same layouts
   (`SEGGER/JLink*/`, `SEGGER/SystemView*/`, `OpenOCD/bin/`, chocolatey's OpenOCD path,
   `arm-gnu-toolchain*/bin`). A version-less directory (`SEGGER/JLink`) is preferred to a
   release-stamped one because it is the name the user controls; stamped directories are the
   fallback. On Linux a candidate must be executable, and a hit's label says which kind of
   directory answered (`SEGGER J-Link GDB server (version-less)`).
4. **The registry** (`HKLM\SOFTWARE\SEGGER\J-Link`, `HKLM\SOFTWARE\WOW6432Node\SEGGER\J-Link`,
   and the matching SystemView keys), read through `winreg` only on Windows. On Linux and macOS this step
   does not exist and is not even listed in `searched` -- a registry lookup there would send you
   looking for something the platform does not have.

Every result carries the step that answered it (`source`: `profile`, `PATH: <name>`,
`<install label>`, or `registry: <key>`), so a wrong answer is diagnosable rather than merely
wrong. Duplicate paths are collapsed case-insensitively, because a PATH hit is usually also an
install-directory hit.

## macOS

`os.name` is `posix` on a Mac as on Linux, so the platform is told apart by `sys.platform`
(`piny_tools.platform_key()` returns `darwin`) and the search space lives in its own module,
`scripts/piny_macos.py`. It differs from Linux in three places:

- **SEGGER's application folder.** J-Link installs to `/Applications/SEGGER/JLink_V<release>`
  with a version-less `/Applications/SEGGER/JLink` beside it, and the binaries carry the POSIX
  names (`JLinkGDBServerCLExe`, `JLinkExe`, `JLinkRTTLoggerExe`). The version-less directory wins.
- **SystemView is an application bundle.** The program that parses the command line is
  `SystemView.app/Contents/MacOS/SystemView`; that is what discovery returns, and a profile that
  names the bundle (`.../SystemView.app`) is resolved to the program inside it, with source
  `profile`.
- **The Arm toolchain and Homebrew.** The Arm GNU Toolchain `.pkg` installs to
  `/Applications/ArmGNUToolchain/<release>/arm-none-eabi/bin`; a Homebrew formula lands in
  `/opt/homebrew/bin` on Apple Silicon and `/usr/local/bin` on Intel.

The prefix rule, the executable-bit requirement, the version-less ordering and the same-file
deduplication are `piny_linux.py`'s, reused rather than copied.

The licence dialog has its own backend, `scripts/piny_view_macos.py`, built from `osascript`
(System Events) and CoreGraphics through `ctypes` -- no third-party package. It needs the app that
runs the scripts (Terminal, iTerm, the IDE hosting the agent) to be allowed under **System Settings
> Privacy & Security > Accessibility**; the first automatic answer also asks once for Automation
permission to control "System Events". `doctor` reads the Accessibility state with
`AXIsProcessTrusted` -- without prompting and without running a script -- reports it under
`license_dialog`, and adds a line to `problems[]` that says where to grant it when it is missing.

## What to change, and what never to copy

`doctor --portable` splits the profile keys in three. This split is the part that matters, because
one part is a migration chore, one is a correctness trap, and one is neither: those values belong to
the part number, not to your rig.

| kind | keys | meaning |
|---|---|---|
| `machine` | `project`, `gdb`, `openocd`, `systemview`, `jlink_gdb_server` | belong to the computer. A stale value can be relocated by discovery, and copying the wrong one is an obvious failure. |
| `target` | `probe`, `jlink_device`, `jlink_serial`, `jlink_speed_khz`, `expected_device_id`, `idcode_address`, `reset_cause_address`, `reset_cause_flags`, `freertos_tick_symbol`, `cycle_frequency_hz`, `ram_ranges`, `rtt_control_block`, `rtt_control_block_symbol` | belong to the board and the probe. **Copying these to another rig is how a plausible-looking profile produces wrong numbers.** Re-establish them there. `rtt_control_block` is the one that fails silently: SystemView reuses the control-block address it remembers from the last board it recorded unless `record` pins it, so a stale value produces a recording of nothing rather than an error. |
| `chip` | `core`, `expected_cpuid`, `expected_device_id`, `idcode_address`, `reset_cause_address`, `reset_cause_flags`, `ram_ranges`, `cycle_frequency_hz` — whichever of them the profile does not state itself | belong to the **part number**, so they are identical on every board carrying it and live in the reviewable table `scripts/piny_chips.py`, keyed by the one profile key `chip` (`stm32h723vgtx`, `stm32f407ighx`). The table only fills keys the profile omits, and `doctor --portable` labels every key's origin as `chip table` or `profile`. |

Naming a `chip` the table does not know is not an error and is not a silent fallback either: the
package says it does not recognise the part, invents no values for it (in particular it does **not**
inherit another part's expected device id), `identify` reports the device id **without a verdict**,
and `flash` refuses instead of defaulting. Adding a part is a table entry with a `source` string,
not a code change.

Two of the target keys deserve their own warning:

- `jlink_speed_khz` is a **measurement**, not a preference. On the development rig, 4000 kHz could
  not drain the 1 KB SysView RTT buffer: 2847 overflow events were dropped, the exported context
  loads summed to 65.4 % instead of 100 %, and Idle was understated as 48.5 %. At 12000 kHz the
  same window gave 1 overflow and a 100.07 % sum; at 24000 kHz, 0 overflows and 99.99 %. The
  quality gate (`context_load_sum` within ±1 of 100, `overflow_events == 0`) is what certifies a
  capture, so **never lower the speed to make a run "work"** and never copy this number to a rig
  whose wiring, probe or event rate differs. Re-measure and check the sum.
- `jlink_serial` identifies one probe. When it is missing, `doctor` reports that and stops there:
  it deliberately does not pick whichever probe answers, because that would silently change which
  board you are talking to. Read the serial from `JLink.exe` or JLinkConfig and set it.

## Missing tools are errors with names

Before, a wrong path surfaced as

```
FileNotFoundError: [WinError 2] 系统找不到指定的文件
```

from inside `subprocess.Popen`, naming neither the profile key nor the tool. Now `tool_path()`
raises:

```
Profile key "gdb" points at E:/gone/gdb.exe, which is not a file on this machine.
Set it to the right path in <profile>. Found one here instead: <path> -- run "doctor" to see the full list.
```

and `doctor` lists every problem as an action under `problems[]`, including a `project` directory
that does not exist (it is also the subprocess working directory, so it was worth checking) and an
ELF that has not been built yet.

## The liveness symbol no longer has to be maintained

`freertos_tick_symbol` is the address of FreeRTOS's `xTickCount`, which is a property of one built
image and moves on every rebuild. It may now be omitted: when it is absent, the address is resolved
out of the ELF named by the profile with `arm-none-eabi-nm` (looked for beside the configured GDB,
then on PATH). A profile value still wins, for the case where you deliberately want to watch a
different image. When it cannot be resolved, the liveness check reports `checked: false` — never a
guess — and `doctor` says so in `tick_note`.

## Strict mode

`load_profile(path, discover_tools=False)` uses the profile exactly as written and performs no
probing. Use it to reproduce a problem, or on a locked-down machine where even the discovery
itself should be off. The CLIs do not expose it because discovery only ever substitutes a tool the
machine actually has; a missing tool is reported, not invented.

## What has and has not been verified

- Verified: the whole test suite (258 tests) runs against temporary directories
  and patched probes on every platform, so it exercises the discovery logic without depending on
  what this machine has installed. The skipped count is a machine fact, not a constant: a plain
  Windows account skips 2 (no symlink privilege, no X display), the CI Windows runner skips 1, and
  a Linux host swaps in its own set (no `%VAR%` install vocabulary, no registry, plus the dialog
  and button-search cases when there is no X display). Judge a run by its test count and failures,
  never by the skipped number matching a document.
- The cases that need a dialog backend ask `piny_view.backend()` before asserting, because a
  machine with no user32 and no X display has nothing to drive: the button-shape rule lives inside
  each backend, so "the backend answered None" and "the rule found no button" are different facts
  and only one of them is a regression. `test_tools.py` covers the Windows half of discovery,
  `test_chips.py` the silicon table (each entry against the board reading or the firmware source,
  and the two families' reset-cause registers actually differing), `test_linux.py` the Linux half
  (install bases, `%VAR%` expansion, SEGGER's Linux executable spellings, version-less-directory
  preference, platform dispatch), `test_macos.py` the macOS half (SEGGER's application folder,
  SystemView's bundle, the Arm `.pkg` and Homebrew layouts, `platform_key()`), `test_view_x11.py`
  the X11 licence-dialog backend, and `test_view_macos.py` the macOS one (AppleScript parsing, the
  AX-press-by-name step that never presses Decline, the CoreGraphics fallbacks, the permission
  diagnosis -- every `osascript` and CoreGraphics call stubbed).
- Verified: `doctor --portable` on the development rig reports every tool from `profile` with
  `usable: true`; and a deliberately broken profile — `D:/code/PinyCore`, GDB and
  `JLinkGDBServerCL.exe` under `C:/Users/Someone/...` and `D:/Tools/...` — was recovered on this
  machine, with GDB found on PATH, J-Link found through `HKLM\SOFTWARE\SEGGER\J-Link`,
  SystemView and OpenOCD through their install directories, all four written out as
  `suggested_profile_overrides`, and the missing `project` directory reported. Evidence:
  `artifacts/portability-doctor`, `artifacts/portability-foreign`, `artifacts/portability-write`.
- Verified by CI, not by hand: `.github/workflows/ci.yml`'s `x11` job installs `xvfb`, `libx11-6`,
  `libxtst6` and `libxft2`, starts a bare X server, asserts each library loads and that the chosen
  backend really is `piny_view_x11`, and only then runs the suite. This is the only place the X11
  code path is exercised against real X libraries. The `tests` matrix also runs on
  `macos-latest` and asserts that a Mac picks `piny_macos` and `piny_view_macos`.
- **Not verified: a second real machine, and any Linux host driving the probe.** The Windows
  `INSTALL_BASES` and the registry keys are written from ordinary install layouts, not from a
  survey; the Linux bases are written the same way; and no Linux host has yet flashed this board or
  captured a trace. The X11 dialog geometry reuses the Windows-measured 0.80/0.90 fractions, which
  is why `click_accept` has a child-centre fallback and reports `where: fraction|child`.
- **Not verified on macOS: any real install or dialog.** The macOS directories are written from the
  vendors' installers and Homebrew's layout; the only Mac this ran on (Apple Silicon, macOS 27.2)
  had none of the tools installed, so `doctor --portable` there could only report all four as
  missing. Nobody has yet answered a real SystemView dialog on a Mac: its title, whether Qt
  publishes the buttons to Accessibility, and the macOS button metrics are assumptions. Whether
  SystemView's macOS build accepts the same command line (`-start`/`-stop`/`-save` over its control
  port) and where it keeps its settings file are also unmeasured. On the
  first new machine, run `doctor --portable` and check the `source` of each entry before trusting
  it, then `identify` before anything else.

## One wart, stated so it is not a surprise

Every command, `doctor` included, creates this run's own `artifacts/<timestamp>-<hex>/` directory
under the working directory even when it has nothing to write. That is the same evidence-directory
convention the rest of the tool follows (each run keeps its `result.json` and logs), but it means a
skill installed inside a version-controlled tree leaves an untracked `artifacts/` behind. Ignore it
in the project's `.gitignore`, or pass `--output` somewhere else.
