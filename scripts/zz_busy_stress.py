"""临时：真 Windows 上占用设置/密钥文件的加压，不合入。全部合成数据。"""
import ctypes, json, os, random, sys, tempfile, threading, time
os.environ["TRANSLATOR_APP_DATA_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, os.getcwd())
from loguru import logger; logger.remove()
from fastapi.testclient import TestClient
import settings as S
from api.app import create_app
from core import busy_files
assert os.name == "nt" and str(S.SETTINGS_PATH).startswith(os.environ["TRANSLATOR_APP_DATA_DIR"])
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.CreateFileW.restype = ctypes.c_void_p
def grab(path, share=0):
    end = time.monotonic() + 5
    while time.monotonic() < end:
        h = k.CreateFileW(str(path), 0x80000000, share, None, 3, 0, None)
        if h != ctypes.c_void_p(-1).value: return h
        time.sleep(0.001)
    raise SystemExit("占不住 " + str(path))
def release(h): assert k.CloseHandle(ctypes.c_void_p(h))
bad = []
def check(label, ok, extra=""):
    print("  OK " if ok else "  BAD", label, extra, flush=True)
    if not ok: bad.append(label)
client = TestClient(create_app(), raise_server_exceptions=False)
s = S.load_settings(); s.custom_prompt = "mine"; S.save_settings(s)
good = S.SETTINGS_PATH.read_bytes()
S.save_key("deepseek", "sk-old"); good_keys = S.KEYS_PATH.read_bytes()
doc = client.get("/api/model-config/export").json()["document"]
loaded = S.load_settings(); loaded.last_source_folder = "new"
def http(r): return r.status_code
actions = {
 "保存": lambda: S.save_settings(loaded.model_copy(deep=True)),
 "部分更新": lambda: http(client.put("/api/settings", json={"last_source_folder": "new"})),
 "启动自检": S.recover_settings_file_if_needed,
 "健康检查": lambda: http(client.get("/api/data/health")),
 "导入": lambda: http(client.post("/api/model-config/import", json=doc)),
 "导入含密钥": lambda: S.save_settings(loaded.model_copy(deep=True), imported_key_updates={"openai": "sk-new"}),
 "存密钥": lambda: http(client.put("/api/keys/openai", json={"api_key": "sk-new"})),
}
def one(path, share, seconds, name):
    S.SETTINGS_PATH.write_bytes(good); S.KEYS_PATH.write_bytes(good_keys); busy_files._read_gave_up.clear()
    S.key_origins_path().unlink(missing_ok=True)
    h = grab(path, share); held = threading.Event()
    t = threading.Thread(target=lambda: (held.wait(seconds), release(h))); t.start()
    t0 = time.monotonic()
    try: r = actions[name]()
    except (S.SettingsSchemaError, S.DataFileBusyError) as e: r = type(e).__name__
    took = time.monotonic() - t0; held.set() if seconds > 60 else None; t.join()
    keys = S.load_keys(); left = [p.name for p in S.APP_DATA_DIR.iterdir() if p.suffix in (".tmp", ".rollback")]
    # 设置读得到但换不了名：密钥先存、设置后存，密钥已存进去而设置报 409（main 原有）。
    known = name == "存密钥" and path == S.SETTINGS_PATH and share == 1
    saved = (name == "存密钥" and (r == 200 or known)) or (name == "导入含密钥" and r is None)
    ok_origin = S.load_imported_key_scopes() == ({"openai"} if name == "导入含密钥" and saved else set())
    ok = (S.load_settings().custom_prompt == "mine" and keys == {"deepseek": "sk-old", **({"openai": "sk-new"} if saved else {})}
          and not (S.APP_DATA_DIR / "backups").exists() and not left and r != 500 and ok_origin)
    if seconds == 0.5: ok = ok and r in (None, False, 200)
    check(f"{path.name} share={share} 占用{seconds}秒 {name}", ok, f"结果={r} 用时={took:.2f}s" + ("" if ok else f" 密钥={sorted(keys)} 残留={left}"))
part = sys.argv[1]
print("== 逐项占用")
for path in (S.SETTINGS_PATH, S.KEYS_PATH):
    for share in (0, 1):
        if part != f"{path.stem}{share}": continue
                # 0 连读都不让；1 只让读，不让换名
        for seconds in (0.5, 2, 2.5, 4, 999):
            for name in actions:
                one(path, share, seconds, name)
def storm(readers, hold, secs=20):
    S.SETTINGS_PATH.write_bytes(good); S.KEYS_PATH.write_bytes(good_keys); busy_files._read_gave_up.clear()
    stop = threading.Event(); n = dict(save=0, refused=0, empty=0, dflt=0, held=0, slow=0.0); wrong = []; expect = {}
    def reader():
        while not stop.is_set():
            if not S.load_keys(): n["empty"] += 1
            if S.load_settings().custom_prompt != "mine": n["dflt"] += 1
            time.sleep(0.002)
    def holder():
        while not stop.wait(random.uniform(1, 2)):
            p = random.choice((S.SETTINGS_PATH, S.KEYS_PATH)); h = grab(p); n["held"] += 1
            time.sleep(random.uniform(2, 3)); release(h)
    ts = [threading.Thread(target=reader) for _ in range(readers)] + ([threading.Thread(target=holder)] if hold else [])
    [t.start() for t in ts]; end = time.monotonic() + secs; i = 0
    while time.monotonic() < end:
        i += 1; t0 = time.monotonic()
        try:
            if i % 2: S.save_key("p%d" % (i % 9), "v%d" % i); expect["p%d" % (i % 9)] = "v%d" % i
            else:
                x = S.load_settings(); x.last_source_folder = "f%d" % i; S.save_settings(x); last = "f%d" % i
                n["folder"] = last
            n["save"] += 1
        except (S.SettingsSchemaError, S.DataFileBusyError): n["refused"] += 1
        except Exception as e: wrong.append(repr(e)[:150])
        n["slow"] = max(n["slow"], time.monotonic() - t0)
    stop.set(); [t.join() for t in ts]
    keys = S.load_keys(); x = S.load_settings()
    ok = (not wrong and keys == {"deepseek": "sk-old", **expect} and x.custom_prompt == "mine"
          and x.last_source_folder == n.get("folder") and not (S.APP_DATA_DIR / "backups").exists() and not list(S.APP_DATA_DIR.glob(".*.tmp"))
          and (hold or not (n["refused"] or n["empty"] or n["dflt"])))
    check(f"加压 {readers} 个读线程{'，加 2-3 秒占用' if hold else ''}", ok, json.dumps(n) + str(wrong[:3]))
print("== 加压")
for readers, hold in {"plain": ((0, 0), (1, 0), (4, 0)), "hold": ((1, 1), (4, 1))}.get(part, ()): storm(readers, hold)
print("失败", len(bad), bad); sys.exit(bool(bad))
