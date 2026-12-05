#!/usr/bin/env python3
"""双向压测 v4 (final): 30fps×600s, 每通道每方向18000帧.
修复: payload 8字节(4seq+ch+tag+2const); 车机TX delta改ssh远端awk解析.
零clear_rx_buffer; pending 30s只读采样; 状态120s采样.
判定:
  本机->车机: 车机candump计数 == 18000 (帧级)
  车机->本机: 车机TX delta == 18000 + 零ENOBUFS + TEC/REC=0 (CAN ACK=正确接收证明)
             + adapter pending==2000(FIFO帧级旁证, 容量上限)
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
N_FRAMES = 18000
TX_ID = 0x456
RESULT = "/tmp/opencode/can-stress/result_v4.json"
LOG = "/tmp/opencode/can-stress/run_v4.log"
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


def car_tx_packets(chan):
    out = ssh_run(f"ip -s link show {chan} | awk '/TX:/{{getline; print $2}}'")
    return out_int(out)


def out_int(out):
    for line in reversed(out.strip().splitlines()):
        if line.strip().isdigit():
            return int(line.strip())
    return -1


def mkmsg(seq, ch):
    # 4(seq)+1(ch)+1(tag)+2(const) = 8 字节, 严数
    return Message(can_id=TX_ID, timestamp=0, time_flag=1, send_type=0,
                   remote=0, extended=0, data_len=8,
                   data=(ctypes.c_ubyte * 8)(*seq, ch, 0x45, 0xAA, 0x55))


def main():
    res = {"local_tx": {}, "remote_rx_candump": {}, "car_tx_delta": {},
           "adapter_pend_max": {}, "status_samples": [], "errors": []}

    ssh_run("pkill -x cangen; pkill -x candump; rm -f /tmp/stress_*; echo cleaned")
    dev = CanalystDevice(device_index=0, bitrate=250000)
    log("device open")

    try:
        tx0 = {c: car_tx_packets(c) for c in ("can0", "can1")}
        log(f"car tx baseline: {tx0}")

        ssh_run("for c in can0 can1; do nohup bash -c "
                "\"candump -L $c,456:7FF 2>/dev/null | wc -l > /tmp/stress_rx_$c.txt\" "
                ">/dev/null 2>&1 & done; echo ARMED", timeout=30)

        pend_max = {0: 0, 1: 0}
        stop_ev = threading.Event()

        def sampler():
            polls = 0
            while not stop_ev.is_set():
                polls += 1
                for ch in (0, 1):
                    try:
                        with usb_lock:
                            st = dev.send_command(ch, dev.COMMAND_MESSAGE_STATUS, MessageStatusResponse)
                        pend_max[ch] = max(pend_max[ch], st.rx_pending)
                    except Exception as e:
                        if len(res["errors"]) < 20:
                            res["errors"].append(f"pending ch{ch}: {type(e).__name__} {e}")
                if polls % 4 == 0:
                    s = {"t": time.strftime("%H:%M:%S")}
                    for ch, name in ((0, "can0"), (1, "can1")):
                        with usb_lock:
                            cs = dev.get_can_status(ch)
                        s[name] = f"tec={cs.reg_te_counter} rec={cs.reg_re_counter}"
                    res["status_samples"].append(s)
                    log(f"progress: pend0={pend_max[0]} pend1={pend_max[1]} {s}")
                stop_ev.wait(30.0)

        th = threading.Thread(target=sampler, daemon=True)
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
                pend_max[ch] = max(pend_max[ch], st.rx_pending)
                dev.stop(ch)
            except Exception:
                pass
        ssh_run("pkill -x candump; sleep 1; echo k")

        tx1 = {c: car_tx_packets(c) for c in ("can0", "can1")}
        res["local_tx"] = {n: tx_stat[ch] for ch, n in ((0, "can0"), (1, "can1"))}
        res["remote_rx_candump"] = {n: out_int(ssh_run(f"cat /tmp/stress_rx_{n}.txt"))
                                    for n in ("can0", "can1")}
        res["car_tx_delta"] = {c: tx1[c] - tx0[c] for c in ("can0", "can1")}
        res["adapter_pend_max"] = {("can0", "can1")[ch]: pend_max[ch] for ch in (0, 1)}
        res["cangen_logs"] = ssh_run("cat /tmp/stress_tx_can0.log /tmp/stress_tx_can1.log; echo ---")
        res["remote_state"] = ssh_run("ip -details link show can0 | grep state; "
                                      "ip -details link show can1 | grep state; uptime -p", timeout=30)
        json.dump(res, open(RESULT, "w"), ensure_ascii=False, indent=1)
        log(f"RESULT candump(本机->车机)={res['remote_rx_candump']}")
        log(f"RESULT local_tx={res['local_tx']}")
        log(f"RESULT car_tx_delta(车机->本机实发)={res['car_tx_delta']} "
            f"pend_max(适配器FIFO旁证)={res['adapter_pend_max']}")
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
