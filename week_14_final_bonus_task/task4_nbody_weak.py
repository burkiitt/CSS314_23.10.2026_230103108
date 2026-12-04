#!/usr/bin/env python3
"""Task 4 - iso-work N-body weak scaling, N(p) = round(sqrt(p) * N1).

All-pairs softened gravity costs O(N^2), so N grows as sqrt(p): every worker
evaluates N/p target particles against all N sources, i.e. ~N1^2 pair
interactions per step regardless of p.  25 timesteps, semi-implicit Euler.

Two state-exchange mechanisms are compared, per p in {1, 2, 4, 8}:
  ipc : multiprocessing.Pool.map, full coordinate arrays pickled to every
        worker at every timestep; parent integrates.
  shm : multiprocessing.shared_memory.SharedMemory blocks + Barrier(p); each
        worker reads the full state from shared memory, integrates its own
        slice and writes it back (double-buffered, one barrier per step).
Both variants run the identical floating-point operations, so their final
SHA-256 digests must match.

    python3 task4_nbody_weak.py --quick
    python3 task4_nbody_weak.py --commit     # real run (~25-30 min)
"""
import argparse
import hashlib
import math
import multiprocessing as mp
import os
import pickle
import random
import resource
import time
from array import array
from multiprocessing import shared_memory

import common

STEPS = 25
DT = 0.01
EPS2 = 1e-3


# ---------------------------- shared numerical kernel ---------------------
def init_state(n):
    rng = random.Random(7919)
    pos = array("d", (rng.random() for _ in range(3 * n)))                   # [x..., y..., z...]
    vel = array("d", (0.05 * (rng.random() - 0.5) for _ in range(3 * n)))    # interleaved
    ms = array("d", [1.0 / n]) * n
    return pos, vel, ms


def bounds(n, p):
    return [(r * n // p, (r + 1) * n // p) for r in range(p)]


def accel_flat(pos, ms, n, lo, hi):
    """Accelerations (interleaved ax, ay, az) for particles lo..hi-1 against all n."""
    sqrt = math.sqrt
    pts = list(zip(pos[0:n], pos[n:2 * n], pos[2 * n:3 * n], ms))
    out = array("d")
    for i in range(lo, hi):
        xi, yi, zi = pos[i], pos[n + i], pos[2 * n + i]
        ax = ay = az = 0.0
        for xj, yj, zj, mj in pts:
            dx = xj - xi
            dy = yj - yi
            dz = zj - zi
            r2 = dx * dx + dy * dy + dz * dz + EPS2
            f = mj / (r2 * sqrt(r2))
            ax += dx * f
            ay += dy * f
            az += dz * f
        out.append(ax)
        out.append(ay)
        out.append(az)
    return out


def integrate_slice(pos, vel, acc, n, lo, hi):
    """Update vel (slice-local, in place); return new x/y/z arrays for lo..hi-1."""
    px, py, pz = array("d"), array("d"), array("d")
    for k in range(hi - lo):
        i = lo + k
        b = 3 * k
        vx = vel[b] + acc[b] * DT
        vy = vel[b + 1] + acc[b + 1] * DT
        vz = vel[b + 2] + acc[b + 2] * DT
        vel[b], vel[b + 1], vel[b + 2] = vx, vy, vz
        px.append(pos[i] + vx * DT)
        py.append(pos[n + i] + vy * DT)
        pz.append(pos[2 * n + i] + vz * DT)
    return px, py, pz


def serial_run(n):
    """Single-process reference timing used for calibration (no IPC)."""
    t0 = time.perf_counter()
    pos, vel, ms = init_state(n)
    ml = ms.tolist()
    for _ in range(STEPS):
        pl = pos.tolist()
        acc = accel_flat(pl, ml, n, 0, n)
        px, py, pz = integrate_slice(pl, vel, acc, n, 0, n)
        pos = px + py + pz
    return time.perf_counter() - t0


# ---------------------------- variant (a): Pool.map -----------------------
def ipc_task(args):
    lo, hi, pos, ms = args
    t0 = time.perf_counter_ns()
    acc = accel_flat(pos.tolist(), ms.tolist(), len(ms), lo, hi)
    return acc, os.getpid(), time.perf_counter_ns() - t0, common.ru_snapshot()


def run_ipc(p, n):
    wall_start = time.time()
    t_a = time.perf_counter_ns()
    pool = mp.get_context().Pool(p)
    try:
        warm_pids = sorted(set(pool.map(common.warmup, [None] * p, chunksize=1)))
        pos, vel, ms = init_state(n)
        parts = bounds(n, p)
        ipc_bytes = p * len(pickle.dumps((0, n, pos, ms), protocol=pickle.HIGHEST_PROTOCOL))
        t_b = time.perf_counter_ns()
        stats, step_s = {}, []
        for _ in range(STEPS):
            ts = time.perf_counter_ns()
            res = pool.map(ipc_task, [(lo, hi, pos, ms) for lo, hi in parts], chunksize=1)
            acc = array("d")
            for a, pid, comp_ns, ru in res:
                acc.extend(a)
                s = stats.setdefault(pid, {"compute_ns": 0})
                s["compute_ns"] += comp_ns
                s["ru"] = ru
            px, py, pz = integrate_slice(pos, vel, acc, n, 0, n)
            pos = px + py + pz
            step_s.append((time.perf_counter_ns() - ts) / 1e9)
        t_c = time.perf_counter_ns()
        h = hashlib.sha256()
        h.update(pos)
        h.update(vel)
        digest = h.hexdigest()
        t_d = time.perf_counter_ns()
    finally:
        pool.close()
        pool.join()
    workers = [{"pid": pid, "compute_s": s["compute_ns"] / 1e9,
                "cpu_user_s": s["ru"]["utime"], "cpu_sys_s": s["ru"]["stime"],
                "ru_maxrss": s["ru"]["maxrss"], "ru_nvcsw": s["ru"]["nvcsw"],
                "ru_nivcsw": s["ru"]["nivcsw"], "note": "rusage is cumulative since pool start"}
               for pid, s in sorted(stats.items())]
    return {
        "parent_pid": os.getpid(), "warmup_pids": warm_pids, "worker_pids": [w["pid"] for w in workers],
        "t_setup_s": (t_b - t_a) / 1e9, "t_parallel_s": (t_c - t_b) / 1e9, "t_reduce_s": (t_d - t_c) / 1e9,
        "workers": workers, "digest": digest, "step_times_s": step_s,
        "summary": {"mechanism": "Pool.map pickled arrays", "ipc_bytes_sent_per_step": ipc_bytes},
        "parent_ru_self": common.ru_snapshot(), "parent_ru_children": common.ru_snapshot(resource.RUSAGE_CHILDREN),
        "wall_start_epoch": wall_start, "wall_end_epoch": time.time(),
    }


# ---------------------------- variant (b): SharedMemory -------------------
def shm_worker(rank, p, n, names, barrier, ready, out_q):
    shms = [shared_memory.SharedMemory(name=nm) for nm in names]
    pos_shm, vel_shm, m_shm = (shms[0], shms[1]), shms[2], shms[3]
    lo, hi = bounds(n, p)[rank]
    pbytes = 24 * n
    ms = array("d")
    ms.frombytes(m_shm.buf[:8 * n])
    ml = ms.tolist()
    vel = array("d")
    vel.frombytes(vel_shm.buf[24 * lo:24 * hi])
    ready.wait(timeout=300)
    r0, t0 = common.ru_snapshot(), time.perf_counter_ns()
    t_read = t_comp = t_write = t_bar = 0
    cur = 0
    for _ in range(STEPS):
        a = time.perf_counter_ns()
        pos = array("d")
        pos.frombytes(pos_shm[cur].buf[:pbytes])
        pl = pos.tolist()
        b = time.perf_counter_ns()
        acc = accel_flat(pl, ml, n, lo, hi)
        px, py, pz = integrate_slice(pl, vel, acc, n, lo, hi)
        c = time.perf_counter_ns()
        nb = pos_shm[1 - cur].buf
        nb[8 * lo:8 * hi] = px.tobytes()
        nb[8 * (n + lo):8 * (n + hi)] = py.tobytes()
        nb[8 * (2 * n + lo):8 * (2 * n + hi)] = pz.tobytes()
        d = time.perf_counter_ns()
        barrier.wait()
        e = time.perf_counter_ns()
        t_read += b - a
        t_comp += c - b
        t_write += d - c
        t_bar += e - d
        cur = 1 - cur
    vel_shm.buf[24 * lo:24 * hi] = vel.tobytes()
    t1, r1 = time.perf_counter_ns(), common.ru_snapshot()
    out_q.put({"rank": rank, "pid": os.getpid(), "wall_s": (t1 - t0) / 1e9,
               "read_s": t_read / 1e9, "compute_s": t_comp / 1e9, "write_s": t_write / 1e9,
               "barrier_wait_s": t_bar / 1e9,
               "cpu_user_s": r1["utime"] - r0["utime"], "cpu_sys_s": r1["stime"] - r0["stime"],
               "ru_maxrss": r1["maxrss"], "ru_nvcsw": r1["nvcsw"] - r0["nvcsw"],
               "ru_nivcsw": r1["nivcsw"] - r0["nivcsw"]})
    for s in shms:
        s.close()


def run_shm(p, n):
    ctx = mp.get_context()
    wall_start = time.time()
    t_a = time.perf_counter_ns()
    sizes = [24 * n, 24 * n, 24 * n, 8 * n]  # posA, posB, vel, mass
    shms = [shared_memory.SharedMemory(create=True, size=s) for s in sizes]
    procs = []
    try:
        pos, vel, ms = init_state(n)
        shms[0].buf[:sizes[0]] = pos.tobytes()
        shms[2].buf[:sizes[2]] = vel.tobytes()
        shms[3].buf[:sizes[3]] = ms.tobytes()
        barrier, ready, out_q = ctx.Barrier(p), ctx.Barrier(p + 1), ctx.Queue()
        names = [s.name for s in shms]
        procs = [ctx.Process(target=shm_worker, args=(r, p, n, names, barrier, ready, out_q))
                 for r in range(p)]
        for pr in procs:
            pr.start()
        ready.wait(timeout=300)
        t_b = time.perf_counter_ns()
        workers = sorted((out_q.get() for _ in range(p)), key=lambda w: w["rank"])
        t_c = time.perf_counter_ns()
        final = STEPS % 2
        h = hashlib.sha256()
        h.update(bytes(shms[final].buf[:sizes[0]]))
        h.update(bytes(shms[2].buf[:sizes[2]]))
        digest = h.hexdigest()
        t_d = time.perf_counter_ns()
        for pr in procs:
            pr.join()
    finally:
        for pr in procs:
            if pr.is_alive():
                pr.terminate()
        for s in shms:
            s.close()
            s.unlink()
    return {
        "parent_pid": os.getpid(), "worker_pids": [w["pid"] for w in workers],
        "t_setup_s": (t_b - t_a) / 1e9, "t_parallel_s": (t_c - t_b) / 1e9, "t_reduce_s": (t_d - t_c) / 1e9,
        "workers": workers, "digest": digest,
        "summary": {"mechanism": "SharedMemory + Barrier(p), double-buffered", "ipc_bytes_sent_per_step": 0},
        "parent_ru_self": common.ru_snapshot(), "parent_ru_children": common.ru_snapshot(resource.RUSAGE_CHILDREN),
        "wall_start_epoch": wall_start, "wall_end_epoch": time.time(),
    }


# ---------------------------- driver --------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common.add_common_args(ap, default_target=160.0, default_trials=1)
    args = ap.parse_args()
    path, ps = common.prepare(args, "task4")

    if args.n1:
        n1 = args.n1
        common.log_cli_size("task4", path, "n1_particles", n1)
    else:
        n1 = common.calibrate("task4", path, serial_run, start_n=200, target_s=args.target_seconds,
                              exponent=2.0, label="n1_particles")
    print(f"[task4] N1 = {n1} particles, {STEPS} steps\n", flush=True)

    def run_one(cfg):
        p = cfg["p"]
        n = int(round(math.sqrt(p) * n1))
        rec = run_ipc(p, n) if cfg["group"] == "ipc" else run_shm(p, n)
        rec.update(n1_particles=n1, n_particles=n, steps=STEPS, work_units=n * n * STEPS)
        return rec

    configs = [{"p": p, "trial": t, "group": g} for p in ps for g in ("ipc", "shm")
               for t in range(1, args.trials + 1)]
    done = common.run_experiment("task4", path, configs, run_one)

    by = {(r["p"], r["group"]): r["digest"] for r in done}
    ok = all(by[(p, "ipc")] == by[(p, "shm")] for p in ps if (p, "ipc") in by and (p, "shm") in by)
    print(f"[task4] ipc vs shm digests identical for all p: {'YES' if ok else 'NO  <-- investigate'}")
    if args.commit:
        common.git_commit(path, "Task 4: N-body IPC vs SharedMemory weak-scaling telemetry (logs/task4.jsonl)")


if __name__ == "__main__":
    main()
