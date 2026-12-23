"""Throwaway experiment, run from the repo root at f38172a4: python pid_check.py [plain_runs]"""
import collections, os, re, subprocess, sys, tempfile, time, unittest
sys.path.insert(0, os.getcwd())
os.environ.setdefault("TRANSLATOR_APP_DATA_DIR", tempfile.mkdtemp())
from unittest.mock import patch
import tests.test_engine_client as t
from core import engine_client as ec, engine_file as ef

N = int(sys.argv[1]) if len(sys.argv) > 1 else 200
PART = sys.argv[2] if len(sys.argv) > 2 else "all"
SLEEP = [sys.executable, "-c", "import time; time.sleep(120)"]

def run_test():
    r = unittest.TestResult()
    t.ConnectTests("test_a_stale_entry_is_ignored").run(r)
    return [tb for _, tb in r.failures + r.errors]

def report(name, runs):
    bad = [x for x in runs if x]
    print(f"{name}: failed {len(bad)}/{len(runs)}", flush=True)
    for tb, n in collections.Counter(re.sub(r"0x[0-9a-fA-F]+", "0x…", b[0]) for b in bad).most_common(3):
        print(f"--- {n}x\n{tb}", flush=True)

def attached(token, pid):
    with t._FakeEngine() as f, tempfile.TemporaryDirectory() as d:
        ef.write_engine_file(port=f.port, token=token, pid=pid, app_data_dir=d)
        c = ec.attach(app_data_dir=d)
        if c: c.close()
        return c is not None

if PART in ("plain", "all"):
    # 1. plain; also: how often does an ended process's ID still look alive at once?
    report("plain", [run_test() for _ in range(N)])
if PART in ("alive", "all"):
    alive = later = 0
    for _ in range(N):
        pid = t._dead_pid()
        if ec._pid_alive(pid):
            alive += 1; time.sleep(1); later += ec._pid_alive(pid)
    print(f"ended ID looks alive at once: {alive}/{N}; still 1 s later: {later}", flush=True)


    # 1b. who owns the ended ID when it looks alive (idle, then while other processes start and stop)
    def owner(pid, t0):
        import psutil
        try:
            q = psutil.Process(pid)
            return f"other process, {q.name()}, {'started after' if q.create_time() >= t0 else 'started before'} the wait ended"
        except Exception as e:
            return type(e).__name__
    def scan(name, n):
        seen, late = collections.Counter(), 0
        for _ in range(n):
            p = subprocess.Popen([sys.executable, "-c", "pass"]); p.wait(); t0 = time.time()
            pid = p.pid; del p
            if ec._pid_alive(pid):
                seen[owner(pid, t0)] += 1; time.sleep(1); late += ec._pid_alive(pid)
        print(f"{name}: ID alive {sum(seen.values())}/{n}, 1 s later {late}; owners {dict(seen)}", flush=True)
    scan("idle", 1000)
    import threading
    stop = threading.Event()
    def churn():
        while not stop.is_set(): subprocess.run(["cmd", "/c", "exit"] if os.name == "nt" else ["true"])
    ts = [threading.Thread(target=churn) for _ in range(4)]
    for x in ts: x.start()
    scan("churn", 1000)
    print("line 171 alone under churn, attached:", sum(attached("fake-token", t._dead_pid()) for _ in range(1000)), "/ 1000", flush=True)
    stop.set()
    for x in ts: x.join()

if PART in ("reuse", "all"):
    # 2. natural reuse: start processes until a new one really gets the ended ID
    real = t._dead_pid
    hits, runs = 0, []
    for _ in range(20):
        pid, kids = real(), []
        got = False
        for _ in range(60):
            k = subprocess.Popen(SLEEP); kids.append(k)
            if k.pid == pid: got = True; break
        if got:
            hits += 1
            with patch.object(t, "_dead_pid", lambda: pid): runs.append(run_test())
        for k in kids: k.kill(); k.wait()
    print(f"ended ID really reused by a new process: {hits}/20", flush=True)
    report("after real reuse", runs)

    # 3. forced: the "ended" ID belongs to an unrelated live process
    k = subprocess.Popen(SLEEP)
    with patch.object(t, "_dead_pid", lambda: k.pid):
        report("forced (ID owned by another live process)", [run_test() for _ in range(50)])
    # 4. product check: wrong process has the ID and the address does not accept the token
    print("wrong process + wrong token attached:", sum(attached("old-token", k.pid) for _ in range(50)), "/ 50")
    k.kill(); k.wait()
