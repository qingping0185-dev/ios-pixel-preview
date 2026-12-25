# 验证进度 · Verification results

2026-12-25 · Pixel 9 Pro · caiman MP

| 范围 · Scope | 中文 | English |
| --- | --- | --- |
| 主机测试 · Host | Ubuntu 24.04.5 LTS，WSL 2 x86-64，GCC 13.3，10 个合成 C 场景通过。 | Ten synthetic C cases passed on Ubuntu 24.04.5 LTS under WSL 2, x86-64, using GCC 13.3. |
| 交叉编译 · Cross-compilation | Clang 18.1.3 生成 973 字节的 ARM64 COFF 文件，机器号 `0xAA64`，一个重定位，无未解析外部符号。 | Clang 18.1.3 produced a 973-byte ARM64 COFF object with machine type `0xAA64`, one relocation and no unresolved external symbols. |
| 平台证据 · Platform | 54 条记录中，10 条描述差异，7 条仍未知。参考平台的 HVC、1 MiB GICR、26 MHz 不能直接套用。 | Of 54 records, ten describe differences and seven are unknown. Reference values for HVC, a 1 MiB GICR and 26 MHz cannot be assumed for caiman. |
| 真机 · Device | 未执行 ARM64 文件，未构建或启动 XNU，未验证返回 Android。 | The ARM64 object has not run. XNU build, boot and return to Android remain unverified. |

[板型样本](../fixtures/caiman-mp.json)仍缺少五项运行证据，包括执行入口、内存映射、可见输出、持久化写入和返回 Android。模拟程序只检查[已复核的快照](../fixtures/g4-review.json)，无法验证设备本身。

The [board fixture](../fixtures/caiman-mp.json) leaves five questions open. We need evidence for entry, the memory map, visible output, persistent writes and a return to Android. The simulator checks a [reviewed snapshot](../fixtures/g4-review.json) and cannot identify a physical device.
