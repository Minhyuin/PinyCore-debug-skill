# PinyCore-debug-skill

[![CI](https://github.com/Minhyuin/PinyCore-debug-skill/actions/workflows/ci.yml/badge.svg)](https://github.com/Minhyuin/PinyCore-debug-skill/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Minhyuin/PinyCore-debug-skill?include_prereleases&sort=semver)](https://github.com/Minhyuin/PinyCore-debug-skill/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Platform: Windows, Linux and macOS](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-0078d4)
![Python: 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab)

**PinyCore-debug-skill** 是一个给编码 agent 用的调试技能包：在 **[PinyCore](https://github.com/SCNU-PIONEER/PinyCore)**（STM32 + FreeRTOS）的实板上通过 J-Link 驱动 GDB 读取寄存器与符号变量，用 SEGGER SystemView 采集 CPU 负载，并导出可比较的性能报告。目标是让 agent 自己完成「读寄存器 → 采集负载 → 改代码 → 烧录 → 再采集 → 对比」的闭环。

它不是通用 STM32 烧录工具，也不是 ESP32 开发技能。实板验证在 **Windows + SEGGER J-Link**（STM32H723、STM32F407）和 **macOS + J-Link V9**（STM32H723）上做过；Linux 侧有单元测试与 CI 覆盖，但还没在实板上跑过。

**English**: an agent-facing debug skill for PinyCore (STM32 / FreeRTOS) firmware: drive GDB over J-Link to read registers and symbol variables, capture real-board CPU load through SEGGER SystemView, and compare before/after performance.

****

👉 agent 入口与完整规则见 [SKILL.md](SKILL.md)；已验证事实与实测数据见 [STATUS.md](STATUS.md)

# 🎯Requirements

1. Windows、Linux 或 macOS（含 Apple Silicon）
2. Python >= 3.10（主机脚本只用标准库，无 pip 依赖）
3. [Arm GNU Toolchain](https://developer.arm.com/downloads/-/arm-gnu-toolchain-downloads)（`arm-none-eabi-gdb`）
4. [SEGGER J-Link](https://www.segger.com/downloads/jlink/)
5. [SEGGER SystemView](https://www.segger.com/downloads/systemview/)
6. 应答 SystemView 许可证对话框：Linux 上另需 `libX11` / `libXtst` / `libXft`；macOS 上需在「系统设置 > 隐私与安全性 > 辅助功能」里允许运行脚本的终端或 IDE（`doctor` 会检查并提示）。有许可证时不弹框，脚本直接继续

# 🌟Getting started

## 🏗️Install

```sh
git clone https://github.com/Minhyuin/PinyCore-debug-skill.git
```

作为 agent 技能使用时，把整个目录放到技能目录下（例如 `<PinyCore>/.dsh/skills/PinyCore-debug/`），入口是 `SKILL.md`。

## ⚙️Configure

从模板起一份本机 profile（`profiles/pinycore.json` 含本机路径与探针序列号，已被 `.gitignore` 忽略），再让 `doctor` 检查环境并补齐工具路径：

```powershell
Copy-Item profiles\pinycore.example.json profiles\pinycore.json
#    编辑 project / elf / jlink_device / jlink_serial
python -X utf8 scripts\piny_debug.py doctor --portable
python -X utf8 scripts\piny_debug.py doctor --write-profile profiles\pinycore.json
```

Linux / macOS 上把反斜杠换成斜杠、`Copy-Item` 换成 `cp`。换机器见 [references/portability.md](references/portability.md)；换芯片只需在 profile 里写一个 `chip` 键（当前有 `stm32h723vgtx`、`stm32f407ighx`），见 SKILL.md「加一块新芯片」。

## 🐞Usage

| 命令 | 做什么 | 是否停下 CPU |
|---|---|---|
| `doctor` | 探测工具链、检查项目与 ELF、给出 profile 修正 | 否（不连板） |
| `identify` | 读设备 ID / CPUID / DHCSR / DEMCR，判定并恢复运行状态 | 连接会短暂停下，脚本自动恢复 |
| `registers` | 读核心寄存器、符号变量、指定内存 | 是，需 `--allow-halt` |
| `flash` | 写 ELF、写前写后逐段校验、复位后确认在跑 | 是，需当次 `--allow-flash` |
| `record` | 通过 SystemView 采集 CPU 负载与各任务占用 | 否 |
| `compare` | 两次采集的逐任务差异 | 否 |

```powershell
python -X utf8 scripts\piny_debug.py identify
python -X utf8 scripts\piny_debug.py --output artifacts\regs registers --allow-halt --symbol SystemCoreClock
python -X utf8 scripts\piny_trace.py record --output artifacts\baseline --seconds 20
python -X utf8 scripts\piny_trace.py compare artifacts\baseline\summary.json artifacts\after\summary.json
```

## ⚠️Notice

1. `registers` / `flash` 会停下 CPU，影响 PWM/CAN 等实时控制，必须显式传授权参数。
2. `DHCSR` 不能判断固件是否在跑，唯一可信的见证是固件自己的 `xTickCount`。
3. 采集速率是实测值：质量门要求上下文负载之和在 100±1 % 且 `overflow_events == 0`，不要为了跑通而降低 J-Link 速率。
4. J-Link 探针下 OpenOCD 路径不可用，寄存器与烧录走 GDB/J-Link，跟踪走 SystemView。
5. 安装成功、单元测试或 ELF 构建成功，都不算实板性能验证通过。

这些结论的实测依据，以及 SystemView 许可证对话框、RTT 控制块地址等坑，见 [SKILL.md](SKILL.md)。

## 🧩Layout

```
SKILL.md        agent 入口：范围、边界、运行配方、实测行为
STATUS.md       交接文档：已验证事实、实测数值、已知缺陷、未完成项
profiles/       pinycore.example.json 模板（本机 profile 不入库）
scripts/        piny_debug.py（探针侧）、piny_trace.py（跟踪侧）、芯片表、工具探测与对话框后端
tests/          311 个用例，均在临时目录或打桩下运行，不依赖板子
tools/          仓库自检与发布辅助
references/     pinycore.md（项目事实）、portability.md（迁移指南）
```

# 🙌Contributing

提交前在仓库根目录跑一遍单测与自检（CI 跑的就是这些，不需要板子和 SEGGER）：

```sh
python -X utf8 -m unittest discover -s tests -t tests
python -X utf8 tools/check_repo.py
python -X utf8 tools/check_workflows.py
python -X utf8 tools/smoke_doctor.py
```

CI、发版与自检的细节见 SKILL.md「仓库、版本与本地自检」。

# License

[MIT](LICENSE)
