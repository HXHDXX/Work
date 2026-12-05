#!/usr/bin/env python3
"""30车机(192.168.1.30) <-> 本机CANalyst-II 双向压测: can0/can1 各通道双向 30fps, 10min.

方向与计数:
  本机->车机: python canalystii 发 0x456(标准帧), 车机 candump -L can?,456:7FF | wc -l 计数
  车机->本机: 车机 cangen -e -n 18000 (扩展帧), 本机 rx_pending+clear_rx_buffer 累加计数
             (固件 RX bulk read 坏, 只能查 rx_pending 计数器, 不能读帧)
期望: 每通道每方向 18000 帧 (cangen -n 固定计数, 33ms/33.333ms gap 只影响速率不影响总数)
"""
import ctypes
import json
import os
import threading
import time

import pexpect
from canalystii import CanalystDevice
from canalystii.protocol import Message, MessageStatusResponse

HOST = "kylin@192.168.1.30"
PW = os.environ.get("CAN_CAR_SSH_PW", "")  # 口令不落盘；车机已配密钥登录时可留空
FPS = 30
DURATION = 600
N_FRAMES = FPS * DURATION  # 18000
TX_ID = 0x456
RESULT = "/tmp/opencode/can-stress/result.json"
LOG = "/tmp/opencode/can-stress/run.log"

_lf = open(LOG, "w", buffering=1)
usb_lock = threading.Lock()


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line)
    _lf.write(line + "\n")


def ssh_run(cmd, timeout=60):
    child = pexpect.spawn(
        "ssh",
        ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
         "-o", "ConnectTimeout=8", HOST, cmd],
        timeout=timeout, encoding="utf-8",
    )
    idx = child.expect(["password:", pexpect.EOF])
    if idx == 0:
        child.sendline(PW)
        idx = child.expect([pexpect.EOF, "Permission denied"], timeout=timeout)
        if idx == 1:
            child.close()
            raise RuntimeError("ssh 认证失败：车机要求口令登录时，请先 export CAN_CAR_SSH_PW")
    out = (child.before or "").strip()
    child.close()
    return out


def out_int(out):
    for line in reversed(out.strip().splitlines()):
        line = line.strip()
        if line.isdigit():
            return int(line)
    return -1


def main():
    res = {"precheck": {}, "local_tx": {}, "local_rx": {}, "remote_rx": {},
           "status_samples": [], "errors": []}

    log("open CanalystDevice (both ch @250k)")
    dev = CanalystDevice(device_index=0, bitrate=250000)
    log("device open OK")

    # 清场上次崩测遗留: 车机 nohup 出去的 cangen/candump 还在跑
    leftover = ssh_run("pgrep -x cangen -a; pgrep -x candump -a; echo ---; echo listed")
    log("车机遗留进程: " + leftover.splitlines()[0] if leftover.strip() else "车机无遗留进程")
    ssh_run("pkill -x cangen; pkill -x candump; rm -f /tmp/stress_*; echo cleaned")

    try:
        # ---------- Phase A: 接线预检 (本机 0x456 burst -> 车机 candump) ----------
        log("phase A: wiring precheck, 20 frames/ch")
        ssh_run("rm -f /tmp/stress_*; for c in can0 can1; do nohup bash -c "
                "\"timeout 12 candump -L $c,456:7FF 2>/dev/null | wc -l > /tmp/stress_pre_$c.txt\" "
                ">/dev/null 2>&1 & done; echo ARMED", timeout=30)
        time.sleep(2)
        for ch in (0, 1):
            for i in range(20):
                m = Message(can_id=TX_ID, timestamp=0, time_flag=1, send_type=0,
                            remote=0, extended=0, data_len=8,
                            data=(ctypes.c_ubyte * 8)(TX_ID >> 8, TX_ID & 0xFF, ch, i, 0xAA, 0x55, 0xAA, 0x55))
                dev.send(ch, [m])
                time.sleep(0.03)
        time.sleep(11)
        for ch, name in ((0, "can0"), (1, "can1")):
            n = out_int(ssh_run("cat /tmp/stress_pre_%s.txt" % name))
            res["precheck"][name] = n
            log(f"precheck {name}: 车机收到 {n}/20")
            if n < 15:
                diag = ssh_run("ip -details link show %s | grep state; "
                               "ip -s link show %s | tail -3" % (name, name))
                log(f"ABORT: {name} 预检失败, 车机侧诊断:\n{diag}")
                res["errors"].append(f"precheck {name} failed: {n}/20")
                json.dump(res, open(RESULT, "w"), ensure_ascii=False, indent=1)
                return
        log("precheck PASS, 接线/ACK 正常")

        # ---------- Phase B: 10min 主测 ----------
        for ch in (0, 1):
            dev.clear_rx_buffer(ch)

        # 1) 车机 candump 计数器先就位 (无 timeout, 结束时 pkill -x candump 收数)
        ssh_run("for c in can0 can1; do nohup bash -c "
                "\"candump -L $c,456:7FF 2>/dev/null | wc -l > /tmp/stress_rx_$c.txt\" "
                ">/dev/null 2>&1 & done; echo ARMED", timeout=30)

        # 2) 本机 RX drain 线程 (rx_pending 累加 + 清缓冲) + 每 30s 采样错误计数器
        rx_count = {0: 0, 1: 0}
        stop_ev = threading.Event()

        def drain():
            polls = 0
            while not stop_ev.is_set():
                for ch in (0, 1):
                    with usb_lock:
                        st = dev.send_command(ch, dev.COMMAND_MESSAGE_STATUS, MessageStatusResponse)
                    n = st.rx_pending
                    if n:
                        rx_count[ch] += n
                        with usb_lock:
                            dev.clear_rx_buffer(ch)
                polls += 1
                if polls % 120 == 0:  # 30s
                    sample = {"t": time.strftime("%H:%M:%S")}
                    for ch, name in ((0, "can0"), (1, "can1")):
                        with usb_lock:
                            cs = dev.get_can_status(ch)
                        sample[name] = {"status": cs.reg_status,
                                        "tec": cs.reg_te_counter, "rec": cs.reg_re_counter}
                    res["status_samples"].append(sample)
                    log(f"progress: rx0={rx_count[0]} rx1={rx_count[1]} "
                        f"can0={sample['can0']} can1={sample['can1']}")
                stop_ev.wait(0.25)

        th = threading.Thread(target=drain, daemon=True)
        th.start()

        # 3) 车机 cangen 发送器启动 (扩展帧避免 0x456 撞车; -n 18000 定数)
        ssh_run("for c in can0 can1; do nohup cangen $c -e -g 33.333 -n 18000 "
                ">/tmp/stress_tx_$c.log 2>&1 & done; echo GO", timeout=30)
        log("cangen senders GO, local TX start")
        t0 = time.monotonic()

        # 4) 本机 TX: 单线程双通道, 精确 1/30 节拍, 载荷带序号
        tx_stat = {0: {"sent": 0, "late": 0}, 1: {"sent": 0, "late": 0}}
        interval = 1.0 / FPS
        try:
            for i in range(N_FRAMES):
                target = t0 + (i + 1) * interval
                delay = target - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                seq = i.to_bytes(4, "big")
                for ch in (0, 1):
                    m = Message(can_id=TX_ID, timestamp=0, time_flag=1, send_type=0,
                                remote=0, extended=0, data_len=8,
                                data=(ctypes.c_ubyte * 8)(*seq, ch, 0x45, 0x68, 0xAA))
                    try:
                        with usb_lock:
                            dev.send(ch, [m])
                        tx_stat[ch]["sent"] += 1
                    except Exception as e:
                        if len(res["errors"]) < 20:
                            res["errors"].append(f"tx ch{ch} #{i}: {type(e).__name__} {e}")
                    if time.monotonic() > target + 0.005:
                        tx_stat[ch]["late"] += 1
        except Exception as e:
            res["errors"].append(f"tx loop fatal: {type(e).__name__} {e}")
            log(f"TX loop fatal: {e}")

        elapsed = time.monotonic() - t0
        log(f"local TX done in {elapsed:.1f}s: {tx_stat}")

        # 5) 收尾: 等尾巴 -> 停 drain -> 停车机 candump -> 收数
        time.sleep(2)
        stop_ev.set()
        th.join(timeout=10)
        for ch in (0, 1):
            # 最终再补一轮 drain
            with usb_lock:
                st = dev.send_command(ch, dev.COMMAND_MESSAGE_STATUS, MessageStatusResponse)
                rx_count[ch] += st.rx_pending
                dev.clear_rx_buffer(ch)
                dev.stop(ch)

        ssh_run("pkill -x candump; sleep 1; echo killed")  # -x 精确名匹配, 防 pkill -f 自杀坑
        for ch, name in ((0, "can0"), (1, "can1")):
            res["local_rx"][name] = rx_count[ch]
            res["remote_rx"][name] = out_int(ssh_run("cat /tmp/stress_rx_%s.txt" % name))
            res["local_tx"][name] = tx_stat[ch]

        res["remote_after"] = ssh_run(
            "ip -details link show can0 | grep state; ip -details link show can1 | grep state; "
            "ip -s link show can0 | tail -4; ip -s link show can1 | tail -4; uptime -p",
            timeout=30)
        log("remote after-test:\n" + res["remote_after"])

        json.dump(res, open(RESULT, "w"), ensure_ascii=False, indent=1)
        log(f"RESULT local_tx={res['local_tx']} remote_rx(本机->车机)={res['remote_rx']} "
            f"local_rx(车机->本机)={res['local_rx']}")
    finally:
        for ch in (0, 1):
            try:
                dev.stop(ch)
            except Exception:
                pass
        dev._dev.reset()
        log("device released")


if __name__ == "__main__":
    main()
