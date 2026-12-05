# V10 CAN 随机崩溃修复套件（补丁版 spi_phytium_v2 驱动）

## 一、机理（2026-12-02 定案，统一解释 V10/V11 两代崩溃）

`spi-phytium-v2.c` 的 `spi_phyt_transfer_one()` 里存在一段 **SPI-NOR flash 命令识别逻辑**，
存在类型混淆缺陷：

```c
struct spi_mem *mem = spi_get_drvdata(spi);       /* 实际是 mcp251x(CAN) 驱动的私有数据! */
struct spi_nor *nor = spi_mem_get_drvdata(mem);   /* 把 CAN 私有数据当 spi_mem 读字段 → 垃圾值 */
...
if (mem == nor->spimem && ...)                    /* 无条件解引用垃圾 nor->spimem */
```

| 崩溃 | 基址 | 解读 |
|---|---|---|
| V10（5.4 内核）随机崩溃 | x6 = **0x100000000**（恰好 2^32） | mcp251x_priv 里两个相邻 int 字段拼接（+8=0、+12=1）——CAN 协议状态机开跑后变 1 → 垃圾指针从"恰好可读"变"必崩" → **随机性完美解释** |
| V11（6.6 内核）必现崩溃 | x2 = 0 | 新内核布局下直接读到 NULL 字段 → probe 第一笔传输即崩 |

另：**MCP2515 READ 命令 0x03 == SPI-NOR READ 命令 0x03**（命令码冲突）——flash 逻辑可能误吞
mcp2515 的寄存器读传输、破坏时序，可能解释 V10 上除崩溃外的更多 CAN 异常。

**修复原理**：本总线（30车机）无 SPI-NOR flash 设备，flash 加速路径可安全整体禁用——
transfer_one 走普通传输路径，行为与任何标准 SPI 控制器一致。

## 一点五、二次修复：SPI 邮箱竞态（2026-12-05 定案）

一次修复（modalias 守卫）解决"猝死"（Oops 崩溃）后，高负载压测暴露第二个病：
邮箱命令**先敲门铃 poke、后 reinit_completion**，远端快速完成被抹除 → 300 秒停顿 →
总线锁饿死另一通道 → CAN 渐进劣化/冻结；配置态停顿可致对端 bus-off。

修复（本目录源码已含，构建脚本无需改动）：
- `reinit_completion` 移至 5 个门铃点之前（先清后敲，竞态消除）
- `check_result` 等待超时 300000ms → 200ms（快速失败）
- `set_cmd8/16/32` 返回 int（错误不再被吞）；`set_cs` 失败置 `cs_error`，
  `transfer_one` 入口检测并 -EIO 中止整条消息（防 CS 失败后向错误芯片收发）

配套：`can-setup.service` 增加 `restart-ms 100`（目的是让 bus-off 后不再只能断电重启）。注意：该自愈效果未实测；按 mcp251x 驱动代码，restart-ms 非零时进 bus-off 不打日志，发送线程会丢弃下一帧且不重启发送队列，可能造成静默的发送停摆。

验收（2026-12-05 .30，详见 `outputs/can-driver-patch-20261205/README.md`）：
- 有原始记录（车机内核日志导出）：SPI 控制器超时 9 次、bus-off 6 次、任务阻塞 33 行（CAN 中断线程 26 行、工作线程 7 行）→ 装补丁后各次开机均为 0。
- 无原始记录：1ms×8B×300s 与双向 5ms×2B×60s 的帧计数是终端现场输出，未归档，无法复核。
- 未解决：持续 1ms 负载下偶发发送停摆（按仅有的 1 次观察粗估约每 85 万帧一次，未归档），停摆后只能重启，原因未定。

钉扎 srcversion 已更新（见 build-on-device.sh EXP_*）；verify 新增 restart-ms 100 断言。

已知限制：
- 片选保护用的是每个控制器一个粘性标志：片选命令失败后被中止的是队列里的下一条消息，可能是另一台设备的，该设备瞬时丢一帧；若之后没有传输，标志一直保持置位。
- 驱动源文件保留了构建时的原样（文件首部多一个空行、`spi_phytium_common.c` 末尾无换行、`spi_phyt_set_cs` 两处缩进偏一级）。这些字节参与 srcversion 计算，清理会使指纹与钉扎不一致，重新定案时一并处理。

## 二、构建（车机上，V10 SP1 2503-update1 装完后）

```bash
# 前提: 206/ 双 kit 已摆渡(本目录在 kit 内), V10 已装, KySec 已内联关闭
sudo bash build-on-device.sh
# → 自动: 装 5.4 headers(kit debs) → 拉/补源码 → 编译 → 装入 updates/ → 提示重启
sudo reboot   # 或 sysrq 三连(s/u/b)
```

源码身份核对（构建脚本自动报告）：`modinfo -F srcversion spi_phytium_v2.ko`
- ≠ 8D454006（库存）：正常——补丁版源码已变更；机制级修复（nor 解引用已隔离）
- 编译报错：BSP/openKylin 源码在 5.4 headers 下可能有少量 API 差异，按报错逐个适配（预期工作量小）

## 三、重启后验证清单

```bash
modinfo -n spi_phytium_v2            # 应指向 updates/
ip -d link show can0                 # ACPI 枚举 + mcp251x 绑定(开机自动)
sudo ip link set can0 up type can bitrate 250000
candump can0 &                       # 有协航电流量则见帧
cansend can0 123#DEADBEEF            # 发送正常
dmesg | grep -c "Internal error"     # 应为 0
```

**确定性校验**：重启后跑 `sudo bash build-on-device.sh verify`（srcversion 钉扎 `24565B18F566F1400F638B7` 对表，机器可判定，不靠人工比对）。

**压力验证（关键）**：V10 崩溃是流量触发的随机事件（数小时~数日），修复有效性需生产观察
24-48h：`dmesg | grep -c "Internal error"` 持续为 0 + CAN 收发连续 + 不再出现 ENOBUFS。

## 四、回滚

```bash
sudo rm /lib/modules/$(uname -r)/updates/spi_phytium_v2.ko && sudo depmod -a && sudo reboot
```

## 五、附带产出（供工单/飞腾参考）

1. V10/V11 崩溃统一机理（本文件 §一）——飞腾 BSP gitee 修复 commit 07e816eb 只修了
   第二处 flash 检查的 NULL 防护，**第一处（无防护的 `mem == nor->spimem`）仍漏**，
   且两条路径对非 flash 设备（CAN/传感类 ACPI 设备）都不安全。
2. 自编 mcp251x ACPI 三补丁（V11 用）——mcp251x 主线版缺 ACPI 匹配表。
3. 建议：飞腾将该修复正式化——非 flash SPI 设备跳过 flash 命令识别路径（按 modalias
   或 transfer 特征判断），而非只加 NULL 防护。

## 更正（2026-12-03 深夜实测）：flash 路径禁用方案撤回

**实测证伪**：将 transfer_one 的 flash 条件改为 `if(0)` 的"中性化"构建虽然消除了类型混淆崩溃点，但**同时废掉了 fc85414bec（飞腾 mcp251x 适配）依赖的读通道**——MCP2515 的寄存器读（0x03）正是经该路径处理的（SPI-V2 控制器仅支持 half-duplex，读命令由 flash 路径接管）。禁用后 RX 恒 0、CAN 协议层全瘫。

**正确修复方向（供厂商/后续）**：空指针防护，而非路径删除——
- `mem == nor->spimem` 的解引用点改为 `nor &&` 有效性防护（注意：`nor=0x100000000` 这类野指针非空，仅 `nor&&` 不够——需按"该设备是否 flash 设备"判断，例如检查 `mem == nor->spimem` 前先验证 mem 确实指向 spi_mem 结构而非 mcp251x_priv）
- 保留 flash 读路径（MCP2515 读命令的处理不能动）
- 现场已恢复库存原生栈（V10 原生=可用但带随机崩溃病，规避坑② down 死锁靠不做 down/rmmod）

**工单素材补充**：V11(6.6)/V10(5.4) 崩溃同签名（0x100000590/x26=0x100000000）已确证同一机理；指令级取证（pc 落在 csel/add 等不可能出错指令上）说明该驱动在 ACPI 枚举 MCP2515 下的 devdata/flash 路径问题比单点 NULL 防护更深，需厂商按 mcp251x 协议路径整体复核。

## 定案（2026-12-03 实机验证通过）：modalias 守卫法

**正确修法**：在 transfer_one 的 flash 条件链**最前**加设备类型守卫——
`!strstr(spi->modalias, "MCP2515") && mem == nor->spimem && …`（MCP2515 CAN 设备短路跳过类型混淆的
nor 解引用，**不解引用即无崩溃**；flash 设备的 flash 路径不受影响，CAN 读通道走正常半双工路径）。

**验证结果（.30，V10 SP1 2503-update1）**：
- `ip link up`、mcp251x 绑定、初始化全过，hw_reset 零 Oops
- 内部回环模式（无需对端）：`can0 123 [4] DE AD BE EF` 收发正确，RX/TX 计数正确，0 Internal error
- 守卫必须前置（`&&` 求值左序）——后置会先解引用再崩（已实证）
- `nor&&` 对 0x100000000 野指针无效，故不是 NULL 防护而是**类型短路**

**部署**：`206/v10-can-fix/spi_phytium_v2.c`（守卫版源码）→ `build-on-device.sh` 编译 → updates/ 装入 → 重启。
**回滚**：`rm updates/spi_phytium_v2.ko && depmod -a && reboot`（回原生崩溃态）。

**压力验证**：24~48h 生产流量观察（协航电在线）+ 内部回环可长期自测。

## 验证记录（2026-12-03 实机通过）

**备份件端到端验证**：206/v10-can-fix/ 全套（源码+补丁器+编译产物+部署工单）经真机重复部署验证通过：
- 路径 B（build-on-device.sh）全流程：gcc/headers 前置 ✓ → patcher 幂等跳过 ✓ → 编译 ✓（产物 18976B 与验证件同尺寸）→ updates/ 安装 ✓ → 重启加载 ✓
- 路径 A（免编译直装 ko-5.4.18-172/ 三件）：与 B 产物同源同尺寸，直接可用
- **回环自测（全程不执行 down，规避坑②）**：`type can loopback on`（DOWN 态设置）→ `up type can bitrate 250000` → 抓包 `can0 123 [4] DE AD BE EF` ×6、RX/TX 各 12 字节 3 包、0 Internal error
- 坑②纪律已写入文档：UP 过且有待发帧的接口**禁止 down**（down 死锁），回环设置一律在未 UP 过的 DOWN 态完成
- 幂等验证：补丁器对已守卫版源码自动跳过（可重复部署不报错）；对原版源码自动前置 modalias 守卫（首装即修复）

## 2 小时对接双向压测记录（2026-12-03 11:52–13:53，修复定案证据链）

**测试形态**：can0↔can1 对接线（工装 CAN 直连），双向各 5fps cansend 注入，共 2 小时。
**原始日志**：`soak-2h-20261203.log`（同目录，71 行完整记录）。

| 指标 | 数值 | 判定 |
|---|---|---|
| 双向流量 | 各发 **35505 帧/向**（共 71010 帧） | ✅ |
| 双向对账 | can0 RX=TX=**35508**，can1 RX=TX=**35508**——逐帧完全一致，无失配无丢帧（35508=35505 压测+3 验证） | ✅ |
| **内核崩溃** | **0 Internal error**——V10 原生随机崩溃病在守卫版驱动下**完全消失** | ✅ 定案 |
| 机器稳定性 | up 全程 2h03m，无重启 | ✅ |
| 错误计数 | can0 RX errors=2 / can1 RX errors=53（overrun，0.15%，MCP2515 RX FIFO 偶发溢出，未影响帧对账） | ⚠ 正常范围 |

**结论**：modalis 守卫修复经受住了 V10 原生驱动的死亡场景（持续 CAN 流量+随机触发），2 小时 7 万帧零崩溃。**修复定案成立，可推广部署。**

后续：
- 启用 can-setup + phm 自启恢复生产（手册 §五，先 30 秒 Oops 试探判例）
- 生产运行期间持续观察 dmesg Internal error（长期回归验证）
