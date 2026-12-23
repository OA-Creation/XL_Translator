"""Throwaway: how soon does the OS give an ended process's ID to a new process? python pid_reuse.py [seconds] [workers]"""
import collections, os, subprocess, sys, tempfile, threading, time
sys.path.insert(0, os.getcwd())
os.environ.setdefault("TRANSLATOR_APP_DATA_DIR", tempfile.mkdtemp())
import tests.test_engine_client as t
from core import engine_client as ec, engine_file as ef

SECONDS, WORKERS = float(sys.argv[1]) if len(sys.argv) > 1 else 60, int(sys.argv[2]) if len(sys.argv) > 2 else 4
CMD = ["cmd", "/c", "set /p x="] if os.name == "nt" else ["cat"]   # lives until its stdin closes
ended, gaps, lock, total = {}, [], threading.Lock(), 0
step = collections.Counter()   # line 171 with an ID that really was reused
stop = time.monotonic() + SECONDS

def line171(port, pid):
    with tempfile.TemporaryDirectory() as d:
        ef.write_engine_file(port=port, token="fake-token", pid=pid, app_data_dir=d)
        c = ec.attach(app_data_dir=d)
        if c: c.close()
        return c is not None

def work(port):
    global total
    while time.monotonic() < stop:
        before = time.monotonic()
        p = subprocess.Popen(CMD, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        with lock:
            total += 1
            gap = before - ended.pop(p.pid) if p.pid in ended else None
            if gap is not None: gaps.append(max(gap, 0.0))
            check = gap is not None and sum(step.values()) < 50
            if check: step["pending"] += 1
        if check:
            ok = line171(port, p.pid)
            with lock: step["pending"] -= 1; step["attached" if ok else "refused"] += 1
        p.stdin.close(); p.wait(); pid = p.pid; at = time.monotonic(); del p
        with lock: ended[pid] = at

with t._FakeEngine() as fake:
    ts = [threading.Thread(target=work, args=(fake.port,)) for _ in range(WORKERS)]
    for x in ts: x.start()
    for x in ts: x.join()
gaps.sort()
print(f"workers {WORKERS}: {total} processes in {SECONDS:.0f} s, {len(gaps)} got the ID of an ended one")
for ms in (5, 20, 100, 1000, 10000): print(f"  within {ms} ms of its end: {sum(g * 1000 <= ms for g in gaps)}")
if gaps: print(f"  shortest gap {gaps[0]*1000:.1f} ms, median {gaps[len(gaps)//2]*1000:.0f} ms")
print("line 171 with a really reused ID:", {k: v for k, v in step.items() if v}, flush=True)
