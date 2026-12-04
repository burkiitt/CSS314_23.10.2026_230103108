#!/usr/bin/env python3
"""Task 1 - calibration + embarrassingly parallel Monte Carlo weak scaling.

Kernel: Monte Carlo path integral  E[exp(-1/2 * integral_0^1 W_t^2 dt)]  over
Brownian paths (32 steps, trapezoid rule).  The exact continuum value is
cosh(1)^(-1/2) ~ 0.8050, which is printed as a sanity reference.

Weak scaling: total paths N(p) = p * N1, N1 calibrated so T1(N1) is 180-210 s.
Each worker is seeded with sha256(nodename:login:worker_id).

    python3 task1_mc.py --quick          # ~2 min smoke test, nothing committed
    python3 task1_mc.py --commit         # the real run (~35-45 min)
"""
import argparse
import hashlib
import math
import random
import time

import common

STEPS_PER_PATH = 32
CHUNK = 4096
ANALYTIC = 1.0 / math.sqrt(math.cosh(1.0))


def mc_kernel(worker_id, seed, n_paths):
    rng = random.Random(seed)
    gauss = rng.gauss
    exp = math.exp
    dt = 1.0 / STEPS_PER_PATH
    sq = math.sqrt(dt)
    half_dt = 0.5 * dt
    sums, sqs = [], []
    done = 0
    while done < n_paths:
        m = min(CHUNK, n_paths - done)
        acc = acc2 = 0.0
        for _ in range(m):
            x = integ = 0.0
            for _ in range(STEPS_PER_PATH):
                y = x + sq * gauss(0.0, 1.0)
                integ += x * x + y * y
                x = y
            v = exp(-0.5 * half_dt * integ)
            acc += v
            acc2 += v * v
        sums.append(acc)
        sqs.append(acc2)
        done += m
    return math.fsum(sums), math.fsum(sqs), n_paths


def reduce_fn(workers):
    s = math.fsum(w["result"][0] for w in workers)
    s2 = math.fsum(w["result"][1] for w in workers)
    n = sum(w["result"][2] for w in workers)
    mean = s / n
    se = math.sqrt(max(s2 / n - mean * mean, 0.0) / n)
    digest = hashlib.sha256(
        f"{n}|{s.hex()}|{s2.hex()}|{mean.hex()}|{se.hex()}".encode()).hexdigest()
    return digest, {"n_paths": n, "estimate": mean, "stderr": se, "analytic_ref": ANALYTIC}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common.add_common_args(ap, default_target=195.0, default_trials=3)
    args = ap.parse_args()
    path, ps = common.prepare(args, "task1")

    def run_single(n):
        t0 = time.perf_counter()
        mc_kernel(0, common.worker_seed(0), n)
        return time.perf_counter() - t0

    if args.n1:
        n1 = args.n1
        common.log_cli_size("task1", path, "n1_paths", n1)
    else:
        n1 = common.calibrate("task1", path, run_single, start_n=20_000,
                              target_s=args.target_seconds, label="n1_paths")
    print(f"[task1] N1 = {n1} paths per worker\n", flush=True)

    def run_one(cfg):
        p = cfg["p"]
        rec = common.run_pool_trial(p, mc_kernel, lambda w: (w, common.worker_seed(w), n1), reduce_fn)
        rec.update(n1_paths=n1, work_units=p * n1)
        return rec

    configs = [{"p": p, "trial": t, "group": "mc"} for p in ps for t in range(1, args.trials + 1)]
    common.run_experiment("task1", path, configs, run_one)
    if args.commit:
        common.git_commit(path, "Task 1: Monte Carlo weak-scaling telemetry (logs/task1.jsonl)")


if __name__ == "__main__":
    main()
