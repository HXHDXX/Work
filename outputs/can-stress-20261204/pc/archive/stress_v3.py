#!/usr/bin/env python3
"""双向压测 v3: 全程零 clear_rx_buffer.
probe: 2000帧@100fps -> receive()可用性 + FIFO容量(温和速率, 防 cangen ENOBUFS)
main : can0/can1 双向 18000/通道/方向 @30fps×600s
  本机->车机: candump 精确计数
  车机->本机: rx_pending 只读累积(30s一查) + 结束净空验证突发1800/1800精确对账
"""
import ctypes
import json
import os
import re
import subprocess
import threading
import time

import pexpect
from canalystii import CanalystDevice
from canalystii.protocol import Message, MessageStatusResponse

HOST = "kylin@192.168.1.30"
PW = os.environ.get("CAN_CAR_SSH_PW", "")  # 口令不落盘；车机已配密钥登录时可留空
SU_PW = os.environ.get("CAN_CAR_SUDO_PW", "")  # 车机 sudo 口令，从环境变量读取
FPS = 30
N_FRAMES = 18000
TX_ID = 0x456
RESULT = "/tmp/opencode/can-stress/result_v3.json"
LOG = "/tmp/opencode/can-stress/run_v3.log"
_lf = open(LOG, "w", buffering=1)
usb_lock = threading.Lock()


def log(m):
    line = f"[{time.strftime('%H:%M:%S')}] {m}"
    print(line)
    _lf.write(line + "\n")


def ssh_run(cmd, timeout=60):
    child = pexpect.spawn("ssh",
                          ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                           "-o", "ConnectTimeout=8", HOST, cmd],
                          timeout=timeout, encoding="utf-8")
    idx = child.expect(["password:", pexpect.EOF])
    if idx == 0:
        child.sendline(PW)
        idx = child.expect([pexpect.EOF, "Permission denied"], timeout=timeout)
        if idx == 1:
            child.close()
            raise RuntimeError("ssh 认证失败：车机要求口令登录时，请先 export CAN_CAR_SSH_PW")
    out = (child.before or "")
    child.close()
    return "\n".join(l for l in out.splitlines()
                     if not l.startswith(("Warning:", "Kylin V10"))).strip()


def out_int(out):
    for line in reversed(out.strip().splitlines()):
        if line.strip().isdigit():
            return int(line.strip())
    return -1


def tx_packets(chan):
    r = subprocess.run(["ip", "-s", "link", "show", chan], capture_output=True, text=True)
    m = re.search(r"TX:\s+\d+\s+(\d+)", r.stdout)
    return int(m.group(1)) if m else -1


def release(dev):
    for ch in (0, 1):
        try:
            dev.stop(ch)
        except Exception:
            pass
    dev._dev.reset()
    dev._dev = None  # 防 __del__ 二次 reset 段错误


def mkmsg(seq, ch, tag):
    return Message(can_id=TX_ID, timestamp=0, time_flag=1, send_type=0,
                   remote=0, extended=0, data_len=8,
                   data=(ctypes.c_ubyte * 8)(*seq, ch, tag, 0xAA, 0x55, 0x00))


def read_pending(dev, ch):
    with usb_lock:
        st = dev.send_command(ch, dev.COMMAND_MESSAGE_STATUS, MessageStatusResponse)
    return st.rx_pending


def main():
    res = {"probe": {}, "main": {}, "validate": {}, "status_samples": [], "errors": []}

    ssh_run("pkill -x cangen; pkill -x candump; rm -f /tmp/stress_*; echo cleaned")

    # ===== probe =====
    dev = CanalystDevice(device_index=0, bitrate=250000)
    log("probe: cangen 2000 @100fps can0")
    ssh_run("nohup cangen can0 -e -g 10 -n 2000 >/tmp/stress_probe.log 2>&1 & echo GO")
    time.sleep(12)
    p_mid = read_pending(dev, 0)
    got = 0
    if p_mid > 100:
        try:
            with usb_lock:
                msgs = dev.receive(0)
            got = len(msgs)
            log(f"probe: receive() got {got} frames")
        except Exception as e:
            log(f"probe: receive() FAIL: {type(e).__name__}")
    else:
        log(f"probe: pending={p_mid} @t+12s, cangen 疑似未发出")
    time.sleep(11)
    p_end = read_pending(dev, 0)
    plog = ssh_run("cat /tmp/stress_probe.log; echo ---")
    res["probe"] = {"pending_mid": p_mid, "pending_end": p_end, "received_via_bulk": got,
                    "capacity_hint": p_end + got, "probe_log": plog}
    log(f"probe done: mid={p_mid} end={p_end} bulk={got} log={plog[:120]}")
    rx_mode = "receive" if got > 0 else "pending"
    release(dev)
    time.sleep(2)
    dev = CanalystDevice(device_index=0, bitrate=250000)
    log(f"device reopened, rx_mode={rx_mode}")

    try:
        # ===== main =====
        tx0 = {"can0": tx_packets("can0"), "can1": tx_packets("can1")}
        ssh_run("for c in can0 can1; do nohup bash -c "
                "\"candump -L $c,456:7FF 2>/dev/null | wc -l > /tmp/stress_rx_$c.txt\" "
                ">/dev/null 2>&1 & done; echo ARMED", timeout=30)

        pend_max = {0: 0, 1: 0}
        stop_ev = threading.Event()

        def drain():
            polls = 0
            while not stop_ev.is_set():
                polls += 1
                for ch in (0, 1):
                    try:
                        pend_max[ch] = max(pend_max[ch], read_pending(dev, ch))
                    except Exception as e:
                        if len(res["errors"]) < 20:
                            res["errors"].append(f"pending ch{ch}: {type(e).__name__}")
                if polls % 4 == 0:  # 120s
                    sample = {"t": time.strftime("%H:%M:%S")}
                    for ch, name in ((0, "can0"), (1, "can1")):
                        with usb_lock:
                            cs = dev.get_can_status(ch)
                        sample[name] = f"tec={cs.reg_te_counter} rec={cs.reg_re_counter}"
                    res["status_samples"].append(sample)
                    log(f"progress: pend0={pend_max[0]} pend1={pend_max[1]} {sample}")
                stop_ev.wait(30.0)

        th = threading.Thread(target=drain, daemon=True)
        th.start()

        ssh_run("for c in can0 can1; do nohup cangen $c -e -g 33.333 -n 18000 "
                ">/tmp/stress_tx_$c.log 2>&1 & done; echo GO", timeout=30)
        log("cangen GO, local TX start")
        t0 = time.monotonic()
        tx_stat = {0: {"sent": 0, "late": 0}, 1: {"sent": 0, "late": 0}}
        interval = 1.0 / FPS
        for i in range(N_FRAMES):
            target = t0 + (i + 1) * interval
            d = target - time.monotonic()
            if d > 0:
                time.sleep(d)
            seq = i.to_bytes(4, "big")
            for ch in (0, 1):
                try:
                    with usb_lock:
                        dev.send(ch, [mkmsg(seq, ch, 0x45)])
                    tx_stat[ch]["sent"] += 1
                except Exception as e:
                    if len(res["errors"]) < 20:
                        res["errors"].append(f"tx ch{ch} #{i}: {type(e).__name__} {e}")
                if time.monotonic() > target + 0.005:
                    tx_stat[ch]["late"] += 1
        log(f"local TX done {time.monotonic()-t0:.1f}s: {tx_stat}")

        time.sleep(3)
        stop_ev.set()
        th.join(timeout=15)
        final_pend = {0: read_pending(dev, 0), 1: read_pending(dev, 1)}
        release(dev)
        ssh_run("pkill -x candump; sleep 1; echo k")

        tx1 = {c: tx_packets(c) for c in ("can0", "can1")}
        res["main"] = {
            "local_tx": {n: tx_stat[ch] for ch, n in ((0, "can0"), (1, "can1"))},
            "remote_rx_candump": {n: out_int(ssh_run(f"cat /tmp/stress_rx_{n}.txt"))
                                  for n in ("can0", "can1")},
            "car_tx_delta": {c: tx1[c] - tx0[c] for c in ("can0", "can1")},
            "adapter_rx_pending_final": {("can0", "can1")[ch]: final_pend[ch] for ch in (0, 1)},
            "pend_max_seen": {("can0", "can1")[ch]: pend_max[ch] for ch in (0, 1)},
            "cangen_logs": ssh_run("cat /tmp/stress_tx_can0.log /tmp/stress_tx_can1.log; echo ---"),
            "remote_state": ssh_run("ip -details link show can0 | grep state; "
                                    "ip -details link show can1 | grep state; uptime -p", timeout=30),
        }
        log(f"MAIN RESULT: candump={res['main']['remote_rx_candump']} "
            f"car_tx_delta={res['main']['car_tx_delta']} "
            f"pend_final={res['main']['adapter_rx_pending_final']} "
            f"pend_max={res['main']['pend_max_seen']}")
        log(f"cangen_logs: {res['main']['cangen_logs'][:200]}")
        log(f"remote_state: {res['main']['remote_state']}")

        # ===== 净空验证突发: 重开干净设备, cangen 1800/通道, pending 精确对账 =====
        time.sleep(2)
        dev = CanalystDevice(device_index=0, bitrate=250000)
        log("validate: fresh device, cangen 1800/ch @30fps")
        vbefore = {c: tx_packets(c) for c in ("can0", "can1")}
        ssh_run("for c in can0 can1; do nohup cangen $c -e -g 33.333 -n 1800 "
                ">/tmp/stress_val_$c.log 2>&1 & done; echo GO")
        time.sleep(70)
        vpend = {0: read_pending(dev, 0), 1: read_pending(dev, 1)}
        vlog = ssh_run("cat /tmp/stress_val_can0.log /tmp/stress_val_can1.log; echo ---")
        vafter = {c: tx_packets(c) for c in ("can0", "can1")}
        res["validate"] = {"adapter_rx_pending": {("can0", "can1")[ch]: vpend[ch] for ch in (0, 1)},
                           "car_tx_delta": {c: vafter[c] - vbefore[c] for c in ("can0", "can1")},
                           "cangen_logs": vlog}
        log(f"VALIDATE RESULT: pend={vpend} tx_delta={res['validate']['car_tx_delta']} log={vlog[:120]}")

        res["dmesg_can"] = ssh_run(
            f"echo '{SU_PW}' | sudo -S dmesg -T 2>/dev/null | "
            "grep -iE 'mcp25|internal error|nobody cared' | tail -12; echo ---", timeout=40)
        json.dump(res, open(RESULT, "w"), ensure_ascii=False, indent=1)
    finally:
        release(dev)
        log("device released")


if __name__ == "__main__":
    main()
