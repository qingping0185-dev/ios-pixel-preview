# ios-pixel · Pixel 9 Pro

基于 [melvincarroz/ios-hyper](https://github.com/melvincarroz/ios-hyper) 的移植研究。目标是在保留 Android 的前提下，验证 Google Pixel 9 Pro（caiman，Tensor G4）的 XNU 早期启动路径。

A research project based on [melvincarroz/ios-hyper](https://github.com/melvincarroz/ios-hyper). We investigate the early XNU boot path on a Google Pixel 9 Pro (caiman, Tensor G4) while keeping Android intact.

**2026-12-26 · 已在 Pixel 9 Pro 的 Android 环境中运行两项 ARM64 自测。** 分页与双区窗口、诊断调用链各运行三次，六次退出码均为 0。测试只使用合成内存区间。仓库中的示例可在电脑上复测，无须连接手机。

**2026-12-26 · Two ARM64 smoke tests ran inside Android on a Pixel 9 Pro.** The window and diagnostic cycle tests each ran three times. All six runs exited with code 0. They used synthetic memory ranges. You can reproduce the host checks without connecting a phone.

> **仍未启动 XNU。** 预览没有可刷写镜像，尚未验证 Android 启动前的装载或返回原系统。
>
> **XNU has yet to boot.** There is no flashable image. Loading code before Android starts and returning to the original system remain unverified.

[验证进度 · Findings](docs/progress.md) · [来源与许可 · Attribution and licensing](NOTICE.md)

## 本次更新 · What changed

| 模块 · Module | 已验证的行为 · Verified behavior |
| --- | --- |
| [C 分页 · Page allocator](tools/c_owned/pixel_owned.c) | 拒绝用旧凭据释放同址的新分配。<br>Stale handles cannot free a replacement at the same address. |
| [双区窗口 · Dual-region window](tools/c_window/pixel_window.c) | 辅助区不可用时核验归属并回滚主区。<br>Checks ownership before rolling back the main region when the auxiliary allocation fails. |
| [诊断调用链 · Diagnostic cycle](tools/c_cycle/pixel_cycle.c) | 拒绝重入，回调替换窗口后保留新分配。<br>Rejects reentry and preserves a window replaced by a callback. |

[手机自测范围及 Linux 复测命令 · Device coverage and Linux reproduction](docs/progress.md#c-cycle)

## 试运行 · Quick start

在仓库根目录运行以下命令。使用 Python 3.10 或更高版本，仅依赖标准库。

From the repository root, run the following commands with Python 3.10 or newer. Only the standard library is required.

```sh
python3 -B tests/test_host_diagnostic.py
python3 -B tests/test_caller.py
python3 -B tests/test_recovery.py
python3 -B tools/host_diagnostic.py --input fixtures/caiman-mp.json
```

前三项应返回 0。最后一条命令**预期返回 2**。`board_match=true` 表示描述符合机型，`status=blocked` 表示运行证据不足。输出次数为零，打包和平台回退均禁用。

The first three commands should exit with 0. **Exit code 2 is expected for the last command.** The description matches the model (`board_match=true`), but the runtime evidence is incomplete (`status=blocked`). The diagnostic emits no marker and disables packaging and fallback.

## Linux 编译 · Linux builds

在 Linux x86-64 上使用 GCC 和 Clang。第一步运行合成测试。第二步仅检查 ARM64 目标文件，所有产物写入临时目录。

Use GCC and Clang on Linux x86-64. Run synthetic tests on the host, then inspect the ARM64 object without executing it. Outputs stay in a temporary directory.

```sh
out=$(mktemp -d)
gcc -std=c11 -O2 -Itools tests/linux_diagnostic_test.c -o "$out/host-test" && "$out/host-test"
clang --target=aarch64-unknown-windows -ffreestanding -fno-stack-protector -O2 -std=c11 -c tools/diagnostic.c -o "$out/diagnostic.obj"
python3 -B tools/check_arm64_coff.py --obj "$out/diagnostic.obj" --symbol ios_pixel_diagnose --json "$out/check.json"
cat "$out/check.json"
```
