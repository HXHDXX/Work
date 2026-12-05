# 30车机 ↔ 工作站 CAN 双向压测包（2026-12-04）

## 结论

| 测试 | 时长 | 帧数/通道/方向 | 结果 |
|---|---|---|---|
| v5 | 1 min @30fps | 1800 | 通过，计数有偏差（candump 1801 / 1800、适配器 1811 / 1811；多收而非丢失，多出部分来源未逐帧溯源），见 `pc/results/result_v5.json` |
| v4 | 10 min @30fps | 18000 | **PASS**（零丢失，重复帧 0.02-0.1%） |

- 本机→车机：车机 candump 精确计数（10min: 18018/18004，含 ACK 边界重传重复帧）
- 车机→本机：TX delta 精确（18000/18000）+ 零 ENOBUFS + TEC/REC 全程 0（CAN ACK 即正确接收证明）
- 总线健康：双通道 ERROR-ACTIVE、车机无重启、无内核告警

## 文件清单

    pc/
    ├── stress_v5.py          # 1分钟终版（1800帧）
    ├── stress_v4.py          # 10分钟终版（18000帧）
    ├── discrim.py            # 根因判别实验（T0/T2隔离测）
    ├── results/              # v4/v5/discrim 结果 JSON + 运行日志
    └── archive/              # v1-v3 失败迭代（调试记录：毒化/双bug 现场证据）
    car/evidence/             # 车机侧取证（candump 计数 + cangen 日志）
    evidence/car-journal-20261205.txt   # 车机内核日志原始证据（journalctl 导出）

## 用法

前置（工作站）：
- python 依赖：canalystii、pexpect
- udev 规则：/etc/udev/rules.d/99-canalyst.rules（04d8:0053 MODE=0666，免 sudo）
- CANalyst-II 插 USB，工装线对接车机 can0/can1，120Ω 终端按工装既定配置
- 车机：ssh kylin@192.168.1.30 可达，can0/can1 UP @250kbps，can-utils 已装

运行（工作站上）：

    python3 stress_v5.py   # 1分钟
    python3 stress_v4.py   # 10分钟

结果输出 result_*.json + run_*.log，判定读 RESULT 行。

口令不写在脚本里：脚本从环境变量读车机的 ssh 口令（`CAN_CAR_SSH_PW`），归档的 v2/v3 脚本另读 `CAN_CAR_SUDO_PW`。运行前 `export CAN_CAR_SSH_PW='…'`；车机已配置密钥登录时不提示口令，可以不设。

## 已知限制与教训（重要）

1. 严禁高频 clear_rx_buffer：该命令毒化仿制固件——适配器停 ACK（车机侧 ENOBUFS）、RX 冻结、TX 队列溢出丢 53%。v1 即败于此。全程零 clear + 低频只读轮询是唯一安全姿势。
2. 适配器 RX FIFO ≈2000 帧上限，且 receive() bulk 读在全部 IN 端点超时（固件坏）→ 车机→本机方向帧级计数封顶 2000，长测只能靠 TX delta + ACK 证明。
3. payload 构造严数 8 字节：(c_ubyte*8)(*4字节seq, ch, tag, c1, c2)，常量个数数错即每帧 IndexError 静默失败——脚本内置第 20 帧 EARLY-FAIL 熔断。
4. 重复帧 0.02-0.1%：ACK 边界毛刺致重传重复（疑两侧采样点差 87.5% vs 85% + 工装线），是重复非丢失；如需消除须对齐采样点或换线。
5. 车机侧脚本见 `car/can-receive.sh`、`car/can-send.sh`（candump / cangen 的参数化封装）；压测主流程里的远端操作内联在 pc 脚本的 ssh_run() 中。
6. 脚本关闭了 ssh 主机密钥校验（车机重启后主机密钥会变，见仓库 AGENTS.md 陷阱）：只在工装直连的网络里运行，不要在不可信网络运行，否则口令可能被截获。
