#!/usr/bin/env python3
"""Certify the CAX11 with an SSH-accessible Linux generator (issue #82).

Both hosts must contain a release build from the same merged master commit. Pass a
private JSON file with commit, key, known_hosts, server_ssh, bot_ssh, server_addr,
server_checkout and bot_checkout. Run 'freeze' once, then 'run'. Evidence and the
run journal live in loadtest-runs/cax11-europe. A result interrupted after reserving
its slot is never silently repeated.
"""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import shlex
import subprocess as sp
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
import climb
import linux_swarm

an = climb.an
ROOT = climb.ROOT
HERE = climb.HERE
BASE = ROOT / "loadtest-runs/cax11-europe"
HARNESS = [*climb.HARNESS_FILES, Path(__file__), HERE / "linux_swarm.py"]
LEVER = {"udp_receive_buffer_bytes": 2097152}
SMOKE_SECONDS = 20
CONFIRM_TICKS = 9000
# Collect 5 s of padding beyond the 9000-Tick interval so shutdown cannot clip it.
CONFIRM_SECONDS = 305
RETRIES = 2
q = shlex.quote


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


def read_json(path):
    return json.loads(path.read_text())


def generator_evidence(data, expected_workers):
    samples = data["samples"]
    peaks = {name: max(sample[name] for sample in samples if name in sample)
             for name in sorted({name for sample in samples for name in sample})}
    udp = {name: data["udp_after"][name] - data["udp_before"][name]
           for name in linux_swarm.COUNTERS}
    valid = len(peaks) == expected_workers and max(peaks.values(), default=100) < 85 and not any(udp.values())
    return {"valid": valid, "worker_peak_pct": peaks, "udp_delta": udp}


def stall_evidence(rows):
    """Count the available band and bound the narrower historical band."""
    totals = {"over_50_to_100_ms": 0, "over_100_ms": 0, "65_to_79_ms_min": 0, "65_to_79_ms_max": 0}
    previous_buckets, previous_max = [0] * 10, 0
    for row in rows:
        phase = row.get("loop_phases", {}).get("service_and_route")
        if phase is None:
            continue
        buckets, maximum = phase["buckets"], phase["max_ns"]
        broad = buckets[8] - previous_buckets[8]
        totals["over_50_to_100_ms"] += broad
        totals["over_100_ms"] += buckets[9] - previous_buckets[9]
        low, high = 65_000_000, 79_000_000
        if low <= maximum <= high and maximum > previous_max:
            totals["65_to_79_ms_min"] += 1
        if maximum >= low:
            # A newly observed maximum above the band accounts for one broad sample.
            totals["65_to_79_ms_max"] += broad - int(high < maximum <= 100_000_000 and maximum > previous_max)
        previous_buckets, previous_max = buckets, maximum
    return totals | {"max_ms": previous_max / 1e6}


def confirmation_evidence(ticks, bots):
    runs = an.full_population_runs(ticks, bots)
    for start, end in runs:
        if end - start < CONFIRM_TICKS or ticks[end - 1]["mono_ns"] - ticks[start]["mono_ns"] < 300_000_000_000:
            continue
        window = ticks[start:end]
        elapsed = (window[-1]["mono_ns"] - window[0]["mono_ns"]) / 1e9
        over_pct = 100 * sum(row["work_ns"] > an.TICK_BUDGET_MS * 1e6 for row in window) / len(window)
        return {"ticks": len(window), "elapsed_s": elapsed, "ticks_over_pct": over_pct, "pass": over_pct < 1}
    return {"ticks": max((end - start for start, end in runs), default=0), "pass": False}


class Campaign:
    def __init__(self, config, base=BASE):
        self.conf = config
        self.base = base

    def ssh(self, role, command, *, timeout=30, data=None):
        host = self.conf[f"{role}_ssh"]
        argv = ["ssh", "-i", self.conf["key"], "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                "-o", "ConnectTimeout=12", "-o", "StrictHostKeyChecking=yes", "-o",
                f"UserKnownHostsFile={self.conf['known_hosts']}", "-o", "ControlMaster=auto", "-o",
                "ControlPath=/tmp/omega-cert-%C", "-o", "ControlPersist=2h", host, command]
        return sp.run(argv, input=data, stdout=sp.PIPE, check=True, timeout=timeout).stdout

    def binary(self, role):
        binary = "omega-server" if role == "server" else "omega-load-test"
        return f"{self.conf[f'{role}_checkout']}/rust/target/release/{binary}"

    def identity(self):
        return {"commit": self.conf["commit"], "config": self.conf,
                "harness": {str(path.relative_to(ROOT)): climb.sha256(path) for path in HARNESS},
                "threads": int(self.ssh("bot", "nproc")),
                "sha256": {role: self.ssh(role, f"sha256sum {q(self.binary(role))}").decode().split()[0]
                           for role in ("server", "bot")}}

    def upload(self, role, target, contents):
        self.ssh(role, f"cat > {q(target)}", data=contents)

    def collect(self, role, source, target):
        data = self.ssh(role, f"tar -C {q(source)} -cf - .", timeout=90)
        sp.run(["tar", "-xf", "-", "-C", str(target)], input=data, check=True)

    def trial(self, name, bots, duration, frozen, smoke_rtt):
        trial = self.base / name
        trial.mkdir()
        rdir = self.conf["server_checkout"] + "/cert-evidence/" + name
        bdir = self.conf["bot_checkout"] + "/cert-evidence/" + name
        blob = climb.arm_config(LEVER)
        digest = hashlib.sha256(blob).hexdigest()
        (trial / "config.json").write_bytes(blob)
        write_json(trial / "config-diff.json", climb.config_diff(blob))
        write_json(trial / "identity.json", frozen)
        self.ssh("server", f"set -eu; test -z \"$(ss -H -lun 'sport = :8081')\"; "
                 f"test \"$(sysctl -n net.core.rmem_max)\" -ge {LEVER['udp_receive_buffer_bytes']}; "
                 f"mkdir -p {q(rdir + '/server')}")
        self.ssh("bot", f"mkdir -p {q(bdir + '/bots')}")
        self.upload("server", rdir + "/config.json", blob)
        self.upload("server", rdir + "/sample_host.py", (ROOT / "scripts/quick_stress/sample_host.py").read_bytes())
        self.upload("bot", bdir + "/linux_swarm.py", (HERE / "linux_swarm.py").read_bytes())

        guard = duration + 95
        checksums = f"{frozen['sha256']['server']}  {self.binary('server')}\n{digest}  {rdir}/config.json\n"
        launch = rf"""set -eu
cd {q(self.conf['server_checkout'])}
printf %s {q(checksums)} | sha256sum -c
nohup timeout -s INT -k 5 {guard + 20} env OMEGA_MEASURE_DIR={q(rdir)}/server OMEGA_MEASURE_WINDOW_EVIDENCE=1 RUST_LOG=info \
  {q(self.binary('server'))} --config {q(rdir)}/config.json --allow-unsigned-tickets > {q(rdir)}/server.log 2>&1 </dev/null &
echo $! > {q(rdir)}/guard.pid
for i in $(seq 1 50); do
  grep -q 'listening on udp' {q(rdir)}/server.log && break
  sleep 0.2
done
sed -E 's/\x1b\[[0-9;]*m//g' {q(rdir)}/server.log | grep -Eq 'effective_receive_bytes={2 * LEVER['udp_receive_buffer_bytes']}([^0-9]|$)'
child=$(pgrep -P "$(cat {q(rdir)}/guard.pid)" -x omega-server)
printf 'server=%s\n' "$child" > {q(rdir)}/pids.txt
nohup timeout {guard + 25} python3 {q(rdir)}/sample_host.py --out {q(rdir)}/host.ndjson \
  --pids {q(rdir)}/pids.txt --udp-port 8081 > {q(rdir)}/sampler.log 2>&1 </dev/null &
echo $! > {q(rdir)}/sampler.pid
sleep 2
"""
        stop = f"""cd {q(rdir)}
if test -f guard.pid && grep -aqF {q(rdir + '/config.json')} "/proc/$(cat guard.pid)/cmdline"; then
  kill -INT "$(cat guard.pid)"
  for i in $(seq 1 40); do
    test -z "$(ss -H -lun 'sport = :8081')" && break
    sleep 0.2
  done
fi
if test -f sampler.pid && grep -aqF {q(rdir + '/sample_host.py')} "/proc/$(cat sampler.pid)/cmdline"; then
  kill -TERM "$(cat sampler.pid)"
fi
test -z "$(ss -H -lun 'sport = :8081')"
"""
        (trial / "generator").mkdir()
        bot_hash = f"{frozen['sha256']['bot']}  {self.binary('bot')}"
        argv = [str(guard), self.binary("bot"), "--scenario", "quick", "--bots", str(bots),
                "--threads", str(frozen["threads"]), "--seed", "1", "--stagger", "100",
                "--duration", str(duration), "--server", self.conf["server_addr"], "-o", "bots/report.json"]
        try:
            self.ssh("server", launch)
            self.ssh("bot", f"set -eu; cd {q(bdir)}; echo {q(bot_hash)} | sha256sum -c; "
                     f"ulimit -n 4096; python3 linux_swarm.py {shlex.join(argv)}", timeout=guard + 15)
        finally:
            errors = climb.run_cleanup([
                ("stop server", lambda: self.ssh("server", stop)),
                ("collect server", lambda: self.collect("server", rdir, trial)),
                ("collect generator", lambda: self.collect("bot", bdir, trial / "generator")),
            ])
            if errors:
                write_json(trial / "cleanup-errors.json", errors)
        if errors:
            raise RuntimeError("; ".join(errors))

        (trial / "generator/bots").rename(trial / "bots")
        data = read_json(trial / "generator/generator.json")
        if data["exit"] not in (0, 1, 2):
            raise RuntimeError(f"generator exited {data['exit']}")
        summary = an.analyze(trial, bots, smoke_rtt)
        report = read_json(trial / "bots/report.json")
        if not report.get("aggregated"):
            raise RuntimeError("missing bot report")
        final = read_json(trial / "server/final.json")
        if final["tick_rows"] != summary["ticks_total"] or summary["drops"] is None:
            raise RuntimeError("incomplete server evidence")
        summary["generator"] = generator_evidence(data, min(frozen["threads"], bots))
        summary["bot_exit"] = data["exit"]
        summary["connect_timeouts"] = sum(
            bot.get("last_error") == "connect timeout" for bot in report["per_bot"])
        summary["stalls"] = stall_evidence(an.qs.load_ndjson(str(trial / "server/server.ndjson")))
        if duration == CONFIRM_SECONDS:
            summary["confirmation"] = confirmation_evidence(an.read_ticks(trial / "server/ticks.csv"), bots)
        write_json(trial / "summary.json", summary)
        return summary

    def run(self, frozen):
        if frozen != self.identity():
            raise SystemExit("Host, binary or harness identity differs from the freeze")
        address = self.conf["server_addr"].rsplit(":", 1)[0]
        ping = self.ssh("bot", f"ping -c 10 -i 0.2 {q(address)}")
        (self.base / "idle-ping.txt").write_bytes(ping)
        smoke_path = self.base / "smoke/summary.json"
        smoke = read_json(smoke_path) if smoke_path.exists() else self.trial("smoke", 3, SMOKE_SECONDS, frozen, None)
        smoke_rtt = smoke["bots_report"]["latency_p95_ms"]
        if (not smoke["generator"]["valid"] or smoke["bots_report"]["connected_bots"] != 3
                or smoke["error_count"] or smoke_rtt is None):
            raise SystemExit("Three-bot smoke failed; no scored runs started")
        print(f"Three-bot smoke passed, ENet RTT p95 {smoke_rtt} ms", flush=True)

        journal = self.base / "budget.ndjson"
        records = [json.loads(line) for line in journal.read_text().splitlines()] if journal.exists() else []

        def score(slot, bots, seconds):
            previous = [r for r in records if r["slot"] == slot]
            while True:
                if previous:
                    record = previous[-1]
                    path = self.base / record["attempt"]
                    summary_path, reason = path / "summary.json", path / "invalid.json"
                    if summary_path.exists():
                        summary = read_json(summary_path)
                        if summary["generator"]["valid"]:
                            passed = all(summary["gates"].values()) and summary.get("confirmation", {}).get("pass", True)
                            return passed
                    if not reason.exists():
                        raise SystemExit(f"Attempt {path} has no classified result; inspect evidence before resuming")
                    if sum(r["retry"] for r in records) >= RETRIES:
                        raise SystemExit(f"Infrastructure rerun budget exhausted at {slot}")
                    print(f"Infrastructure rerun for {slot}: {reason.read_text().strip()}", flush=True)
                name = slot if not previous else f"{slot}-retry{len(previous)}"
                record = {"slot": slot, "attempt": name, "retry": bool(previous),
                          "at": dt.datetime.now(dt.timezone.utc).isoformat()}
                with journal.open("a") as f:
                    f.write(json.dumps(record) + "\n")
                    f.flush()
                previous.append(record)
                records.append(record)
                print(f"Starting {name}: {bots} bots for {seconds} s", flush=True)
                summary = self.trial(name, bots, seconds, frozen, smoke_rtt)
                print(f"{name}: {summary['gates_passed']}/6 gates, generator valid={summary['generator']['valid']}",
                      flush=True)
                if not summary["generator"]["valid"]:
                    write_json(self.base / name / "invalid.json", summary["generator"])
                time.sleep(12)

        passes = {}
        for bots in (200, 225):
            passes[bots] = sum(score(f"{bots}-{i}", bots, 70) for i in range(1, 6))
        highest = max((bots for bots, wins in passes.items() if wins == 5), default=None)
        confirmations = (sum(score(f"{highest}-confirm-{i}", highest, CONFIRM_SECONDS)
                             for i in range(1, 4)) if highest else 0)
        result = {"passes": passes, "highest": highest, "confirmations_passed": confirmations}
        write_json(self.base / "campaign.json", result)
        print(json.dumps(result), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("freeze", "run"))
    parser.add_argument("settings", type=Path)
    args = parser.parse_args()
    BASE.mkdir(parents=True, exist_ok=True)
    campaign = Campaign(read_json(args.settings))
    pin = BASE / "frozen.json"
    with (BASE / "campaign.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.command == "freeze":
            identity = campaign.identity()
            if identity["threads"] < 4:
                raise SystemExit("A generator with at least four vCPUs is required")
            with pin.open("x") as f:
                json.dump(identity, f, indent=2)
        else:
            campaign.run(read_json(pin))


if __name__ == "__main__":
    main()
