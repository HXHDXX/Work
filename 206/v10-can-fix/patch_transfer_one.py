#!/usr/bin/env python3
"""对任意版本的 spi-phytium-v2.c 打禁用补丁: 中和 transfer_one 里的 flash 类型混淆路径。

机理: transfer_one 把 mcp251x(CAN) 驱动的私有数据误当 struct spi_mem/spi_nor 使用,
`mem == nor->spimem` 解引用垃圾指针 → 随机内核崩溃(V10: 0x100000590/基址0x100000000;
V11: 0x650/基址NULL)。本总线(30车机)无 SPI-NOR flash 设备, flash 加速路径可安全禁用。

用法: python3 patch_transfer_one.py <spi-phytium-v2.c>
"""
import re, sys

path = sys.argv[1]
src = open(path).read()
n = 0
# 正确修法(2026-12-03 实机验证): 在 flash 条件链最前加 modalias 守卫,
# 使 MCP2515 CAN 设备短路跳过类型混淆的 nor->spimem 解引用(崩溃消除),
# 同时保留 flash 读通道(CAN 寄存器读经正常半双工路径)。
# 幂等: 已是守卫版(含 !strstr(spi->modalias,"MCP2515"))直接跳过, 保证可重复部署
if '!strstr(spi->modalias, "MCP2515")' in src:
    print("已是守卫版(modalias 守卫在位), 跳过——可安全重复部署")
    sys.exit(0)

patterns = sorted([
    "if (mem == nor->spimem",
    "if (mem && nor && mem == nor->spimem",
    "if (mem != NULL && nor != NULL && mem == nor->spimem",
], key=len, reverse=True)
for old in patterns:
    new = "if (!strstr(spi->modalias, \"MCP2515\") && " + old[4:]
    k = src.count(old)
    if k:
        src = src.replace(old, new)
        n += k
if n == 0:
    print("FAIL: 未匹配到任何 flash 条件——源码变体与已知模式不同, 人工检查 transfer_one")
    sys.exit(1)
open(path, "w").write(src)
print(f"已中和 {n} 处 flash 路径条件")

# 报告所有残余 nor-> 解引用点(理论上补丁后不应再有可达点; 有则人工复核)
rest = [(i + 1, l.rstrip()) for i, l in enumerate(src.splitlines()) if "nor->" in l and "if (0 &&" not in l]
for ln, l in rest:
    print(f"  残余 nor-> 解引用 L{ln}: {l.strip()[:80]}")
if rest:
    print("⚠ 存在残余解引用点, 人工确认其可达性")
