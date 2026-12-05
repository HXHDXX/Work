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
# 用法: sudo bash build-on-device.sh        （构建）
#       sudo bash build-on-device.sh verify （重启后确定性校验）
# =============================================================================
set -e
KIT=${KIT:-/home/kylin/kit-206-v10}
SELF=$(cd "$(dirname "$0")" && pwd)   # 套件目录(含 spi_phytium_v2.c/patcher)
WORK=/home/kylin/v10-can-fix
KREL=$(uname -r)
log() { echo "[$(date +%T)] $*"; }

# 定案补丁版 srcversion 钉扎（2026-12-03 压测定案归档 ko-5.4.18-172/；2026-12-04 .30 复建同哈希。源码漂移→哈希必变→FAIL，重定案后才可更新）
EXP_V2=8B1C2450D1F00DA7E99DD7B; EXP_COMMON=959C131A282F5C1154358EF; EXP_PLAT=ED6923029FE240B732BBC4E

# verify 子命令: 重启后确定性校验（不构建; 五项断言逐项 [OK]/[FAIL], 任一 FAIL 即非绿）
if [ "${1:-}" = "verify" ]; then
  R=0
  P=$(modinfo -n spi_phytium_v2 2>/dev/null || echo "?")
  case "$P" in */updates/*) echo "[OK] v2.ko 在 updates/: $P";; *) echo "[FAIL] v2.ko 不在 updates/: $P"; R=1;; esac
  SV=$(modinfo -F srcversion spi_phytium_v2 2>/dev/null || echo "?")
  [ "$SV" = "$EXP_V2" ] && echo "[OK] srcversion=$SV" || { echo "[FAIL] srcversion=$SV ≠ $EXP_V2"; R=1; }
  [ -f /sys/module/spi_phytium_v2/srcversion ] && [ "$(cat /sys/module/spi_phytium_v2/srcversion 2>/dev/null)" = "$EXP_V2" ] && echo "[OK] 加载态 srcversion 与钉扎一致" || { echo "[FAIL] 加载态 srcversion 缺失或不符"; R=1; }
  if DM=$(dmesg 2>/dev/null); then
    [ "$(grep -c 'Internal error' <<<"$DM")" = 0 ] && echo "[OK] dmesg 0 Internal error" || { echo "[FAIL] dmesg 有 Internal error"; R=1; }
  else
    echo "[FAIL] dmesg 不可读（需 root）"; R=1
  fi
  for c in can0 can1; do
    ip -d link show $c 2>/dev/null | grep -q ',UP,' && ip -d link show $c 2>/dev/null | grep -q 'bitrate 250000' && echo "[OK] $c UP@250000" || { echo "[FAIL] $c 非 UP@250000"; R=1; }
    ip -d link show $c 2>/dev/null | grep -q 'restart-ms 100' && echo "[OK] $c restart-ms 100" || { echo "[FAIL] $c restart-ms≠100"; R=1; }
  done
  [ "$R" = 0 ] && { echo "CANFIX-VERIFY-GREEN"; exit 0; } || exit 1
fi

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
# 源码守卫硬闸: 补丁标记不在源码=补丁未生效, 拒绝编译
grep -qF '!strstr(spi->modalias, "MCP2515")' spi_phytium_v2.c || { echo "FAIL: 补丁守卫不在源码——拒绝编译"; exit 1; }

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
# 三件 srcversion 对表: 与 2026-12-03 定案钉扎逐一比对, 不等即拒装
[ "$(modinfo -F srcversion spi_phytium_v2.ko 2>/dev/null)" = "$EXP_V2" ] || { echo "FAIL: spi_phytium_v2 srcversion≠定案钉扎（源码漂移——与 2026-12-03 定案不同源，人工重定案后更新钉扎常量）"; exit 1; }
[ "$(modinfo -F srcversion spi_phytium_common.ko 2>/dev/null)" = "$EXP_COMMON" ] || { echo "FAIL: spi_phytium_common srcversion≠定案钉扎（源码漂移——与 2026-12-03 定案不同源，人工重定案后更新钉扎常量）"; exit 1; }
[ "$(modinfo -F srcversion spi_phytium_plat_v2.ko 2>/dev/null)" = "$EXP_PLAT" ] || { echo "FAIL: spi_phytium_plat_v2 srcversion≠定案钉扎（源码漂移——与 2026-12-03 定案不同源，人工重定案后更新钉扎常量）"; exit 1; }
log "三件 srcversion 与定案钉扎一致"
mkdir -p /lib/modules/$KREL/updates
cp spi_phytium_v2.ko spi_phytium_common.ko spi_phytium_plat_v2.ko /lib/modules/$KREL/updates/
depmod -a
log "完成（三件已全装入 updates/）——重启生效。重启后验证步骤见 README §验证"
