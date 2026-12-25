# ios-pixel · Pixel 9 Pro

基于 [melvincarroz/ios-hyper](https://github.com/melvincarroz/ios-hyper) 的移植研究。目标是在保留 Android 的前提下，验证 Google Pixel 9 Pro（caiman，Tensor G4）的 XNU 早期启动路径。

A research project based on [melvincarroz/ios-hyper](https://github.com/melvincarroz/ios-hyper). We investigate the early XNU boot path on a Google Pixel 9 Pro (caiman, Tensor G4) while keeping Android intact.

> **离线研究预览。** 尚未在 Pixel 上启动 XNU。没有刷机包，未验证返回 Android。所有示例在电脑上运行，无需连接手机。
>
> **Offline research preview.** XNU has yet to boot on this Pixel. There is no flashable image or verified return to Android. All examples run on a computer without a phone.

[验证进度 · Findings](docs/progress.md) · [来源与许可 · Attribution and licensing](NOTICE.md)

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
