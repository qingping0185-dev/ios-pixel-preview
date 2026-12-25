# 来源与许可 · Attribution and licensing

## 自研代码 · Original code

以下文件中本项目有权授权的自研代码采用 [MIT 许可证](LICENSE)。再分发时请保留版权及许可声明。

The [MIT license](LICENSE) covers original code that ios-pixel has the right to license in the following files. Retain the copyright and permission notices when redistributing it.

- `tools/caiman_host_board.py`, `tools/host_diagnostic.py`
- `tools/diagnostic.c`, `tools/check_arm64_coff.py`
- `tests/test_host_diagnostic.py`, `tests/test_caller.py`, `tests/test_recovery.py`
- `tests/linux_diagnostic_test.c`

## 外部来源 · External sources

本项目基于 [melvincarroz/ios-hyper](https://github.com/melvincarroz/ios-hyper/tree/be42f5ced8b0b215df6fa2617e6ac0a33846a9e4)。上游组件保留[各自许可](https://github.com/melvincarroz/ios-hyper/blob/be42f5ced8b0b215df6fa2617e6ac0a33846a9e4/NOTICE.md)。预览不附带上游脚本、补丁、加载器、内核或固件。

This project builds on the linked version of ios-hyper. Upstream components retain their respective licenses. The preview excludes upstream scripts, patches, loaders, kernels and firmware.

机型与平台字段参考 Google 的 [caimito](https://android.googlesource.com/kernel/devices/google/caimito/+/38a058681d6cefbb95200dc8a5348939773eb9d6/dts/zumapro-caiman-mp.dts) 和 [zumapro](https://android.googlesource.com/kernel/devices/google/zumapro/+/915d1f0ccf770fc1d9af1ae5223331c13029d51b/dts/zumapro.dtsi)。caimito 原 DTS 标注 Copyright 2023 Google LLC，GPL-2.0-only。调用方模拟参考 [U-Boot](https://github.com/zumapro-mainline/u-boot/tree/921485f6d9998d36ac9d5dba15f1fb69eba50487)。项目只分发字段值、核验结论和独立模拟，不改变第三方材料的权利。

Board and platform values refer to the linked Google caimito and zumapro sources. The caimito DTS is marked Copyright 2023 Google LLC, GPL-2.0-only. Caller simulations reference the linked U-Boot revision. Only reported values, review findings and independent simulations are included. Third-party rights remain unchanged.
