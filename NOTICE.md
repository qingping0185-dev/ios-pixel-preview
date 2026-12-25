# 来源与许可 · Attribution and licensing

## 自研代码 · Original code

以下文件中本项目有权授权的自研代码采用 [MIT 许可证](LICENSE)。再分发时请保留版权及许可声明。

The [MIT license](LICENSE) covers original code that ios-pixel has the right to license in the following files. Retain the copyright and permission notices when redistributing it.

- `tools/caiman_host_board.py`, `tools/host_diagnostic.py`
- `tools/diagnostic.c`, `tools/check_arm64_coff.py`
- `tests/test_host_diagnostic.py`, `tests/test_caller.py`, `tests/test_recovery.py`
- `tests/linux_diagnostic_test.c`
- `tools/uefi_memory.py`, `tools/uefi_services.py`, `tests/test_uefi_host.py`
- `tools/uefi_session.py`, `tools/uefi_window.py`, `tests/test_uefi_v2.py`
- `tools/loader_caller.py`, `tools/window_lease.py`, `tests/test_lifecycle.py`
- `tools/owned_session.py`, `tools/owned_lease.py`, `tests/test_ownership.py`
- `tools/c_owned/pixel_owned.c`, `tools/c_owned/pixel_owned.h`
- `tests/c_owned/px_trace.c`, `tests/c_owned/test_pixel_owned.c`, `tests/c_owned/test_c_owned.py`
- `tests/c_owned/compare_owned.py`, `tests/c_owned/protocol_ref.py`, `tests/c_owned/fixture_runner.py`, `tests/c_owned/test_compare_owned.py`
- `tools/c_window/pixel_window.c`, `tools/c_window/pixel_window.h`
- `tests/c_window/pw_trace.c`, `tests/c_window/test_pixel_window.c`, `tests/c_window/test_c_window.py`
- `tests/c_window/compare_window.py`, `tests/c_window/window_ref.py`, `tests/c_window/window_protocol.py`
- `tests/c_window/window_cases.py`, `tests/c_window/fixture_runner.py`, `tests/c_window/test_compare_window.py`
- `tools/c_cycle/pixel_cycle.c`, `tools/c_cycle/pixel_cycle.h`
- `tests/c_cycle/pc_trace.c`, `tests/c_cycle/test_pixel_cycle.c`, `tests/c_cycle/test_c_cycle.py`
- `tests/c_cycle/compare_cycle.py`, `tests/c_cycle/cycle_ref.py`, `tests/c_cycle/cycle_protocol.py`
- `tests/c_cycle/cycle_cases.py`, `tests/c_cycle/fixture_runner.py`, `tests/c_cycle/test_compare_cycle.py`
- `tests/c_window/smoke_window.c`, `tests/c_cycle/smoke_cycle.c`

新增测试数据位于 `fixtures/uefi-v1.json`、`fixtures/uefi-v2.json`、`fixtures/lifecycle-v1.json`、`fixtures/ownership-v1.json` 及 `fixtures/c-*-v1/`。这些合成输入和预期输出由项目生成，不含手机内存转储或调试日志。

The new UEFI, lifecycle, ownership and C fixtures under `fixtures/` are project-generated synthetic inputs and expected outputs. They contain no phone memory dumps or debugging logs.

## 外部来源 · External sources

本项目基于 [melvincarroz/ios-hyper](https://github.com/melvincarroz/ios-hyper/tree/be42f5ced8b0b215df6fa2617e6ac0a33846a9e4)。上游组件保留[各自许可](https://github.com/melvincarroz/ios-hyper/blob/be42f5ced8b0b215df6fa2617e6ac0a33846a9e4/NOTICE.md)。预览不附带上游脚本、补丁、加载器、内核或固件。

This project builds on the linked version of ios-hyper. Upstream components retain their respective licenses. The preview excludes upstream scripts, patches, loaders, kernels and firmware.

机型与平台字段参考 Google 的 [caimito](https://android.googlesource.com/kernel/devices/google/caimito/+/38a058681d6cefbb95200dc8a5348939773eb9d6/dts/zumapro-caiman-mp.dts) 和 [zumapro](https://android.googlesource.com/kernel/devices/google/zumapro/+/915d1f0ccf770fc1d9af1ae5223331c13029d51b/dts/zumapro.dtsi)。caimito 原 DTS 标注 Copyright 2023 Google LLC，GPL-2.0-only。调用方模拟参考 [U-Boot](https://github.com/zumapro-mainline/u-boot/tree/921485f6d9998d36ac9d5dba15f1fb69eba50487)。项目只分发字段值、核验结论和独立模拟，不改变第三方材料的权利。

Board and platform values refer to the linked Google caimito and zumapro sources. The caimito DTS is marked Copyright 2023 Google LLC, GPL-2.0-only. Caller simulations reference the linked U-Boot revision. Only reported values, review findings and independent simulations are included. Third-party rights remain unchanged.

<a id="scion"></a>

## Scion 参考来源 · Scion references

本项目基于 melvincarroz/ios-hyper 改造。下列 Scion 版本仅用于比较启动流程与图形接口。相关源码和固件未随项目分发，原作者的许可条款各自适用。

This project is based on melvincarroz/ios-hyper. We used the Scion revisions below to compare boot paths and graphics interfaces. This repository does not distribute their source code or firmware. The original licensing terms apply separately.

- [Scion-Project/scion-kernel · 9b8fa7a](https://github.com/Scion-Project/scion-kernel/tree/9b8fa7ad426a97544e8d6f8a0fc34d2b670a6bd4) — Tensor G4 平台表、Pixel 7a 交接与 Mali CSF 接口。参见 [lynx 分目录许可](https://github.com/Scion-Project/scion-kernel/blob/9b8fa7ad426a97544e8d6f8a0fc34d2b670a6bd4/devices/lynx/LICENSE)。<br>
  Tensor G4 platform tables, Pixel 7a handoff and Mali CSF interfaces. See the [directory-specific lynx terms](https://github.com/Scion-Project/scion-kernel/blob/9b8fa7ad426a97544e8d6f8a0fc34d2b670a6bd4/devices/lynx/LICENSE).
- [Scion-Project/scion-soc-lga · 89e9d97](https://github.com/Scion-Project/scion-soc-lga/tree/89e9d972332443a24ede3e026ccbdec79d5b7fd5) — Pixel 10 的内存图与 UEFI 服务。<br>
  Pixel 10 memory map and UEFI services.
