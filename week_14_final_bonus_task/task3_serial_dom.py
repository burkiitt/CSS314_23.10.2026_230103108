#!/usr/bin/env python3
"""Task 3 - parallel extraction + centralized serial merge (expanding alpha_p).

Worker w hashes K1 counters with SHA-256 and keeps a candidate only when the low
KEEP_BITS bits of the digest are zero (local filter).  A candidate is the packed
integer (40-bit collision key << 8) | worker_id, so p * L1 candidates reach the
parent.  The parent then runs ONE single-threaded pass:
    1. global deterministic sort,
    2. de-duplication of keys,
    3. cross-correlation: keys seen by >= 2 different workers.
That pass is Treduce; alpha_p = (Tsetup + Treduce) / Tp.

K1 is calibrated so the whole p = 1 pipeline takes ~150 s.

    python3 task3_serial_dom.py --quick
    python3 task3_serial_dom.py --commit               # real run (~25 min)

The filter rate is chosen automatically from K1 so each worker returns roughly
0.5-1 million candidates (p = 8 -> 4-8M candidates in the parent, ~0.5 GB peak).
Override with --keep-bits N (keep 1 in 2**N; smaller N = more candidates, a
heavier serial merge and more RAM).
"""
import argparse
import hashlib
import math
import time
from array import array

import common

KEY_BITS = 40
TARGET_CANDIDATES = 1_000_000  # per worker, upper bound used by the auto filter


def auto_keep_bits(attempts):
    return min(24, max(1, math.ceil(math.log2(max(attempts, 2) / TARGET_CANDIDATES))))


def collide_kernel(worker_id, seed, attempts, keep_bits):
    prefix = seed.to_bytes(32, "big")
    sha = hashlib.sha256
    mask = (1 << keep_bits) - 1
    key_mask = (1 << KEY_BITS) - 1
    out = array("Q")
    add = out.append
    from_bytes = int.from_bytes
    for c in range(attempts):
        v = from_bytes(sha(prefix + c.to_bytes(8, "little")).digest()[:8], "little")
        if (v & mask) == 0:  # local filter on the low bits
            add((((v >> 24) & key_mask) << 8) | worker_id)  # key from independent high bits
    return out


def reduce_fn(workers):
    t0 = time.perf_counter()
    allv = array("Q")
    for w in workers:
        allv.extend(w["result"])
    n_cand = len(allv)
    merged = sorted(allv)  # deterministic global sort: (key, worker_id)
    t1 = time.perf_counter()
    uniq = array("Q")
    dup = cross = 0
    prev = -1
    first_w = -1
    counted = False
    for e in merged:
        key = e >> 8
        if key != prev:
            uniq.append(key)
            prev = key
            first_w = e & 255
            counted = False
        else:
            dup += 1
            if not counted and (e & 255) != first_w:
                cross += 1
                counted = True
    t2 = time.perf_counter()
    h = hashlib.sha256()
    h.update(uniq)
    h.update(f"{n_cand}:{len(uniq)}:{dup}:{cross}".encode())
    return h.hexdigest(), {"candidates": n_cand, "unique_keys": len(uniq), "duplicate_entries": dup,
                           "cross_worker_collisions": cross,
                           "t_sort_s": t1 - t0, "t_dedup_corr_s": t2 - t1}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common.add_common_args(ap, default_target=150.0, default_trials=2)
    ap.add_argument("--keep-bits", type=int, default=None,
                    help="keep 1 in 2**KEEP_BITS hashes (default: chosen automatically from K1)")
    args = ap.parse_args()
    if args.keep_bits is not None and not 1 <= args.keep_bits <= 24:
        raise SystemExit("--keep-bits must be in 1..24")
    path, ps = common.prepare(args, "task3")

    def run_single(n):
        t0 = time.perf_counter()
        arr = collide_kernel(0, common.worker_seed(0), n, args.keep_bits or auto_keep_bits(n))
        reduce_fn([{"result": arr}])
        return time.perf_counter() - t0

    if args.n1:
        k1 = args.n1
        common.log_cli_size("task3", path, "k1_attempts", k1)
    else:
        k1 = common.calibrate("task3", path, run_single, start_n=200_000,
                              target_s=args.target_seconds, label="k1_attempts")
    kb = args.keep_bits or auto_keep_bits(k1)
    print(f"[task3] K1 = {k1} hash attempts per worker, keep 1/{2 ** kb}\n", flush=True)

    def run_one(cfg):
        p = cfg["p"]
        rec = common.run_pool_trial(p, collide_kernel,
                                    lambda w: (w, common.worker_seed(w), k1, kb), reduce_fn)
        rec.update(k1_attempts=k1, keep_bits=kb, work_units=p * k1)
        return rec

    configs = [{"p": p, "trial": t, "group": "serial"} for p in ps for t in range(1, args.trials + 1)]
    common.run_experiment("task3", path, configs, run_one)
    if args.commit:
        common.git_commit(path, "Task 3: serial-aggregation weak-scaling telemetry (logs/task3.jsonl)")


if __name__ == "__main__":
    main()
