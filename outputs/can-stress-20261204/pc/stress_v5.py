#!/usr/bin/env python3
"""双向压测 v5: 1min×30fps = 1800帧/通道/方向.
零clear; pending只读10s采样; FIFO容量~2000>1800 => 车机->本机方向可帧级精确对账.
PASS: candump==1800 (本机->车机) + pending==1800 & tx_delta==1800 & 零ENOBUFS (车机->本机)"""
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
N_FRAMES = 1800
TX_ID = 0x456
RESULT = "/tmp/opencode/can-stress/result_v5.json"
LOG = "/tmp/opencode/can-stress/run_v5.log"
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


def car_tx_packets(chan):
    return out_int(ssh_run(f"ip -s link show {chan} | awk '/TX:/{{getline; print $2}}'"))


def mkmsg(seq, ch):
    return Message(can_id=TX_ID, timestamp=0, time_flag=1, send_type=0,
                   remote=0, extended=0, data_len=8,
                   data=(ctypes.c_ubyte * 8)(*seq, ch, 0x45, 0xAA, 0x55))


def main():
    res = {"local_tx": {}, "remote_rx_candump": {}, "car_tx_delta": {},
           "adapter_pend_final": {}, "status_samples": [], "errors": []}

    ssh_run("pkill -x cangen; pkill -x candump; rm -f /tmp/stress_*; echo cleaned")
    dev = CanalystDevice(device_index=0, bitrate=250000)
    log("device open")

    try:
        tx0 = {c: car_tx_packets(c) for c in ("can0", "can1")}
        ssh_run("for c in can0 can1; do nohup bash -c "
                "\"candump -L $c,456:7FF 2>/dev/null | wc -l > /tmp/stress_rx_$c.txt\" "
                ">/dev/null 2>&1 & done; echo ARMED", timeout=30)

        pend_last = {0: 0, 1: 0}
        stop_ev = threading.Event()

        def sampler():
            polls = 0
            while not stop_ev.is_set():
                polls += 1
                for ch in (0, 1):
                    try:
                        with usb_lock:
                            st = dev.send_command(ch, dev.COMMAND_MESSAGE_STATUS, MessageStatusResponse)
                        pend_last[ch] = st.rx_pending
                    except Exception as e:
                        if len(res["errors"]) < 20:
                            res["errors"].append(f"pending ch{ch}: {type(e).__name__} {e}")
                if polls % 3 == 0:  # 30s
                    s = {"t": time.strftime("%H:%M:%S")}
                    for ch, name in ((0, "can0"), (1, "can1")):
                        with usb_lock:
                            cs = dev.get_can_status(ch)
                        s[name] = f"tec={cs.reg_te_counter} rec={cs.reg_re_counter}"
                    res["status_samples"].append(s)
                    log(f"progress: pend0={pend_last[0]} pend1={pend_last[1]} {s}")
                stop_ev.wait(10.0)

        th = threading.Thread(target=sampler, daemon=True)
        th.start()

        ssh_run("for c in can0 can1; do nohup cangen $c -e -g 33.333 -n 1800 "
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
                        dev.send(ch, [mkmsg(seq, ch)])
                    tx_stat[ch]["sent"] += 1
                except Exception as e:
                    if len(res["errors"]) < 20:
                        res["errors"].append(f"tx ch{ch} #{i}: {type(e).__name__} {e}")
                if time.monotonic() > target + 0.005:
                    tx_stat[ch]["late"] += 1
            if i == 20 and tx_stat[0]["sent"] == 0:
                log(f"EARLY-FAIL: 前20帧全失败: {res['errors'][:3]}")
        log(f"local TX done {time.monotonic()-t0:.1f}s: {tx_stat}")

        time.sleep(3)
        stop_ev.set()
        th.join(timeout=15)
        for ch in (0, 1):
            try:
                with usb_lock:
                    st = dev.send_command(ch, dev.COMMAND_MESSAGE_STATUS, MessageStatusResponse)
                pend_last[ch] = st.rx_pending
                dev.stop(ch)
            except Exception:
                pass
        ssh_run("pkill -x candump; sleep 1; echo k")

        tx1 = {c: car_tx_packets(c) for c in ("can0", "can1")}
        res["local_tx"] = {n: tx_stat[ch] for ch, n in ((0, "can0"), (1, "can1"))}
        res["remote_rx_candump"] = {n: out_int(ssh_run(f"cat /tmp/stress_rx_{n}.txt"))
                                    for n in ("can0", "can1")}
        res["car_tx_delta"] = {c: tx1[c] - tx0[c] for c in ("can0", "can1")}
        res["adapter_pend_final"] = {("can0", "can1")[ch]: pend_last[ch] for ch in (0, 1)}
        res["cangen_logs"] = ssh_run("cat /tmp/stress_tx_can0.log /tmp/stress_tx_can1.log; echo ---")
        res["remote_state"] = ssh_run("ip -details link show can0 | grep state; "
                                      "ip -details link show can1 | grep state; uptime -p", timeout=30)
        json.dump(res, open(RESULT, "w"), ensure_ascii=False, indent=1)
        log(f"RESULT candump(本机->车机)={res['remote_rx_candump']} local_tx={res['local_tx']}")
        log(f"RESULT car_tx_delta={res['car_tx_delta']} adapter_pend={res['adapter_pend_final']}")
        log(f"RESULT cangen_logs={res['cangen_logs'][:200]}")
        log(f"RESULT remote_state={res['remote_state']}")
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
