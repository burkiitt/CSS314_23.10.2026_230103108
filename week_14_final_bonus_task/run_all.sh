#!/usr/bin/env bash
# Runs the four tasks back-to-back (~100+ min). Each task commits its own log
# the moment it finishes (real wall-clock commit times - do not rewrite history).
set -euo pipefail
cd "$(dirname "$0")"
python3 task1_mc.py --commit
python3 task2_membw.py --commit
python3 task3_serial_dom.py --commit
python3 task4_nbody_weak.py --commit
python3 verify_gustafson.py | tee RESULTS.txt
git add RESULTS.txt && git commit -m "Add verification output (RESULTS.txt)"
