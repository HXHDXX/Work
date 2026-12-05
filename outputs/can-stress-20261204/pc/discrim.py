#!/usr/bin/env python3
"""判别实验: T0=适配器TX隔离测, T2=车机TX隔离测. 各60s@30fps=1800帧.
定位 30fps 双向压测丢帧根因: 适配器TX引擎 vs clear_rx_buffer 交互. """
import ctypes
import json
import os
import threading
import time

import pexpect
from canalystii import CanalystDevice
from canalystii.protocol import Message

HOST = "kylin@192.168.1.30"
PW = os.environ.get("CAN_CAR_SSH_PW", "")  # 口令不落盘；车机已配密钥登录时可留空
FPS = 30
N = 1800  # 60s
TX_ID = 0x456
RESULT = "/tmp/opencode/can-stress/discrim.json"
LOG = "/tmp/opencode/can-stress/discrim.log"
_lf = open(LOG, "w", buffering=1)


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
    out = (child.before or "").strip()
    child.close()
    return out


def out_int(out):
    for line in reversed(out.strip().splitlines()):
        if line.strip().isdigit():
            return int(line.strip())
    return -1


def arm_candump():
    ssh_run("rm -f /tmp/disc_*; for c in can0 can1; do nohup bash -c "
            "\"candump -L $c,456:7FF 2>/dev/null | wc -l > /tmp/disc_rx_$c.txt\" "
            ">/dev/null 2>&1 & done; echo ARMED")


def stop_candump():
    ssh_run("pkill -x candump; sleep 1; echo k")


def main():
    res = {}
    dev = CanalystDevice(device_index=0, bitrate=250000)
    log("device open")

    try:
        # ===== T0: 适配器TX隔离 (无轮询/无clear, 适配器只发) =====
        log("T0 start: adapter TX 1800/ch @30fps, no USB polling")
        arm_candump()
        time.sleep(1)
        t0 = time.monotonic()
        stat = {0: 0, 1: 0}
        interval = 1.0 / FPS
        for i in range(N):
            target = t0 + (i + 1) * interval
            d = target - time.monotonic()
            if d > 0:
                time.sleep(d)
            seq = i.to_bytes(4, "big")
            for ch in (0, 1):
                m = Message(can_id=TX_ID, timestamp=0, time_flag=1, send_type=0,
                            remote=0, extended=0, data_len=8,
                            data=(ctypes.c_ubyte * 8)(*seq, ch, 0xD0, 0x01, 0xAA))
                dev.send(ch, [m])
                stat[ch] += 1
        log(f"T0 TX done {time.monotonic()-t0:.1f}s sent={stat}")
        time.sleep(2)
        stop_candump()
        t0r = {n: out_int(ssh_run(f"cat /tmp/disc_rx_{n}.txt")) for n in ("can0", "can1")}
        t0tx = ssh_run("ip -s link show can0 | tail -2; ip -s link show can1 | tail -2")
        res["T0_adapter_tx"] = {"sent": stat, "car_recv": t0r, "ip_s": t0tx}
        log(f"T0 RESULT sent={stat} car_recv={t0r}")

        # ===== T2: 车机TX隔离 (适配器静默, 仅ACK; 无candump 需求) =====
        log("T2 start: cangen 1800/ch @30fps, adapter idle")
        ssh_run("rm -f /tmp/disc_*; for c in can0 can1; do nohup cangen $c -e -g 33.333 -n 1800 "
                ">/tmp/disc_tx_$c.log 2>&1 & done; echo GO")
        tx_before = ssh_run("ip -s link show can0 | tail -2 | head -1; ip -s link show can1 | tail -2 | head -1")
        time.sleep(70)
        alive = ssh_run("pgrep -x cangen >/dev/null && echo ALIVE || echo EXITED; "
                        "head -3 /tmp/disc_tx_can0.log /tmp/disc_tx_can1.log; echo ---")
        tx_after = ssh_run("ip -s link show can0 | tail -2 | head -1; ip -s link show can1 | tail -2 | head -1")
        # 适配器最终 rx_pending 一次性读 (不clear, 看饱和值)
        pend = {}
        for ch, name in ((0, "can0"), (1, "can1")):
            from canalystii.protocol import MessageStatusResponse
            st = dev.send_command(ch, dev.COMMAND_MESSAGE_STATUS, MessageStatusResponse)
            pend[name] = st.rx_pending
        res["T2_car_tx"] = {"cangen_state": alive, "tx_before": tx_before,
                            "tx_after": tx_after, "adapter_rx_pending_final": pend}
        log(f"T2 RESULT cangen={alive.splitlines()[0]} tx_before={tx_before} tx_after={tx_after} pend={pend}")

        json.dump(res, open(RESULT, "w"), ensure_ascii=False, indent=1)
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
