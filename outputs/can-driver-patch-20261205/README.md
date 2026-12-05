# 飞腾 SPI 驱动补丁（2026-12-05）

## 根因
spi_phytium 驱动的邮箱命令完成机制存在竞态：
门铃 poke 之后才 reinit_completion，快速完成被抹掉 → 300 秒停顿 →
总线锁饿死另一通道 → CAN 渐进劣化/冻结，配置态停顿可致对端 bus-off。

## 修复内容
1. common.c: check_result 移除 reinit，改到 5 个门铃点之前（先清后敲）
2. common.c: 等待超时 300000ms → 200ms（快速失败）
3. common.c: set_cmd8/16/32 返回 int，错误码不再被吞
4. v2.c: set_cs 捕获命令失败置 fts->cs_error；transfer_one 入口检测并中止
   整条消息（-EIO），避免 CS 失败后向错误芯片收发
5. spi-phytium.h: struct phytium_spi 增加 cs_error 字段，原型同步

## 部署（已在 30 车机实施）
- 源码构建目录: /home/kylin/v10-can-fix/（Makefile: make）
- 模块安装: /lib/modules/$(uname -r)/updates/spi_phytium*.ko
- 回滚: /home/kylin/v10-can-fix/backup/ 内含原版源码与 .ko，cp 回 updates/ 后重启

## 验收（30 车机，2026-12-05）
- 单向 1ms×8B×300s: 300000/300000 全过（打补丁前 ~173k 冻结）
- 双向 5ms×2B×60s: 12000/12000×2 通道全对账，零 bus-off
- SPI controller timed out: 本 boot 0 次；wire 侧 312000 发=312000 收
