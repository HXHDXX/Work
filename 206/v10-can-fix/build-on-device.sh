#!/usr/bin/env bash
# =============================================================================
# V10 CAN 随机崩溃修复 —— 补丁版 spi_phytium_v2.ko 构建脚本（车机上执行）
#
# 背景: spi-phytium-v2.c 的 transfer_one 把 mcp251x(CAN) 驱动私有数据误当
#   spi_mem/spi_nor 使用, `mem == nor->spimem` 解引用垃圾指针 → 随机内核崩溃
#   → mcp251x 中断线程死亡 → CAN 永久 ENOBUFS(需重启)。
# 修复: 禁用 flash 类型混淆路径(本总线无 SPI-NOR 设备, 零功能代价)。
#
# 前提: V10 SP1 2503-update1 已安装, 206/ 双 kit 已摆渡(INSTALL.md 流程)。
# 用法: sudo bash build-on-device.sh
# =============================================================================
set -e
KIT=${KIT:-/home/kylin/kit-206-v10}
SELF=$(cd "$(dirname "$0")" && pwd)   # 套件目录(含 spi_phytium_v2.c/patcher)
WORK=/home/kylin/v10-can-fix
KREL=$(uname -r)
log() { echo "[$(date +%T)] $*"; }

# 0) 前置: gcc + 5.4 headers（kit debs 有, 免隧道; 缺则 apt 隧道）
log "前置检查: gcc / headers"
command -v gcc >/dev/null || { apt-get install -y --no-install-recommends gcc; }
ls /lib/modules/$KREL/build >/dev/null 2>&1 || {
  [ -f "$KIT/../dm8/debs/linux-headers-5.4.18-172_5.4.18-172.166_all.deb" ] \
    && dpkg -i "$KIT/../dm8/debs/"linux-headers-5.4.18-172*.deb \
    || { echo "FAIL: 缺 5.4 headers（kit dm8/debs/）"; exit 1; }
}
[ "$(uname -m)" = aarch64 ] || { echo "ABORT: 非 aarch64"; exit 1; }

# 1) 源码: 套件自带三件(openKylin linux-6.6-next 树版——设备离线不可达 gitee)
#    ⚠ 必须三件一起构建+一起装入, 只装 v2 会导致库存 plat_v2 CRC 失配→SPI 总线不建→CAN 消失
mkdir -p $WORK && cd $WORK
# SELF 兜底双名兼容：kit .c 下划线名/.h 连字符名混发（2026-12-04 .30 fresh-deploy 判例）
for f in spi-phytium-v2.c spi-phytium-common.c spi-phytium-plat-v2.c spi-phytium.h; do
  if [ ! -f "$f" ] && [ ! -f "${f//-/_}" ]; then
    if [ -f "$SELF/$f" ]; then cp "$SELF/$f" .
    elif [ -f "$SELF/${f//-/_}" ]; then cp "$SELF/${f//-/_}" .
    else { echo "FAIL: 缺源码 $SELF/$f"; exit 1; } fi
  fi
done
# 连字符转下划线(kbuild 要求)
[ -f spi-phytium-v2.c ] && mv spi-phytium-v2.c spi_phytium_v2.c
[ -f spi-phytium-common.c ] && mv spi-phytium-common.c spi_phytium_common.c
[ -f spi-phytium-plat-v2.c ] && mv spi-phytium-plat-v2.c spi_phytium_plat_v2.c

# 2) 打 modalias 守卫补丁(幂等: 已守卫版自动跳过)
python3 "$SELF/patch_transfer_one.py" spi_phytium_v2.c

# 3) 三件编译(同一次构建, CRC 互相一致)
cat > Makefile <<'EOF'
obj-m += spi_phytium_common.o spi_phytium_v2.o spi_phytium_plat_v2.o
KDIR ?= /lib/modules/$(shell uname -r)/build
all:
	$(MAKE) -C $(KDIR) M=$(CURDIR) modules
EOF
make 2>&1 | tail -3
ls -la spi_phytium_v2.ko spi_phytium_common.ko spi_phytium_plat_v2.ko || { echo "FAIL: 三件未全编译"; exit 1; }

# 4) 三件全装入 updates/ (同一构建产物, CRC 互相一致, 引导期优先于库存加载)
SV=$(modinfo -F srcversion spi_phytium_v2.ko 2>/dev/null || echo "?")
log "新模块 srcversion: $SV (库存=8D454006, 不同=预期; 相同=源码恰好与库存一致)"
mkdir -p /lib/modules/$KREL/updates
cp spi_phytium_v2.ko spi_phytium_common.ko spi_phytium_plat_v2.ko /lib/modules/$KREL/updates/
depmod -a
log "完成（三件已全装入 updates/）——重启生效。重启后验证步骤见 README §验证"
