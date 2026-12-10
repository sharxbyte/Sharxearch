"""Run the file tools' sandbox tests. Each makes its own throwaway index and test folders and removes them afterwards.

    python tests\\run_tests.py          (needs: pip install -r host/requirements.txt)
"""
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
bad = 0
for t in ("test_integrity.py", "test_optimizer.py", "test_dependencies.py", "test_cleanup.py", "test_front.py"):
    t0 = time.time()
    r = subprocess.run([sys.executable, os.path.join(HERE, t)], cwd=HERE, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    print(f"{'ok  ' if r.returncode == 0 else 'FAIL'} {t} ({time.time() - t0:.0f}s)")
    if r.returncode:
        bad += 1
        print(r.stdout[-3000:], r.stderr[-3000:])
sys.exit(1 if bad else 0)
