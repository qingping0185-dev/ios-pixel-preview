# 验证进度 · Verification results

<a id="c-cycle"></a>

## 2026-12-26 · C 诊断调用链与首次手机自测 · C diagnostic cycle and first device tests

**实机范围**　Pixel 9 Pro 在正常运行的 Android 内执行了两个独立的 ARM64 程序。每个程序运行三次，退出码均为 0。每次测试使用普通调试权限，执行前后文件摘要相符，临时文件及目录均已清理。未重启、刷写或切换启动槽。地址为进程内的合成数据。实际固件入口、可用内存、早期可见输出、持久写入行为和返回原 Android 的路径仍未验证。

**Device scope**　A Pixel 9 Pro ran two standalone ARM64 programs inside Android. Each returned zero on three runs under the ordinary debugging account. File digests matched before and after execution. Temporary files and directories were removed. No reboot, flashing or slot changes were involved. The addresses were synthetic. Firmware entry, available boot memory, early output, persistent writes and the return path to Android remain unverified.

| 程序 · Program | 核验内容 · Coverage | 结果 · Result |
| --- | --- | --- |
| [窗口自测 · Window](../tests/c_window/smoke_window.c) | 申请、重用、重复关闭、零上限回滚及空闲区间恢复<br>Allocation, reuse, repeated close, rollback at a zero auxiliary limit and free map restoration | 3/3 |
| [调用链自测 · Cycle](../tests/c_cycle/smoke_cycle.c) | 嵌套调用拒绝、真实机型描述拒绝、保留同址新分配、标记失败后清理<br>Reentry rejection, rejection of a real board descriptor, same-address replacement survival and cleanup after marker failure | 3/3 |

[调用方](../tools/c_cycle/pixel_cycle.c)只对合成目标运行诊断。它在输出回调之后再次检查窗口。即使基址和页数相同，版本变化也会让旧调用方停止清理。`returned_to_mock` 表示回到了模拟调用方。测试程序从 Android 进程退出与固件返回是两个独立问题。

The [caller](../tools/c_cycle/pixel_cycle.c) runs diagnostics only for a synthetic target. It rechecks the window after the output callback. A changed version stops the old caller from freeing a replacement even at the same address and size. `returned_to_mock` records control returning to the simulated caller. Exiting a process inside Android does not test a firmware return path.

**Linux 主机验证**　GCC、Clang、启用 ASan 和 UBSan 的 GCC 各通过 [58 例 261 步](../fixtures/c-cycle-v1/cases.json)、75 项 C 断言、240 组释放故障和 60 组回调场景。三个不同种子的随机对照合计 120,000 步，无差异。独立编译的 AArch64 调用方只导出 `pc_run`，仅依赖四个窗口入口和原有诊断函数。

**Linux host checks**　GCC, Clang and GCC with ASan and UBSan each passed [58 cases covering 261 steps](../fixtures/c-cycle-v1/cases.json), 75 C assertions, 240 release fault scenarios and 60 callback scenarios. Across three seeds the C executable matched Python on 120,000 randomized steps. The AArch64 object exported only `pc_run` and referenced four window functions and the existing diagnostic function.

在仓库根目录用下列命令复测 Linux 结果。两个最小测试在此以主机程序运行。手机端另外使用 Clang 的 Android ARM64 目标与 LLD，链接为无外部库依赖的独立程序。这里不提供设备部署或启动镜像。

Run these commands at the repository root to reproduce the Linux checks. Both smoke tests run locally here. The separate phone builds used Clang targeting Android ARM64 and LLD with no external library dependencies. These commands do not deploy anything or build a boot image.

```sh
set -eu
out=$(mktemp -d)
python3 -I -B tests/c_cycle/test_c_cycle.py --contract fixtures/c-cycle-v1/cases.json --json "$out/api.json"
python3 -I -B tests/c_cycle/test_compare_cycle.py --json "$out/comparator.json"
check_cycle() {
    compiler=$1
    seed=$2
    shift 2
    "$compiler" "$@" -std=c11 -Wall -Wextra -Werror -pedantic \
        -Itools/c_owned -Itools/c_window -Itools/c_cycle \
        tools/c_owned/pixel_owned.c tools/c_window/pixel_window.c tools/diagnostic.c \
        tools/c_cycle/pixel_cycle.c tests/c_cycle/pc_trace.c -o "$out/pc_trace"
    python3 -I -B tests/c_cycle/compare_cycle.py --runner "$out/pc_trace" \
        --groups 1000 --steps 40 --seed "$seed" --json "$out/$seed.json"
}
check_cycle gcc 20261226 -O2
check_cycle clang 731922 -O2
check_cycle gcc 31978 -O1 -g -fno-omit-frame-pointer -fsanitize=address,undefined -fno-sanitize-recover=all -no-pie
for test in tests/c_window/smoke_window.c tests/c_cycle/smoke_cycle.c; do
    gcc -std=c11 -O2 -Itools/c_owned -Itools/c_window -Itools/c_cycle \
        tools/c_owned/pixel_owned.c tools/c_window/pixel_window.c tools/diagnostic.c \
        tools/c_cycle/pixel_cycle.c "$test" -o "$out/smoke"
    "$out/smoke"
done
```

## 分页与窗口回归 · Allocator and window regressions

分页与双区窗口各自完成了 150,000 步 Linux 主机对照。固定数据和随机计数分开统计。下面的命令可分别重跑一个种子的实际 C 与 Python 对照。

The allocator and the window each completed 150,000 randomized host steps on Linux. These counts exclude the fixed cases. The commands below repeat a single seed against the Python models.

```sh
set -eu
out=$(mktemp -d)
gcc -std=c11 -O2 -Itools/c_owned tools/c_owned/pixel_owned.c tests/c_owned/px_trace.c -o "$out/px_trace"
python3 -I -B tests/c_owned/compare_owned.py --runner "$out/px_trace" --seed 20261225 --groups 1000 --steps 50 --json "$out/owned.json"
gcc -std=c11 -O2 -Itools/c_owned -Itools/c_window tools/c_owned/pixel_owned.c tools/c_window/pixel_window.c tests/c_window/pw_trace.c -o "$out/pw_trace"
python3 -I -B tests/c_window/compare_window.py --runner "$out/pw_trace" --seed 20261225 --groups 1000 --steps 50 --json "$out/window.json"
```

## 首次预览的历史结果 · Initial preview results

2026-12-25 · Pixel 9 Pro · caiman MP

| 范围 · Scope | 中文 | English |
| --- | --- | --- |
| 主机测试 · Host | Ubuntu 24.04.5 LTS，WSL 2 x86-64，GCC 13.3，10 个合成 C 场景通过。 | Ten synthetic C cases passed on Ubuntu 24.04.5 LTS under WSL 2, x86-64, using GCC 13.3. |
| 交叉编译 · Cross-compilation | Clang 18.1.3 生成 973 字节的 ARM64 COFF 文件，机器号 `0xAA64`，一个重定位，无未解析外部符号。 | Clang 18.1.3 produced a 973-byte ARM64 COFF object with machine type `0xAA64`, one relocation and no unresolved external symbols. |
| 平台证据 · Platform | 54 条记录中，10 条描述差异，7 条仍未知。参考平台的 HVC、1 MiB GICR、26 MHz 不能直接套用。 | Of 54 records, ten describe differences and seven are unknown. Reference values for HVC, a 1 MiB GICR and 26 MHz cannot be assumed for caiman. |
| 真机 · Device | 当时未执行 ARM64 文件，未构建或启动 XNU，未验证返回 Android。 | The COFF object was inspected only. XNU build, boot and return to Android remain unverified. |

[板型样本](../fixtures/caiman-mp.json)仍缺少五项运行证据，包括执行入口、内存映射、可见输出、持久化写入和返回 Android。模拟程序只检查[已复核的快照](../fixtures/g4-review.json)，无法验证设备本身。

The [board fixture](../fixtures/caiman-mp.json) leaves five questions open. We need evidence for entry, the memory map, visible output, persistent writes and a return to Android. The simulator checks a [reviewed snapshot](../fixtures/g4-review.json) and cannot identify a physical device.
