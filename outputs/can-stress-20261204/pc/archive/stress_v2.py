#!/usr/bin/env python3
"""双向压测 v2: 禁用 clear_rx_buffer (判别实验证实其毒化固件).
probe: 5000帧@500fps -> 测 receive() bulk读可用性 + FIFO容量
main : can0/can1 双向 18000/通道/方向 @30fps×600s
  RX计数: receive()可用 -> 读帧排空(精确); 否则 rx_pending 只读累积(零clear, 不毒化)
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
SU_PW = os.environ.get("CAN_CAR_SUDO_PW", "")  # 车机 sudo 口令，从环境变量读取
FPS = 30
N_FRAMES = 18000
TX_ID = 0x456
RESULT = "/tmp/opencode/can-stress/result_v2.json"
LOG = "/tmp/opencode/can-stress/run_v2.log"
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
    out = "\n".join(l for l in out.splitlines()
                    if not l.startswith(("Warning:", "Kylin V10")))
    return out.strip()


def out_int(out):
    for line in reversed(out.strip().splitlines()):
        if line.strip().isdigit():
            return int(line.strip())
    return -1


def tx_packets(chan):
    import subprocess
    r = subprocess.run(["ip", "-j", "-s", "link", "show", chan],
                       capture_output=True, text=True)
    d = json.loads(r.stdout)[0]
    return d["statistics"]["tx"]["packets"]


def open_dev():
    return CanalystDevice(device_index=0, bitrate=250000)


def mkmsg(seq, ch, tag):
    return Message(can_id=TX_ID, timestamp=0, time_flag=1, send_type=0,
                   remote=0, extended=0, data_len=8,
                   data=(ctypes.c_ubyte * 8)(*seq, ch, tag, 0xAA, 0x55, 0x00))


def main():
    res = {"probe": {}, "local_tx": {}, "local_rx": {}, "remote_rx": {},
           "car_tx_delta": {}, "status_samples": [], "errors": []}

    ssh_run("pkill -x cangen; pkill -x candump; rm -f /tmp/stress_*; echo cleaned")

    # ===== probe: FIFO容量 + receive() 可用性 =====
    dev = open_dev()
    log("probe: cangen 5000 @500fps on can0, adapter rx_pending 监控")
    ssh_run("nohup cangen can0 -e -g 2 -n 5000 >/tmp/stress_probe.log 2>&1 & echo GO")
    rx_mode = "pending"
    for wait_at in (6, 9):
        time.sleep(wait_at)
        try:
            with usb_lock:
                msgs = dev.receive(0)
            if msgs:
                rx_mode = "receive"
                log(f"probe: receive() WORKS, got {len(msgs)} frames")
                break
            log("probe: receive() returned empty (bulk read broken)")
        except Exception as e:
            log(f"probe: receive() FAIL: {type(e).__name__} {e}")
            break
    time.sleep(14)
    with usb_lock:
        st = dev.send_command(0, dev.COMMAND_MESSAGE_STATUS, MessageStatusResponse)
    res["probe"] = {"rx_mode": rx_mode, "pending_after_5000": st.rx_pending}
    log(f"probe done: rx_mode={rx_mode} pending={st.rx_pending} (容量≥{st.rx_pending})")
    # 重开设备拿干净 FIFO (reset 清固件残留态, 不用 clear)
    try:
        dev.stop(0)
        dev.stop(1)
    except Exception:
        pass
    dev._dev.reset()
    time.sleep(2)
    dev = open_dev()
    log("device reopened clean")

    try:
        # ===== main: 双向 18000 ×4 =====
        for ch in (0, 1):
            with usb_lock:
                dev.send_command(ch, dev.COMMAND_MESSAGE_STATUS, MessageStatusResponse)
        tx0 = {"can0": tx_packets("can0"), "can1": tx_packets("can1")}

        ssh_run("for c in can0 can1; do nohup bash -c "
                "\"candump -L $c,456:7FF 2>/dev/null | wc -l > /tmp/stress_rx_$c.txt\" "
                ">/dev/null 2>&1 & done; echo ARMED", timeout=30)

        rx_count = {0: 0, 1: 0}
        pend_max = {0: 0, 1: 0}
        stop_ev = threading.Event()

        def drain():
            polls = 0
            while not stop_ev.is_set():
                polls += 1
                if rx_mode == "receive":
                    for ch in (0, 1):
                        try:
                            with usb_lock:
                                msgs = dev.receive(ch)
                            rx_count[ch] += len(msgs)
                        except Exception as e:
                            if len(res["errors"]) < 20:
                                res["errors"].append(f"receive ch{ch}: {type(e).__name__}")
                else:
                    for ch in (0, 1):
                        with usb_lock:
                            st = dev.send_command(ch, dev.COMMAND_MESSAGE_STATUS, MessageStatusResponse)
                        pend_max[ch] = max(pend_max[ch], st.rx_pending)
                if polls % 6 == 0:  # 60s
                    sample = {"t": time.strftime("%H:%M:%S")}
                    for ch, name in ((0, "can0"), (1, "can1")):
                        with usb_lock:
                            cs = dev.get_can_status(ch)
                        sample[name] = {"status": cs.reg_status,
                                        "tec": cs.reg_te_counter, "rec": cs.reg_re_counter}
                    res["status_samples"].append(sample)
                    log(f"progress: rx0={rx_count[0]} rx1={rx_count[1]} "
                        f"pend0={pend_max[0]} pend1={pend_max[1]} {sample['can0']} {sample['can1']}")
                stop_ev.wait(2.0 if rx_mode == "receive" else 10.0)

        th = threading.Thread(target=drain, daemon=True)
        th.start()

        ssh_run("for c in can0 can1; do nohup cangen $c -e -g 33.333 -n 18000 "
                ">/tmp/stress_tx_$c.log 2>&1 & done; echo GO", timeout=30)
        log(f"cangen GO (rx_mode={rx_mode}), local TX start")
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
                m = mkmsg(seq, ch, 0x45)
                try:
                    with usb_lock:
                        dev.send(ch, [m])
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

        for ch in (0, 1):
            with usb_lock:
                st = dev.send_command(ch, dev.COMMAND_MESSAGE_STATUS, MessageStatusResponse)
                rx_count[ch] += st.rx_pending
                dev.stop(ch)
        ssh_run("pkill -x candump; sleep 1; echo k")

        tx1 = {"can0": tx_packets("can0"), "can1": tx_packets("can1")}
        for ch, name in ((0, "can0"), (1, "can1")):
            res["local_tx"][name] = tx_stat[ch]
            res["local_rx"][name] = rx_count[ch]
            res["car_tx_delta"][name] = tx1[name] - tx0[name]
            res["remote_rx"][name] = out_int(ssh_run(f"cat /tmp/stress_rx_{name}.txt"))

        res["cangen_logs"] = ssh_run("cat /tmp/stress_tx_can0.log /tmp/stress_tx_can1.log; echo ---")
        res["remote_after"] = ssh_run(
            "ip -details link show can0 | grep state; ip -details link show can1 | grep state; uptime -p",
            timeout=30)
        res["dmesg_can"] = ssh_run(
            f"echo '{SU_PW}' | sudo -S dmesg -T 2>/dev/null | "
            "grep -iE 'mcp25|internal error|nobody cared|ENOBUF' | tail -15; echo ---", timeout=40)
        json.dump(res, open(RESULT, "w"), ensure_ascii=False, indent=1)
        log(f"RESULT local_tx={res['local_tx']}")
        log(f"RESULT remote_rx(本机->车机)={res['remote_rx']}  car_tx_delta(车机实发)={res['car_tx_delta']}")
        log(f"RESULT local_rx(车机->本机)={res['local_rx']}  rx_mode={rx_mode} pend_max={pend_max}")
        log(f"RESULT cangen_logs={res['cangen_logs'][:200]}")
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
