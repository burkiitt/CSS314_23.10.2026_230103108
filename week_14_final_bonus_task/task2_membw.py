#!/usr/bin/env python3
"""Task 2 - memory-footprint weak scaling (shared L3 / DRAM contention).

Each worker owns a private array('Q') of M1 64-bit integers and performs 40
pseudo-random-stride read-modify-write sweeps over it (each sweep visits every
slot exactly once because gcd(stride, M1) = 1).  Total footprint = p * M1.
M1 is calibrated so T1(M1) ~ 150 s, which in practice puts the working set far
above per-core L2.

    python3 task2_membw.py --quick
    python3 task2_membw.py --commit       # real run (~25 min)

RAM needed ~ 8 * M1 * p bytes (typically a few hundred MB per worker).
"""
import argparse
import hashlib
import math
import time
from array import array

import common

SWEEPS = 40
MASK = (1 << 64) - 1
MUL = 6364136223846793005
INC = 1442695040888963407


def pick_stride(m, sweep, worker_id):
    s = (int(m * 0.6180339887498949) + 2 * 7919 * sweep + 2 * worker_id) | 1
    s %= m
    if s == 0:
        s = 1
    while math.gcd(s, m) != 1:
        s += 1
        if s >= m:
            s = 1
    return s


def membw_kernel(worker_id, m):
    t0 = time.perf_counter()
    buf = array("Q", bytes(8 * m))  # zero-filled, 8*m bytes
    t_alloc = time.perf_counter() - t0
    seed = common.worker_seed(worker_id) & MASK
    buf[0] = seed
    for s in range(SWEEPS):
        stride = pick_stride(m, s, worker_id)
        idx = (seed + s) % m
        add = (INC + s) & MASK
        for _ in range(m):
            buf[idx] = (buf[idx] * MUL + add) & MASK
            idx += stride
            if idx >= m:
                idx -= m
    return hashlib.sha256(buf).hexdigest(), t_alloc


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common.add_common_args(ap, default_target=150.0, default_trials=2)
    args = ap.parse_args()
    path, ps = common.prepare(args, "task2")

    def run_single(m):
        t0 = time.perf_counter()
        membw_kernel(0, m)
        return time.perf_counter() - t0

    if args.n1:
        m1 = args.n1
        common.log_cli_size("task2", path, "m1_elements", m1)
    else:
        m1 = common.calibrate("task2", path, run_single, start_n=1 << 18,
                              target_s=args.target_seconds, label="m1_elements")
    print(f"[task2] M1 = {m1} elements ({8 * m1 / 2**20:.0f} MiB) per worker\n", flush=True)

    def run_one(cfg):
        p = cfg["p"]

        def reduce_fn(workers):
            h = hashlib.sha256()
            for w in workers:
                h.update(w["result"][0].encode())
            return h.hexdigest(), {"elements_total": p * m1, "bytes_total": 8 * p * m1,
                                   "alloc_s_max": max(w["result"][1] for w in workers)}

        rec = common.run_pool_trial(p, membw_kernel, lambda w: (w, m1), reduce_fn)
        rec.update(m1_elements=m1, sweeps=SWEEPS, work_units=p * m1 * SWEEPS,
                   approx_traffic_GBps=p * SWEEPS * m1 * 16 / rec["t_parallel_s"] / 1e9,
                   peak_rss_max=max(w["ru_maxrss"] for w in rec["workers"]))
        return rec

    configs = [{"p": p, "trial": t, "group": "membw"} for p in ps for t in range(1, args.trials + 1)]
    common.run_experiment("task2", path, configs, run_one)
    if args.commit:
        common.git_commit(path, "Task 2: memory-bandwidth weak-scaling telemetry (logs/task2.jsonl)")


if __name__ == "__main__":
    main()
