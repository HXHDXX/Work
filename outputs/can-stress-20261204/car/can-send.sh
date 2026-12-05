#!/bin/bash
# 用法: bash can-send.sh <can口> <间隔毫秒> [帧数] [ID] [数据hex]
# 例  : bash can-send.sh can0 33         (每33ms发一帧, 无限, ID=123, 数据=01 00)
#       bash can-send.sh can1 100 500    (每100ms发, 共500帧)
#       bash can-send.sh can0 50 0 456 0A0102   (自定义ID/数据, 帧数0=无限)
# 实现: cangen 定参模式(内核级节拍, 无每帧进程开销), 数据长度按hex长度自动算
#       -x 禁本机回环(本机candump只收线上对端帧, 计数干净)
#       -p 50: 遇ENOBUFS自动重试50ms(治MCP2515偶发拥塞, 不再直接退出)
IF=$1; MS=$2; CNT=$3; ID=${4:-123}; DATA=${5:-0100}
if [ -z "$IF" ] || [ -z "$MS" ]; then
    echo "用法: bash $0 <can口> <间隔毫秒> [帧数=无限] [ID=123] [数据hex=0100]"; exit 1
fi
OPT=""
if [ -n "$CNT" ] && [ "$CNT" -gt 0 ] 2>/dev/null; then OPT="-n $CNT"; fi
DLC=$(( ${#DATA} / 2 ))
exec cangen "$IF" -g "$MS" -I "$ID" -D "$DATA" -L "$DLC" -x $OPT -p 50
