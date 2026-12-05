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
- 回滚: /home/kylin/v10-can-fix/backup/ 内含原版源码与 .ko，cp 回 updates/ 后重启；仓库内的原版源码只有本目录的 `spi_phytium_common.c.orig`，`spi_phytium_v2.c` 与 `spi-phytium.h` 的原版在提交 4016c62 时的 `206/v10-can-fix/`

## 验收与证据（30 车机，2026-12-05）
- 有原始记录（`evidence/car-journal-20261205.txt`，车机内核日志导出）：装补丁前 SPI 控制器超时 9 次、bus-off 6 次、任务阻塞 33 行（CAN 中断线程 26 行、工作线程 7 行）；装补丁后各次开机均为 0。补丁后唯一一次内核 Oops 在 `mcp251x_can_probe`，是另行试装 mcp251x 实验模块造成的，与本补丁无关。
- 无原始记录：下面这些帧计数是终端现场输出，未归档，无法复核——单向 1ms×8B×300s 计数到 300000/300000；双向 5ms×2B×60s 的 can0 计数到 12000/12000；can0 发送计数 312000 等于 can1 接收计数 312000（单向 300000 加双向阶段 12000）。
- 未解决：持续 1ms 负载下偶发发送停摆（按仅有的 1 次观察粗估约每 85 万帧一次，未归档），停摆后只能重启，原因未定。

## 已知限制
- 片选保护用的是每个控制器一个粘性标志：片选命令失败后被中止的是队列里的下一条消息，可能是另一台设备的，该设备瞬时丢一帧；若之后没有传输，标志一直保持置位。
- 驱动源文件保留了构建时的原样（文件首部多一个空行、`spi_phytium_common.c` 末尾无换行、`spi_phyt_set_cs` 两处缩进偏一级）。这些字节参与 srcversion 计算，清理会使指纹与钉扎不一致，重新定案时一并处理。
