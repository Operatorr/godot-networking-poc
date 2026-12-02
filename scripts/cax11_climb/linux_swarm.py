#!/usr/bin/env python3
"""Run a bounded swarm and sample per-worker Linux CPU and host UDP counters."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

COUNTERS = ("InErrors", "RcvbufErrors", "SndbufErrors")


def udp():
    lines = [line.split()[1:] for line in Path("/proc/net/snmp").read_text().splitlines()
             if line.startswith("Udp:")]
    values = dict(zip(*lines))
    return {name: int(values[name]) for name in COUNTERS}


def workers(pid):
    result = {}
    for task in Path(f"/proc/{pid}/task").glob("*/stat"):
        try:
            comm, stat = task.read_text().rsplit(") ", 1)
        except (ProcessLookupError, FileNotFoundError):
            continue
        name = comm.split("(", 1)[1]
        if name.startswith("swarm-"):
            fields = stat.split()
            result[name] = int(fields[11]) + int(fields[12])
    return result


def main():
    limit, binary, *args = sys.argv[1:]
    before = udp()
    samples = []
    with open("bots.log", "w") as log, subprocess.Popen(
        ["timeout", "-s", "INT", "-k", "5", limit, binary, *args],
        stdout=log, stderr=subprocess.STDOUT,
    ) as guard:
        # timeout is the direct parent. Track its child by PID and use /proc task CPU
        # deltas, not ps's lifetime-average %CPU.
        children = Path(f"/proc/{guard.pid}/task/{guard.pid}/children")
        bot_pid = None
        previous = {}
        previous_at = time.monotonic()
        clock_hz = os.sysconf("SC_CLK_TCK")
        while guard.poll() is None:
            try:
                if bot_pid is None:
                    pids = children.read_text().split()
                    if pids:
                        bot_pid = int(pids[0])
            except (ProcessLookupError, FileNotFoundError):
                pass
            if bot_pid is not None:
                observed = workers(bot_pid)
                at = time.monotonic()
                samples.append({name: 100 * (ticks - previous[name]) / (at - previous_at) / clock_hz
                                for name, ticks in observed.items() if name in previous})
                previous, previous_at = observed, at
            time.sleep(1)
    Path("generator.json").write_text(json.dumps({
        "exit": guard.returncode, "samples": samples, "udp_before": before, "udp_after": udp(),
    }))


if __name__ == "__main__":
    main()
