"""common.py - shared telemetry + harness helpers for the Gustafson weak-scaling lab.

Python standard library only.  Works on Linux / macOS (needs `resource` and
`os.uname`).  On Windows use WSL.
"""
import getpass
import hashlib
import json
import os
import platform
import resource
import subprocess
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")


# --------------------------------------------------------------------------
# Machine identity / hardware binding
# --------------------------------------------------------------------------
def machine_identity():
    node = os.uname().nodename
    try:
        login = os.getlogin()
    except OSError:  # no controlling tty (containers, cron, some IDEs)
        login = getpass.getuser()
    return node, login


def worker_seed(worker_id):
    """sha256(nodename:login:worker_id) as a big int (assignment formula)."""
    node, login = machine_identity()
    digest = hashlib.sha256(f"{node}:{login}:{worker_id}".encode()).hexdigest()
    return int(digest, 16)


def machine_info():
    return {
        "nodename": os.uname().nodename,
        "cpu_count": os.cpu_count(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "python": sys.version.split()[0],
        "ru_maxrss_unit": "bytes" if sys.platform == "darwin" else "KiB",
    }


# --------------------------------------------------------------------------
# Kernel telemetry
# --------------------------------------------------------------------------
def ru_snapshot(who=resource.RUSAGE_SELF):
    r = resource.getrusage(who)
    return {"utime": r.ru_utime, "stime": r.ru_stime, "maxrss": r.ru_maxrss,
            "nvcsw": r.ru_nvcsw, "nivcsw": r.ru_nivcsw}


def timed_call(fn, args=()):
    """Run fn(*args) inside a worker and wrap it with PID / clock / rusage data."""
    r0 = ru_snapshot()
    t0 = time.perf_counter_ns()
    out = fn(*args)
    t1 = time.perf_counter_ns()
    r1 = ru_snapshot()
    return {
        "pid": os.getpid(),
        "t_start_ns": t0,
        "t_end_ns": t1,
        "wall_s": (t1 - t0) / 1e9,
        "cpu_user_s": r1["utime"] - r0["utime"],
        "cpu_sys_s": r1["stime"] - r0["stime"],
        "ru_maxrss": r1["maxrss"],
        "ru_nvcsw": r1["nvcsw"] - r0["nvcsw"],
        "ru_nivcsw": r1["nivcsw"] - r0["nivcsw"],
        "result": out,
    }


def warmup(_=None):
    """Forces a worker process to exist (so spawn cost lands in Tsetup)."""
    time.sleep(0.1)
    return os.getpid()


def run_pool_trial(p, kernel, worker_args, reduce_fn):
    """One ProcessPoolExecutor trial with explicit Tsetup / Tparallel / Treduce.

    kernel(*worker_args(w))  runs in worker w (0..p-1)
    reduce_fn(workers)       runs in the parent -> (digest_hex, summary_dict)
    """
    wall_start = time.time()
    t_a = time.perf_counter_ns()
    ex = ProcessPoolExecutor(max_workers=p)
    try:
        warm = [ex.submit(warmup) for _ in range(p)]
        warm_pids = sorted({f.result() for f in warm})
        t_b = time.perf_counter_ns()
        futs = [ex.submit(timed_call, kernel, worker_args(w)) for w in range(p)]
        workers = [f.result() for f in futs]
        t_c = time.perf_counter_ns()
        digest, summary = reduce_fn(workers)
        t_d = time.perf_counter_ns()
    finally:
        ex.shutdown(wait=True)
    for w in workers:
        w.pop("result", None)
    return {
        "parent_pid": os.getpid(),
        "warmup_pids": warm_pids,
        "worker_pids": [w["pid"] for w in workers],
        "t_setup_s": (t_b - t_a) / 1e9,
        "t_parallel_s": (t_c - t_b) / 1e9,
        "t_reduce_s": (t_d - t_c) / 1e9,
        "workers": workers,
        "digest": digest,
        "summary": summary,
        "parent_ru_self": ru_snapshot(resource.RUSAGE_SELF),
        "parent_ru_children": ru_snapshot(resource.RUSAGE_CHILDREN),
        "wall_start_epoch": wall_start,
        "wall_end_epoch": time.time(),
    }


# --------------------------------------------------------------------------
# Gustafson metrics
# --------------------------------------------------------------------------
def metrics(rec, t1):
    """alpha_p = (Tsetup + Treduce) / Tp ;  E_weak = T1 / Tp ;  S = p - alpha(p-1)."""
    tp = rec["t_setup_s"] + rec["t_parallel_s"] + rec["t_reduce_s"]
    alpha = (rec["t_setup_s"] + rec["t_reduce_s"]) / tp
    p = rec["p"]
    return {"alpha_p": alpha, "e_weak": t1 / tp, "s_scaled": p - alpha * (p - 1)}


def _mean(xs):
    xs = list(xs)
    return sum(xs) / len(xs)


def summarize_rows(trials):
    """Aggregate raw trial records -> one row per (group, p)."""
    groups = defaultdict(lambda: defaultdict(list))
    for r in trials:
        groups[r["group"]][r["p"]].append(r)
    rows = []
    for g, byp in groups.items():
        base = byp[1]
        t1 = _mean(r["t_total_s"] for r in base)
        w1 = _mean(r["work_units"] for r in base)
        for p in sorted(byp):
            rs = byp[p]
            tp = _mean(r["t_total_s"] for r in rs)
            alpha = _mean((r["t_setup_s"] + r["t_reduce_s"]) / r["t_total_s"] for r in rs)
            rows.append({"group": g, "p": p, "wratio": _mean(r["work_units"] for r in rs) / w1,
                         "tp": tp, "alpha": alpha, "e_weak": t1 / tp,
                         "s_scaled": p - alpha * (p - 1), "n": len(rs)})
    return rows


def format_table(rows, title=None):
    head = f"{'variant':<8}{'p':>3}{'W(p)/W1':>9}{'Tp (s)':>11}{'alpha_p':>10}{'E_weak':>9}{'S_scaled':>10}{'trials':>8}"
    line = "-" * len(head)
    out = []
    if title:
        out.append(title)
    out += [line, head, line]
    for r in rows:
        out.append(f"{r['group']:<8}{r['p']:>3}{r['wratio']:>9.2f}{r['tp']:>11.2f}"
                   f"{r['alpha']:>10.4f}{r['e_weak']:>9.3f}{r['s_scaled']:>10.2f}{r['n']:>8}")
    out.append(line)
    return "\n".join(out)


# --------------------------------------------------------------------------
# Logging / experiment loop / calibration
# --------------------------------------------------------------------------
def append_jsonl(path, rec):
    with open(path, "a") as f:
        f.write(json.dumps(rec, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())


def run_experiment(task, log_path, configs, run_one):
    """Run configs in order; p == 1 runs must come first for each group."""
    need_p1 = Counter(c["group"] for c in configs if c["p"] == 1)
    pending, t1_ref, done = defaultdict(list), {}, []

    def finish(rec):
        append_jsonl(log_path, rec)
        done.append(rec)
        print(f"    alpha_p={rec['alpha_p']:.4f}  E_weak={rec['e_weak']:.3f}  "
              f"S_scaled={rec['s_scaled']:.2f}", flush=True)

    for i, cfg in enumerate(configs, 1):
        print(f"[{task}] run {i}/{len(configs)}: p={cfg['p']} variant={cfg['group']} "
              f"trial={cfg['trial']}", flush=True)
        rec = run_one(cfg)
        rec.update(kind="trial", task=task, group=cfg["group"], p=cfg["p"],
                   trial=cfg["trial"], machine=machine_info())
        rec["t_total_s"] = rec["t_setup_s"] + rec["t_parallel_s"] + rec["t_reduce_s"]
        print(f"    Tsetup={rec['t_setup_s']:.2f}s  Tparallel={rec['t_parallel_s']:.2f}s  "
              f"Treduce={rec['t_reduce_s']:.2f}s  Tp={rec['t_total_s']:.2f}s", flush=True)
        g = cfg["group"]
        if cfg["p"] == 1:
            pending[g].append(rec)
            if len(pending[g]) == need_p1[g]:
                t1_ref[g] = _mean(r["t_total_s"] for r in pending[g])
                for r in pending[g]:
                    r.update(metrics(r, t1_ref[g]))
                    finish(r)
        else:
            rec.update(metrics(rec, t1_ref[g]))
            finish(rec)
    print()
    print(format_table(summarize_rows(done), f"[{task}] summary"))
    return done


def calibrate(task, log_path, run_single, start_n, target_s, exponent=1.0,
              label="n1", max_attempts=4):
    """Find a per-worker size whose single-worker time is ~target_s.

    run_single(n) -> elapsed seconds of the full p = 1 workload.
    exponent: cost ~ n**exponent (2 for all-pairs N-body).
    Default window for target 195 s is the assignment's [180, 210] s.
    """
    frac = 15 / 195 if target_s >= 60 else 0.5
    lo, hi = target_s * (1 - frac), target_s * (1 + frac)
    print(f"[{task}] calibrating {label}: target {target_s:.0f}s, window {lo:.0f}-{hi:.0f}s", flush=True)
    n = int(start_n)
    t = run_single(n)
    while t < 2.0:  # probe phase: grow until the timing is measurable
        f = max(1.5, min(16.0, (4.0 / max(t, 1e-3)) ** (1.0 / exponent)))
        n = int(n * f)
        t = run_single(n)
    n = max(1, int(n * (target_s / t) ** (1.0 / exponent)))
    for attempt in range(1, max_attempts + 1):
        t = run_single(n)
        ok = lo <= t <= hi
        append_jsonl(log_path, {"kind": "calibration", "task": task, "attempt": attempt,
                                label: n, "t_s": t, "target_s": target_s,
                                "window_s": [lo, hi], "in_window": ok,
                                "wall_epoch": time.time(), "machine": machine_info()})
        print(f"    attempt {attempt}: {label}={n} -> {t:.1f}s {'OK' if ok else 'rescaling'}", flush=True)
        if ok:
            return n
        n = max(1, int(n * (target_s / t) ** (1.0 / exponent)))
    print(f"    WARNING: no attempt landed in the window; using {label}={n}", flush=True)
    return n


def log_cli_size(task, log_path, label, n):
    append_jsonl(log_path, {"kind": "calibration", "task": task, label: n, "source": "cli",
                            "wall_epoch": time.time(), "machine": machine_info()})


# --------------------------------------------------------------------------
# CLI helpers + git
# --------------------------------------------------------------------------
def add_common_args(ap, default_target, default_trials):
    ap.add_argument("--target-seconds", type=float, default=default_target,
                    help=f"calibration target for T1 (default {default_target:g})")
    ap.add_argument("--trials", type=int, default=default_trials,
                    help=f"trials per p (default {default_trials})")
    ap.add_argument("--ps", default="1,2,4,8", help="worker counts (default 1,2,4,8)")
    ap.add_argument("--n1", type=int, default=None,
                    help="skip calibration and use this per-worker size")
    ap.add_argument("--commit", action="store_true",
                    help="git add + commit the log right after the task finishes")
    ap.add_argument("--overwrite", action="store_true", help="delete an existing log first")
    ap.add_argument("--quick", action="store_true",
                    help="smoke test (~5 s runs, 1 trial, logs go to logs_smoketest/, never committed)")


def prepare(args, task):
    ps = sorted({int(x) for x in args.ps.split(",")})
    if 1 not in ps:
        sys.exit("--ps must include 1 (p = 1 is the weak-scaling baseline)")
    log_dir = LOG_DIR
    if args.quick:
        args.target_seconds = min(args.target_seconds, 5.0)
        args.trials = 1
        args.commit = False
        args.overwrite = True
        log_dir = LOG_DIR + "_smoketest"
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, f"{task}.jsonl")
    if os.path.exists(path):
        if args.overwrite:
            os.remove(path)
        else:
            sys.exit(f"{path} already exists. Delete it or pass --overwrite to start over.")
    cores = os.cpu_count() or 1
    if max(ps) > cores:
        print(f"NOTE: max p = {max(ps)} but this machine reports {cores} logical CPUs; "
              f"expect oversubscription effects at the top end.", flush=True)
    return path, ps


def git_commit(path, message):
    rel = os.path.relpath(path, HERE)
    try:
        subprocess.run(["git", "add", rel], cwd=HERE, check=True)
        subprocess.run(["git", "commit", "-m", message], cwd=HERE, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"[git] commit skipped ({exc}). Commit {rel} manually right now.", flush=True)
