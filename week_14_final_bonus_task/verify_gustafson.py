#!/usr/bin/env python3
"""verify_gustafson.py - audit the four JSONL logs and print the summary table.

    python3 verify_gustafson.py | tee RESULTS.txt

Hard checks (FAIL -> exit code 1):
  * all four logs exist, parse, and contain the expected number of trials
  * every trial carries the required telemetry fields
  * digests are deterministic across trials of the same (task, variant, p)
  * Task 4: Pool.map digest == SharedMemory digest for every p
  * log timestamps are chronological
  * cumulative recorded trial time >= 5700 s (95 min)
Soft checks (WARN): p = 1 time inside the calibration window, git commit trail.
"""
import argparse
import json
import os
import subprocess
import sys
from collections import defaultdict

import common

TASKS = ["task1", "task2", "task3", "task4"]
EXPECTED_PER_CELL = {"task1": 3, "task2": 2, "task3": 2, "task4": 1}   # trials per (variant, p)
EXPECTED_GROUPS = {"task1": ["mc"], "task2": ["membw"], "task3": ["serial"], "task4": ["ipc", "shm"]}
T1_WINDOW = {"task1": (180, 210), "task2": (135, 165), "task3": (135, 165), "task4": (144, 176)}
TOP_FIELDS = ["parent_pid", "worker_pids", "t_setup_s", "t_parallel_s", "t_reduce_s", "t_total_s",
              "digest", "work_units", "p", "group", "machine", "parent_ru_self",
              "wall_start_epoch", "wall_end_epoch"]
WORKER_FIELDS = ["pid", "ru_maxrss", "ru_nvcsw", "ru_nivcsw", "cpu_user_s", "cpu_sys_s"]

results = []  # (status, name, detail)


def check(status, name, detail=""):
    results.append((status, name, detail))


def load(log_dir):
    data = {}
    for t in TASKS:
        path = os.path.join(log_dir, f"{t}.jsonl")
        if not os.path.exists(path):
            check("FAIL", f"{t}: log file present", f"missing {path}")
            continue
        trials, cals = [], []
        with open(path) as f:
            for ln, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError as exc:
                    check("FAIL", f"{t}: JSON parse", f"line {ln}: {exc}")
                    continue
                (trials if rec.get("kind") == "trial" else cals).append(rec)
        data[t] = (trials, cals)
    return data


def audit(task, trials, cals, relaxed):
    # coverage
    cells = defaultdict(int)
    for r in trials:
        cells[(r["group"], r["p"])] += 1
    want = [(g, p) for g in EXPECTED_GROUPS[task] for p in (1, 2, 4, 8)]
    missing = [c for c in want if cells[c] == 0]
    short = [c for c in want if 0 < cells[c] < EXPECTED_PER_CELL[task]]
    if missing:
        check("FAIL", f"{task}: coverage of p in {{1,2,4,8}}", f"missing cells {missing}")
    elif short and not relaxed:
        check("FAIL", f"{task}: trials per cell", f"expected {EXPECTED_PER_CELL[task]}, short: {short}")
    else:
        check("PASS", f"{task}: coverage", f"{len(trials)} trials, all p in {{1,2,4,8}}")
    # telemetry fields
    bad = []
    for i, r in enumerate(trials):
        miss = [k for k in TOP_FIELDS if k not in r]
        for w in r.get("workers", []):
            miss += [f"worker.{k}" for k in WORKER_FIELDS if k not in w]
        if not r.get("workers"):
            miss.append("workers")
        if miss:
            bad.append((i, miss[:4]))
    check("FAIL" if bad else "PASS", f"{task}: telemetry fields", f"{len(bad)} incomplete records {bad[:2]}" if bad else "complete")
    # determinism across trials
    digests = defaultdict(set)
    for r in trials:
        digests[(r["group"], r["p"])].add(r["digest"])
    nondet = [k for k, v in digests.items() if len(v) > 1]
    check("FAIL" if nondet else "PASS", f"{task}: digest deterministic across trials", f"differs for {nondet}" if nondet else "identical")
    # chronology
    ts = [r["wall_start_epoch"] for r in trials]
    check("PASS" if ts == sorted(ts) else "FAIL", f"{task}: chronological timestamps")
    # p = 1 calibration window
    t1 = [r["t_total_s"] for r in trials if r["p"] == 1]
    if t1:
        lo, hi = T1_WINDOW[task]
        m = sum(t1) / len(t1)
        check("PASS" if lo <= m <= hi else "WARN", f"{task}: mean T1 in calibration window [{lo},{hi}] s", f"{m:.1f} s")


def git_trail():
    try:
        out = subprocess.run(["git", "log", "--format=%ct"], cwd=common.HERE, capture_output=True,
                             text=True, check=True).stdout.split()
    except (OSError, subprocess.CalledProcessError):
        check("WARN", "git commit trail", "git history not readable")
        return
    ts = sorted(int(x) for x in out)
    span = (ts[-1] - ts[0]) / 60 if ts else 0
    ok = len(ts) >= 6 and span >= 95
    check("PASS" if ok else "WARN", "git commit trail (>= 6 commits spanning >= 95 min)",
          f"{len(ts)} commits, span {span:.0f} min (RESULTS.txt is the last commit)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log-dir", default=common.LOG_DIR)
    ap.add_argument("--min-seconds", type=float, default=5700.0)
    ap.add_argument("--relaxed", action="store_true", help="do not require full trial counts")
    args = ap.parse_args()

    data = load(args.log_dir)
    all_trials = []
    for t, (trials, cals) in data.items():
        if not trials:
            check("FAIL", f"{t}: has trial records")
            continue
        audit(t, trials, cals, args.relaxed)
        all_trials += trials

    if "task4" in data:  # IPC vs SharedMemory digests
        by = {(r["p"], r["group"]): r["digest"] for r in data["task4"][0]}
        diff = [p for p in (1, 2, 4, 8) if (p, "ipc") in by and (p, "shm") in by and by[(p, "ipc")] != by[(p, "shm")]]
        have = [p for p in (1, 2, 4, 8) if (p, "ipc") in by and (p, "shm") in by]
        check("FAIL" if diff or not have else "PASS", "task4: IPC digest == SharedMemory digest",
              f"mismatch at p={diff}" if diff else f"match for p={have}")

    total = sum(r["t_total_s"] for r in all_trials)
    cal = sum(c.get("t_s", 0.0) for _, (_, cs) in data.items() for c in cs)
    check("PASS" if total >= args.min_seconds else "FAIL", f"cumulative trial time >= {args.min_seconds:.0f} s",
          f"{total:.0f} s ({total / 60:.1f} min) of timed trials (+{cal:.0f} s calibration, not counted)")
    git_trail()

    print("GUSTAFSON WEAK-SCALING LAB - VERIFICATION REPORT")
    print("=" * 52)
    if all_trials:
        m = all_trials[0]["machine"]
        print(f"host={m['nodename']}  logical_cpus={m['cpu_count']}  python={m['python']}  {m['platform']}")
    print()
    for t in TASKS:
        if t in data and data[t][0]:
            print(common.format_table(common.summarize_rows(data[t][0]), f"{t}"))
            print()
    print("CHECKS")
    for status, name, detail in results:
        print(f"  [{status}] {name}" + (f" -- {detail}" if detail else ""))
    fails = sum(1 for s, _, _ in results if s == "FAIL")
    warns = sum(1 for s, _, _ in results if s == "WARN")
    print(f"\nRESULT: {'FAIL' if fails else 'PASS'} ({fails} failed, {warns} warnings)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
