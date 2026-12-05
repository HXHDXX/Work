#!/bin/bash
# 用法: bash can-receive.sh <can口> <输出文件> [秒数]
# 例  : bash can-receive.sh can0 /tmp/rx.log 60    (收60秒存文件)
#       bash can-receive.sh can1 /tmp/rx.log       (一直收, Ctrl-C停止)
# 格式: candump -L 日志行, 如 (1701684000.123456) can0  123   [2]  01 00
IF=$1; OUT=$2; SEC=$3
if [ -z "$IF" ] || [ -z "$OUT" ]; then
    echo "用法: bash $0 <can口> <输出文件> [秒数]"; exit 1
fi
if [ -n "$SEC" ]; then
    timeout "$SEC" candump -L "$IF" > "$OUT"
else
    candump -L "$IF" > "$OUT"
fi
echo "已保存 $OUT ($(grep -c . "$OUT" 2>/dev/null || echo 0) 帧)"
