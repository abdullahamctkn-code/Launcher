#!/usr/bin/env python3
"""App launcher with a phone-style HTML interface (Termux, Linux, ChromeOS).

Run:    python launcher.py
        python launcher.py --port 9000     (different port)
        python launcher.py --no-open       (don't open Chrome on start)

Add an app by giving the folder and the file name. The format (.py, .js ...) and the
interpreter (python, node ...) are filled in automatically when they are known; for a
new format you type the interpreter once and it is remembered.

Tap an app to launch it, tap it again to stop it. Apps keep running side by side:
launching one doesn't stop the others. When an app prints the address it is
hosting on, that address opens in a new Chrome tab (turn this off per app, e.g. for
pwvault.node). The launcher opens on this device's IP address, but only answers
requests coming from this device itself.

Settings live in ~/.launcher.json.
"""
import argparse
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONFIG = os.path.expanduser("~/.launcher.json")
KNOWN_FORMATS = {
    ".py": "python",
    ".js": "node",
    ".node": "node",
    ".sh": "bash",
    ".rb": "ruby",
    ".php": "php",
    ".pl": "perl",
    ".lua": "lua",
}
NO_OPEN_DEFAULT = {"pwvault"}  # file names (without extension) never opened in the browser automatically


def default_open(path):
    return os.path.splitext(os.path.basename(path))[0].lower() not in NO_OPEN_DEFAULT
LOCK = threading.RLock()
RUN = {}  # app id -> {"proc", "log", "code", "stopped"}
GRACE = 120  # seconds an app gets to close itself after "Stop" before it is killed (so it can ask for a backup, save, etc.)
SRV = None  # the http server, so the "Turn off" button can shut it down
MY_IPS = set()  # this device's own addresses; only requests coming from these are served
ALLOW_ANY = False  # --any switches the check off


# ---------------------------------------------------------------- config
def norm_ext(s):
    s = re.sub(r"\s+", "", (s or "").lower())
    return s if (not s or s.startswith(".")) else "." + s


def compose_path(folder, file):
    return os.path.abspath(os.path.join(os.path.expanduser((folder or "").strip() or "~"), (file or "").strip()))


def load_cfg():
    cfg = {}
    if os.path.exists(CONFIG):
        try:
            with open(CONFIG) as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}
    cfg.setdefault("interpreters", {})
    if not cfg.get("seeded"):  # first run: start with the common formats
        for k, v in KNOWN_FORMATS.items():
            cfg["interpreters"].setdefault(k, v)
        cfg["seeded"] = True
    cfg["apps"] = [a for a in cfg.get("apps", []) if a.get("path")]
    for a in cfg["apps"]:
        a.setdefault("id", uuid.uuid4().hex[:8])
        a.setdefault("name", os.path.splitext(os.path.basename(a["path"]))[0])
        a.setdefault("args", "")
        a.setdefault("interp", "")
        a.setdefault("open", default_open(a["path"]))
    return cfg


def save_cfg():
    with open(CONFIG, "w") as f:
        json.dump(CFG, f, indent=2)


CFG = load_cfg()
save_cfg()


def find_app(app_id):
    for a in CFG["apps"]:
        if a["id"] == app_id:
            return a
    return None


# ---------------------------------------------------------------- running apps
def pump(r):
    p = r["proc"]
    try:
        for line in p.stdout:
            r["log"].append(line.rstrip("\n"))
    except Exception:
        pass
    try:
        p.stdout.close()
    except Exception:
        pass
    r["code"] = p.wait()


def _terminate(items):
    procs = []
    for r in items:
        p = r["proc"]
        if p and p.poll() is None:
            r["stopped"] = True
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except Exception:
                pass
            procs.append(p)
    for p in procs:
        try:
            p.wait(3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except Exception:
                pass
            p.wait()


def _reaper(r, grace):
    """Kill an app that is still running when its grace period is over."""
    p = r["proc"]
    try:
        p.wait(grace)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except Exception:
            pass


def stop_app(app_id, force=False):
    """Ask an app to close (SIGTERM) and give it GRACE seconds; a second request, or force=True, kills it quickly.
    Returns at once, so the launcher keeps answering while the app is closing."""
    r = RUN.get(app_id)
    if not r:
        return
    p = r["proc"]
    if not p or p.poll() is not None:
        return
    if force or r.get("stopping"):
        _terminate([r])  # again TERM, then KILL after 3 s
        return
    r["stopped"] = True
    r["stopping"] = True
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except Exception:
        pass
    threading.Thread(target=_reaper, args=(r, GRACE), daemon=True).start()


def stop_running():
    """Ask every running app to close (each gets GRACE seconds)."""
    for app_id in list(RUN):
        stop_app(app_id)


def stop_running_and_wait():
    """Used when the launcher itself quits: ask apps to close and wait for them (Ctrl+C again to kill)."""
    items = [r for r in RUN.values() if r["proc"] and r["proc"].poll() is None]
    if not items:
        return
    for r in items:
        r["stopped"] = True
        try:
            os.killpg(r["proc"].pid, signal.SIGTERM)
        except Exception:
            pass
    print(f"Waiting up to {GRACE}s for {len(items)} app(s) to close... (Ctrl+C again to kill them now)")
    try:
        for r in items:
            try:
                r["proc"].wait(GRACE)
            except subprocess.TimeoutExpired:
                pass
    except KeyboardInterrupt:
        pass
    _terminate(items)


def launch(app):
    stop_app(app["id"], force=True)  # restart cleanly if it is somehow already running
    r = {"proc": None, "log": deque(maxlen=500), "code": None, "stopped": False}
    RUN[app["id"]] = r
    folder, fname = os.path.dirname(app["path"]), os.path.basename(app["path"])

    def fail(msg, code=127):
        r["log"].append(msg)
        r["code"] = code

    if not app["interp"]:
        return fail("No interpreter set. Open the app's menu and enter one.")
    if not os.path.isdir(folder):
        return fail(f"Folder not found: {folder}")
    if not os.path.isfile(app["path"]):
        return fail(f"File not found: {app['path']}")
    try:
        cmd = shlex.split(app["interp"]) + [fname] + shlex.split(app.get("args", ""))
    except ValueError as e:
        return fail(f"Can't read the interpreter or arguments: {e}", 1)
    r["log"].append("$ " + " ".join(shlex.quote(c) for c in cmd))
    try:
        p = subprocess.Popen(
            cmd,
            cwd=folder,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=dict(os.environ, PYTHONUNBUFFERED="1"),
            text=True,
            errors="replace",
            bufsize=1,
        )
    except FileNotFoundError:
        return fail(f"Interpreter not found: {cmd[0]}  (install it first, e.g. pkg install {cmd[0]})")
    except Exception as e:
        return fail(f"Could not start: {e}", 1)
    r["proc"] = p
    threading.Thread(target=pump, args=(r,), daemon=True).start()


ADDR = re.compile(r"(?:(https?)://)?(localhost|\[::\]|\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})(/[^\s<>)\]]*)?")
WORD_PORT = re.compile(r"[Pp]ort\D{0,12}(\d{2,5})")
LOOPBACK = ("localhost", "127.0.0.1", "0.0.0.0", "[::]")


def detect_url(lines):
    """Find the address an app printed. A real LAN IP wins over localhost."""
    best, fallback = None, None
    for line in lines:
        found = False
        for m in ADDR.finditer(line):
            found = True
            c = {"scheme": m.group(1) or "http", "host": m.group(2), "port": int(m.group(3)), "path": m.group(4) or "/"}
            fallback = c
            if c["host"] not in LOOPBACK:
                best = c
        if not found and fallback is None:
            m = WORD_PORT.search(line)
            if m:
                fallback = {"scheme": "http", "host": "localhost", "port": int(m.group(1)), "path": "/"}
    return best or fallback


def status_of(app_id):
    r = RUN.get(app_id)
    if not r:
        return "idle", None, False
    p = r["proc"]
    if p is not None and p.poll() is None:
        return ("stopping" if r.get("stopping") else "running"), None, False
    if r["code"] is None and p is not None:
        return "exited", p.returncode, r["stopped"]
    return "exited", r["code"], r["stopped"]


def state_json():
    apps = []
    for a in CFG["apps"]:
        st, code, stopped = status_of(a["id"])
        apps.append({
            "id": a["id"], "name": a["name"], "path": a["path"],
            "folder": os.path.dirname(a["path"]), "file": os.path.basename(a["path"]),
            "ext": os.path.splitext(a["path"])[1].lower(),
            "interp": a["interp"], "args": a.get("args", ""), "open": a.get("open", True),
            "exists": os.path.isfile(a["path"]),
            "status": st, "code": code, "stopped": stopped,
        })
    return {"apps": apps, "interpreters": CFG["interpreters"]}


def log_json(app_id):
    r = RUN.get(app_id)
    st, code, stopped = status_of(app_id)
    lines = list(r["log"]) if r else []
    return {"lines": lines, "status": st, "code": code, "stopped": stopped,
            "url": detect_url(lines) if st == "running" else None}


# ---------------------------------------------------------------- actions
def handle_probe(b):
    folder, file = (b.get("folder") or "").strip(), (b.get("file") or "").strip()
    if not folder or not file:
        return {"state": "empty"}
    if not os.path.isdir(os.path.expanduser(folder)):
        return {"state": "badfolder"}
    path = compose_path(folder, file)
    return {"state": "found" if os.path.isfile(path) else "missing", "path": path}


def handle_save(b):
    folder, file = (b.get("folder") or "").strip(), (b.get("file") or "").strip()
    interp = (b.get("interp") or "").strip()
    if not folder:
        return {"error": "Enter the folder the file is in."}
    if not file:
        return {"error": "Enter the file name."}
    if not interp:
        return {"error": "Enter the interpreter (for example python or node)."}
    path = compose_path(folder, file)
    ext = norm_ext(b.get("ext")) or os.path.splitext(file)[1].lower()
    learned = None
    if ext and ext not in CFG["interpreters"]:
        CFG["interpreters"][ext] = interp
        learned = ext
    name = (b.get("name") or "").strip() or os.path.splitext(os.path.basename(path))[0]
    args = (b.get("args") or "").strip()
    a = find_app(b["id"]) if b.get("id") else None
    if b.get("id") and not a:
        return {"error": "That app no longer exists."}
    if a:
        stop_app(a["id"], force=True)
    else:
        a = {"id": uuid.uuid4().hex[:8], "open": default_open(path)}
        CFG["apps"].append(a)
    a.update(name=name, path=path, interp=interp, args=args)
    if b.get("open") is not None:
        a["open"] = bool(b["open"])
    save_cfg()
    return {"ok": True, "learned": learned}


def handle_formats(b):
    m = {}
    for k, v in (b.get("map") or {}).items():
        k, v = norm_ext(k), (v or "").strip()
        if k and v:
            m[k] = v
    CFG["interpreters"] = m
    save_cfg()
    return {"ok": True}


# ---------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, obj, code=200, ctype="application/json"):
        body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def from_this_device(self):
        ip = self.client_address[0]
        if ALLOW_ANY or ip.startswith("127.") or ip == "::1" or ip in MY_IPS:
            return True
        # Chromebook: ChromeOS and the Linux container talk over a private 100.115.x.x network
        # that only exists inside the Chromebook, so anything on it is the same device.
        return ip.startswith("100.115.") and any(m.startswith("100.115.") for m in MY_IPS)

    def do_GET(self):
        if not self.from_this_device():
            msg = f"This launcher only works on the device it runs on. (Your address: {self.client_address[0]})"
            return self.send(msg.encode(), 403, "text/plain")
        path = self.path.split("?")[0]
        with LOCK:
            if path == "/":
                return self.send(PAGE.encode(), 200, "text/html; charset=utf-8")
            if path == "/api/state":
                return self.send(state_json())
            if path.startswith("/api/log/"):
                return self.send(log_json(path.rsplit("/", 1)[1]))
        self.send({"error": "not found"}, 404)

    def do_POST(self):
        if not self.from_this_device() or self.headers.get("X-Launcher") != "1":  # also blocks other websites from poking the launcher
            return self.send({"error": "forbidden"}, 403)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            b = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            b = {}
        path = self.path.split("?")[0]
        with LOCK:
            if path.startswith("/api/launch/"):
                a = find_app(path.rsplit("/", 1)[1])
                if a:
                    launch(a)
                return self.send({"ok": bool(a)})
            if path.startswith("/api/stop/"):
                stop_app(path.rsplit("/", 1)[1])
                return self.send({"ok": True})
            if path == "/api/stopall":
                stop_running()
                return self.send({"ok": True})
            if path == "/api/quit":  # ask every app to close, wait for them (up to GRACE), then shut the launcher down
                stop_running()
                def finish():
                    for r in list(RUN.values()):
                        try:
                            if r["proc"] and r["proc"].poll() is None:
                                r["proc"].wait(GRACE + 5)
                        except Exception:
                            pass
                    SRV.shutdown()
                threading.Thread(target=finish, daemon=True).start()
                return self.send({"ok": True})
            if path == "/api/probe":
                return self.send(handle_probe(b))
            if path == "/api/save":
                return self.send(handle_save(b))
            if path == "/api/formats":
                return self.send(handle_formats(b))
            if path.startswith("/api/delete/"):
                aid = path.rsplit("/", 1)[1]
                stop_app(aid, force=True)
                CFG["apps"] = [a for a in CFG["apps"] if a["id"] != aid]
                RUN.pop(aid, None)
                save_cfg()
                return self.send({"ok": True})
        self.send({"error": "not found"}, 404)


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Launcher</title>
<style>
:root{
  --navy:#0b1a33; --navy2:#12264a; --navy3:#1b366a; --line:#2d4d8c;
  --gold:#d4a63a; --gold2:#f0cf7a; --text:#f3f6fc; --muted:#a3b3d1;
  --green:#3ddc84; --red:#ff6b5e; --amber:#f5b942;
}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;background:var(--navy);color:var(--text);font:16px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;display:flex;flex-direction:column}
button{font:inherit;cursor:pointer}
button:focus-visible,input:focus-visible,.tile:focus-visible{outline:3px solid #fff;outline-offset:2px}

/* top bar */
.bar{display:flex;align-items:center;gap:10px;padding:12px 16px;background:var(--navy2);border-bottom:3px solid var(--gold)}
.brand{flex:1;font-size:20px;font-weight:800;letter-spacing:.3px;color:var(--gold2)}
.btn{background:var(--gold);color:var(--navy);border:3px solid var(--gold);border-radius:10px;font-weight:800;padding:8px 14px;min-height:44px}
.btn.ghost{background:transparent;color:var(--gold2)}
.btn.red{background:var(--red);border-color:var(--red);color:#1a0603}
.btn.arm{background:#fff;border-color:#fff;color:#b3261e}
.bar{flex-wrap:wrap}
@media (max-width:600px){ .bar{padding:10px 12px;gap:8px} .bar .btn{padding:6px 10px;font-size:14px} .brand{font-size:18px} }

/* layout */
main{flex:1;min-height:0}
#apps{padding:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:14px}
.tile{position:relative;display:flex;flex-direction:column;gap:4px;min-height:158px;padding:14px;background:var(--navy2);border:3px solid var(--line);border-radius:16px;cursor:pointer;user-select:none;-webkit-tap-highlight-color:transparent}
.tile .icon{width:52px;height:52px;border-radius:14px;background:var(--navy3);color:var(--gold2);display:flex;align-items:center;justify-content:center;font-size:26px;font-weight:800;margin-bottom:6px}
.tile .nm{font-size:17px;font-weight:800;word-break:break-word;line-height:1.2}
.tile .sub{font-size:13px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tile .st{margin-top:auto;padding-top:8px;font-size:13px;font-weight:700;color:var(--muted);display:flex;align-items:center;justify-content:space-between;gap:8px}
.tile .outbtn{min-height:32px;padding:2px 10px;border:2px solid currentColor;border-radius:8px;background:transparent;color:inherit;font-weight:800;font-size:12px}
.tile .more{position:absolute;top:6px;right:6px;width:40px;height:40px;border:0;border-radius:10px;background:transparent;color:var(--muted);font-size:24px;line-height:1}
.tile .more:hover{background:var(--navy3);color:#fff}
.tile.running{background:var(--gold);border-color:var(--gold);color:var(--navy)}
.tile.running .icon{background:var(--navy);color:var(--gold2)}
.tile.running .sub,.tile.running .more{color:#3b2e08}
.tile.running .st{color:var(--navy)}
.tile.stopping{border-color:var(--amber)}
.tile.stopping .st{color:var(--amber)}
.tile.crashed{border-color:var(--red)}
.tile.crashed .st{color:var(--red)}
.tile.missing{border-style:dashed}
.tile.missing .st{color:var(--amber)}

.empty{max-width:420px;margin:40px auto;padding:26px;text-align:center;background:var(--navy2);border:3px solid var(--line);border-radius:16px}
.empty h2{margin:0 0 6px;font-size:20px;color:var(--gold2)}
.empty p{margin:0 0 18px;color:var(--muted)}

/* output panel: bottom sheet on phones, side panel on wide screens */
#logp{display:none;position:fixed;left:0;right:0;bottom:0;height:42vh;z-index:5;background:#060f20;border-top:3px solid var(--gold);flex-direction:column}
body.haslog #logp{display:flex}
body.haslog main{padding-bottom:44vh}
#logh{display:flex;align-items:center;gap:8px;padding:8px 12px;background:var(--navy2);border-bottom:2px solid var(--line)}
#logt{flex:1;min-width:0;font-weight:800;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#logt .pill{margin-left:8px;font-size:12px;font-weight:800;padding:2px 8px;border-radius:99px;background:var(--navy3);color:var(--muted)}
#logt .pill.run{background:var(--green);color:#052b14}
#logt .pill.bad{background:var(--red);color:#2a0805}
#logh .btn{min-height:38px;padding:4px 12px}
#pre{flex:1;margin:0;overflow:auto;padding:12px;font:13px/1.5 ui-monospace,Menlo,Consolas,monospace;white-space:pre-wrap;word-break:break-word;color:#e6ecf8}
#pre.hint{color:var(--muted);font:15px/1.5 system-ui,sans-serif}
@media (min-width:900px){
  body{height:100vh;overflow:hidden}
  main{display:grid;grid-template-columns:minmax(0,1fr) 440px}
  #apps{overflow:auto}
  #logp{display:flex;position:static;height:auto;border-top:0;border-left:3px solid var(--gold)}
  body.haslog main{padding-bottom:0}
  .grid{grid-template-columns:repeat(auto-fill,minmax(180px,1fr))}
}

/* dialogs */
.modal{position:fixed;inset:0;z-index:20;display:none;background:rgba(3,8,18,.82)}
.modal.show{display:flex}
.sheet{margin:auto;width:100%;max-width:540px;max-height:100%;display:flex;flex-direction:column;background:var(--navy);border:3px solid var(--gold);border-radius:18px;overflow:hidden}
.sheet header{padding:14px 18px;background:var(--navy2);border-bottom:3px solid var(--gold);font-size:19px;font-weight:800;color:var(--gold2)}
.sheet .body{padding:6px 18px 14px;overflow:auto}
.sheet footer{display:flex;gap:10px;padding:12px 18px;background:var(--navy2);border-top:3px solid var(--line)}
.sheet footer .grow{flex:1}
@media (max-width:600px){ .sheet{max-width:none;height:100%;border-radius:0;border-width:0} }
.group{margin-top:14px}
.group h3{margin:0 0 2px;font-size:13px;letter-spacing:.8px;text-transform:uppercase;color:var(--gold2)}
.group p.note{margin:0 0 4px;font-size:13px;color:var(--muted)}
label.f{display:block;margin:10px 0 4px;font-size:14px;font-weight:700}
label.f small{font-weight:500;color:var(--muted)}
input[type=text]{width:100%;min-height:46px;padding:9px 12px;font:16px system-ui,sans-serif;background:#fff;color:#0b1a33;border:3px solid var(--line);border-radius:10px}
input[type=text]:focus{border-color:var(--gold)}
.two{display:grid;grid-template-columns:1fr 1.4fr;gap:12px}
.chip{display:inline-block;margin-top:8px;padding:3px 10px;border-radius:99px;font-size:13px;font-weight:800;background:var(--navy3);color:var(--muted)}
.chip.ok{background:var(--green);color:#052b14}
.chip.warn{background:var(--amber);color:#2e2000}
.chip.bad{background:var(--red);color:#2a0805}
.help{margin:6px 0 0;font-size:13px;color:var(--muted);min-height:18px}
.cmd{margin-top:14px;padding:10px 12px;background:#060f20;border:3px solid var(--line);border-radius:10px;font:14px ui-monospace,Menlo,Consolas,monospace;word-break:break-all}
.cmd small{display:block;margin-top:2px;font:12px system-ui,sans-serif;color:var(--muted)}
.check{display:flex;align-items:center;gap:12px;margin-top:16px;font-weight:700}
.check input{width:24px;height:24px;accent-color:var(--gold)}
.err{margin-top:10px;color:var(--red);font-weight:700;min-height:20px}
.frow{display:grid;grid-template-columns:1fr 1.4fr 46px;gap:8px;margin-top:8px}
.frow .btn{padding:0;min-height:46px}

#toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:40;max-width:90vw;padding:10px 16px;background:#fff;color:var(--navy);font-weight:800;border-radius:10px;display:none}
#toast.show{display:block}
</style>
</head>
<body>
<header class="bar">
  <div class="brand">Launcher</div>
  <button class="btn red" id="b_stopall" style="display:none">Stop all</button>
  <button class="btn ghost" id="b_fmt">Formats</button>
  <button class="btn" id="b_add">+ Add app</button>
  <button class="btn ghost" id="b_off" title="Stop all apps and turn the launcher off">&#x23FB; Off</button>
</header>

<main>
  <section id="apps"><div class="grid" id="grid"></div></section>
  <aside id="logp">
    <div id="logh">
      <div id="logt"></div>
      <button class="btn" id="b_open" style="display:none">Open</button>
      <button class="btn red" id="b_stop" style="display:none">Stop</button>
      <button class="btn ghost" id="b_close" aria-label="Close output">&times;</button>
    </div>
    <pre id="pre"></pre>
  </aside>
</main>

<div class="modal" id="m_form"><div class="sheet">
  <header id="fm_title">Add app</header>
  <div class="body">
    <div class="group">
      <h3>Where is it?</h3>
      <label class="f" for="f_folder">Location <small>(folder the file is in)</small></label>
      <input type="text" id="f_folder" placeholder="~/projects/goldi" autocomplete="off" autocapitalize="off" spellcheck="false">
      <label class="f" for="f_file">File name</label>
      <input type="text" id="f_file" placeholder="goldi.py" autocomplete="off" autocapitalize="off" spellcheck="false">
      <span class="chip" id="probe" style="display:none"></span>
    </div>
    <div class="group">
      <h3>How to run it</h3>
      <div class="two">
        <div><label class="f" for="f_ext">Format</label><input type="text" id="f_ext" placeholder=".py" autocomplete="off" autocapitalize="off" spellcheck="false"></div>
        <div><label class="f" for="f_interp">Interpreter</label><input type="text" id="f_interp" placeholder="python" autocomplete="off" autocapitalize="off" spellcheck="false"></div>
      </div>
      <div class="help" id="fhelp"></div>
      <label class="f" for="f_args">Extra arguments <small>(optional)</small></label>
      <input type="text" id="f_args" autocomplete="off" autocapitalize="off" spellcheck="false">
    </div>
    <div class="cmd" id="cmd"></div>
    <div class="group">
      <label class="f" for="f_name">Name <small>(optional, defaults to the file name)</small></label>
      <input type="text" id="f_name" autocomplete="off">
      <label class="check"><input type="checkbox" id="f_open"> Open in Chrome when launched</label>
    </div>
    <div class="err" id="f_err"></div>
  </div>
  <footer>
    <button class="btn grow" id="f_save">Save</button>
    <button class="btn ghost" id="f_cancel">Cancel</button>
    <button class="btn red" id="f_del">Delete</button>
  </footer>
</div></div>

<div class="modal" id="m_fmt"><div class="sheet">
  <header>Known formats</header>
  <div class="body">
    <p class="help" style="margin:12px 0 0">When you add a file with one of these formats, its interpreter is filled in for you. New formats are added automatically the first time you use them.</p>
    <div id="frows"></div>
    <button class="btn ghost" id="fm_addrow" style="margin-top:12px">+ Add format</button>
  </div>
  <footer>
    <button class="btn grow" id="fm_save">Save</button>
    <button class="btn ghost" id="fm_cancel">Cancel</button>
  </footer>
</div></div>

<div id="toast"></div>

<script>
const $=s=>document.querySelector(s);
const el=(tag,cls,text)=>{const e=document.createElement(tag); if(cls) e.className=cls; if(text!=null) e.textContent=text; return e;};
let S={apps:[],interpreters:{}}, lastKey="", logId=null, logData=null, lastPre="", pend={};
let editing=null, fmtTouched=false, interpTouched=false, openTouched=false, probeTimer=null, probeSeq=0, armed=false, toastT=null;

async function api(path, body){
  const opt = body===undefined ? {} : {method:"POST",headers:{"X-Launcher":"1","Content-Type":"application/json"},body:JSON.stringify(body)};
  try{ const r=await fetch(path,opt); return await r.json(); }catch(e){ return {error:"Can't reach the launcher. Is it still running?"}; }
}
const show=id=>$(id).classList.add("show"), hide=id=>$(id).classList.remove("show");
function toast(msg){ const t=$("#toast"); t.textContent=msg; t.classList.add("show"); clearTimeout(toastT); toastT=setTimeout(()=>t.classList.remove("show"),3500); }
const extOf=f=>{ const m=/\.[^./\\]+$/.exec((f||"").trim()); return m?m[0].toLowerCase():""; };
const normExt=v=>{ v=(v||"").toLowerCase().replace(/\s+/g,""); return v&&!v.startsWith(".")?"."+v:v; };

/* ---------- app grid ---------- */
function statusText(a){
  if(!a.exists && a.status!=="running") return "File missing";
  if(a.status==="stopping") return "Closing… tap to force it";
  if(a.status==="running") return "● Running · tap to stop";
  if(a.status==="exited") return a.stopped?"Stopped":(a.code===0?"Finished":"Crashed (code "+a.code+")");
  return "Tap to launch";
}
function renderGrid(){
  const g=$("#grid"); g.textContent="";
  if(!S.apps.length){
    const e=el("div","empty"); e.style.gridColumn="1/-1";
    e.append(el("h2",null,"No apps yet"), el("p",null,"Add a file by giving its location, and the launcher works out the rest."));
    const b=el("button","btn","+ Add your first app"); b.onclick=()=>openForm(null); e.append(b);
    g.append(e); return;
  }
  S.apps.forEach(a=>{
    let cls="tile "+a.status;
    if(a.status==="exited" && !a.stopped && a.code!==0) cls+=" crashed";
    if(!a.exists && a.status!=="running") cls+=" missing";
    const t=el("div",cls); t.tabIndex=0; t.setAttribute("role","button");
    const st=el("div","st"); st.append(el("span",null,statusText(a)));
    if(a.status!=="idle"){ const ob=el("button","outbtn","Output"); ob.onclick=e=>{ e.stopPropagation(); selectLog(a.id); }; st.append(ob); }
    t.append(el("div","icon",(a.name[0]||"?").toUpperCase()), el("div","nm",a.name),
             el("div","sub",(a.interp||"no interpreter")+" "+a.file), st);
    const m=el("button","more","⋮"); m.setAttribute("aria-label","Edit "+a.name);
    m.onclick=e=>{ e.stopPropagation(); openForm(a); }; t.append(m);
    t.onclick=()=>tap(a);
    t.onkeydown=e=>{ if(e.key==="Enter"||e.key===" "){ e.preventDefault(); tap(a); } };
    g.append(t);
  });
}

/* ---------- output panel ---------- */
function renderLog(){
  document.body.classList.toggle("haslog", !!logId);
  const t=$("#logt"), pre=$("#pre");
  t.textContent="";
  const a=S.apps.find(x=>x.id===logId);
  if(!a || !logData){
    t.textContent="Output";
    $("#b_stop").style.display="none"; $("#b_open").style.display="none";
    if(!logId){ pre.className="hint"; pre.textContent="Tap an app to launch it. What it prints shows up here."; lastPre=""; }
    return;
  }
  pre.className="";
  const pill=el("span","pill");
  if(logData.status==="stopping"){ pill.textContent="closing…"; }
  else if(logData.status==="running"){ pill.textContent="running"; pill.classList.add("run"); }
  else if(logData.status==="exited"){
    if(logData.stopped) pill.textContent="stopped";
    else if(logData.code===0) pill.textContent="finished";
    else { pill.textContent="exit code "+logData.code; pill.classList.add("bad"); }
  } else pill.textContent="idle";
  t.append(a.name, pill);
  $("#b_stop").style.display = (logData.status==="running"||logData.status==="stopping") ? "" : "none";
  $("#b_stop").textContent = logData.status==="stopping" ? "Force stop" : "Stop";
  $("#b_open").style.display = (logData.status==="running" && logData.url) ? "" : "none";
  const txt=logData.lines.join("\n");
  if(txt!==lastPre){
    const near=pre.scrollHeight-pre.scrollTop-pre.clientHeight<60;
    pre.textContent=txt; lastPre=txt;
    if(near) pre.scrollTop=pre.scrollHeight;
  }
}

/* The address an app prints is opened exactly as printed. If it printed localhost or
   0.0.0.0, the address this page was opened on is used instead. */
function targetUrl(u){
  if(!u) return null;
  const lb=["localhost","127.0.0.1","0.0.0.0","[::]"];
  const host=lb.includes(u.host) ? location.hostname : u.host;
  return u.scheme+"://"+host+":"+u.port+u.path;
}
function closePend(id){ const p=pend[id]; if(p){ try{ if(p.w) p.w.close(); }catch(e){} delete pend[id]; } }
function selectLog(id){ if(logId!==id){ logId=id; logData=null; lastPre=""; $("#pre").textContent=""; } refresh(); }

async function refresh(){
  const s=await api("/api/state");
  if(s.apps){ const key=JSON.stringify(s); if(key!==lastKey){ lastKey=key; S=s; renderGrid(); } }
  const running=S.apps.filter(a=>a.status==="running"||a.status==="stopping").length;
  $("#b_stopall").style.display=running?"":"none";
  $("#b_stopall").textContent="Stop all"+(running>1?" ("+running+")":"");
  if(logId){ const l=await api("/api/log/"+logId); if(l.lines) logData=l; }
  for(const id of Object.keys(pend)){   // apps waiting for their address, each with its own tab
    const p=pend[id], l=(id===logId)?logData:await api("/api/log/"+id);
    if(!l || !l.lines) continue;
    const url=targetUrl(l.url);
    if(url){ if(p.w){ try{ p.w.location.href=url; }catch(e){} } delete pend[id]; }
    else if(l.status!=="running" || Date.now()-p.t>30000){ closePend(id); }
  }
  renderLog();
}

async function tap(a){
  if(logId!==a.id){ logId=a.id; logData=null; lastPre=""; $("#pre").textContent=""; }
  closePend(a.id);
  if(a.status==="running"||a.status==="stopping") await api("/api/stop/"+a.id,{});
  else {
    if(a.open){
      // open the tab inside the tap so popup blockers allow it; it is pointed at the app once the app prints its address
      let w=null; try{ w=window.open("","_blank"); }catch(e){}
      if(w){ try{ w.document.title="Starting "+a.name; w.document.body.style.cssText="background:#0b1a33;color:#f0cf7a;font:700 22px system-ui;padding:30px"; w.document.body.textContent="Starting "+a.name+"..."; }catch(e){} }
      pend[a.id]={w:w,t:Date.now()};
    }
    await api("/api/launch/"+a.id,{});
  }
  await refresh();
}

/* ---------- add / edit dialog ---------- */
function syncInterp(){
  const ext=normExt($("#f_ext").value), known=S.interpreters[ext];
  if(!interpTouched) $("#f_interp").value=known||"";
  const i=$("#f_interp").value.trim();
  $("#fhelp").textContent = !ext ? "" :
    (known && i===known ? "Known format, interpreter filled in for you." :
     known ? "Using a custom interpreter for this app." :
     "New format. Enter its interpreter once and it will be remembered.");
  updateCmd();
}
function updateCmd(){
  const i=$("#f_interp").value.trim()||"<interpreter>", f=$("#f_file").value.trim()||"<file>", a=$("#f_args").value.trim();
  const c=$("#cmd"); c.textContent="$ "+[i,f,a].filter(Boolean).join(" ");
  const folder=$("#f_folder").value.trim();
  c.append(el("small",null,folder?("runs in "+folder):"This is exactly what gets run."));
}
function schedProbe(){
  clearTimeout(probeTimer); const seq=++probeSeq;
  probeTimer=setTimeout(async()=>{
    const r=await api("/api/probe",{folder:$("#f_folder").value,file:$("#f_file").value});
    if(seq!==probeSeq) return;
    const c=$("#probe"); c.className="chip"; c.style.display="";
    if(r.state==="found"){ c.textContent="✓ File found"; c.classList.add("ok"); }
    else if(r.state==="missing"){ c.textContent="Folder found, but no file with that name"; c.classList.add("warn"); }
    else if(r.state==="badfolder"){ c.textContent="That folder doesn't exist"; c.classList.add("bad"); }
    else c.style.display="none";
  },300);
}
function onFile(){
  const ext=extOf($("#f_file").value);
  if(!fmtTouched && ext) $("#f_ext").value=ext;
  syncInterp(); schedProbe();
}
function splitIfFile(){ // a full path pasted into Location is split into folder + file name
  const v=$("#f_folder").value.trim();
  if(!$("#f_file").value.trim() && /[\/\\][^\/\\]+\.[A-Za-z0-9]+$/.test(v)){
    const i=Math.max(v.lastIndexOf("/"),v.lastIndexOf("\\"));
    $("#f_file").value=v.slice(i+1); $("#f_folder").value=v.slice(0,i)||"/";
  }
  onFile();
}
function openForm(a){
  editing=a||null; armed=false;
  $("#fm_title").textContent=a?"Edit app":"Add app";
  $("#f_folder").value=a?a.folder:""; $("#f_file").value=a?a.file:"";
  $("#f_ext").value=a?a.ext:""; $("#f_interp").value=a?a.interp:"";
  $("#f_args").value=a?a.args:""; $("#f_name").value=a?a.name:"";
  $("#f_open").checked=a?a.open:true; $("#f_err").textContent="";
  fmtTouched=false; openTouched=false;
  interpTouched=!!a && a.interp!==(S.interpreters[a.ext]||"");
  const d=$("#f_del"); d.style.display=a?"":"none"; d.textContent="Delete"; d.classList.remove("arm");
  $("#probe").style.display="none";
  syncInterp(); if(a) schedProbe();
  show("#m_form"); if(!a) $("#f_folder").focus();
}
async function saveForm(){
  const r=await api("/api/save",{
    id:editing?editing.id:null, name:$("#f_name").value, folder:$("#f_folder").value, file:$("#f_file").value,
    ext:normExt($("#f_ext").value), interp:$("#f_interp").value, args:$("#f_args").value,
    open:(editing||openTouched)?$("#f_open").checked:null});
  if(r.error){ $("#f_err").textContent=r.error; return; }
  hide("#m_form");
  if(r.learned) toast("Remembered "+r.learned+" → "+$("#f_interp").value.trim());
  lastKey=""; await refresh();
}
async function delForm(){
  const d=$("#f_del");
  if(!armed){ armed=true; d.textContent="Tap again to remove"; d.classList.add("arm"); return; }
  await api("/api/delete/"+editing.id,{});
  if(logId===editing.id){ logId=null; logData=null; }
  hide("#m_form"); lastKey=""; await refresh();
}

/* ---------- formats dialog ---------- */
function addFmtRow(ext,interp){
  const r=el("div","frow"), a=document.createElement("input"), b=document.createElement("input"), x=el("button","btn ghost","×");
  for(const i of [a,b]){ i.type="text"; i.autocomplete="off"; i.autocapitalize="off"; i.spellcheck=false; }
  a.placeholder=".ext"; b.placeholder="interpreter"; a.value=ext||""; b.value=interp||"";
  x.setAttribute("aria-label","Remove"); x.onclick=()=>r.remove();
  r.append(a,b,x); $("#frows").append(r);
}
function openFormats(){
  $("#frows").textContent="";
  Object.entries(S.interpreters).sort().forEach(([k,v])=>addFmtRow(k,v));
  show("#m_fmt");
}
async function saveFormats(){
  const map={};
  document.querySelectorAll("#frows .frow").forEach(r=>{ const i=r.querySelectorAll("input"); if(i[0].value.trim()&&i[1].value.trim()) map[i[0].value.trim()]=i[1].value.trim(); });
  await api("/api/formats",{map}); hide("#m_fmt"); lastKey=""; await refresh();
}

/* ---------- wiring ---------- */
$("#b_add").onclick=()=>openForm(null);
$("#b_fmt").onclick=openFormats;
$("#f_folder").addEventListener("input",()=>{ updateCmd(); schedProbe(); });
$("#f_folder").addEventListener("change",splitIfFile);
$("#f_folder").addEventListener("paste",()=>setTimeout(splitIfFile,0));
$("#f_file").addEventListener("input",onFile);
$("#f_ext").addEventListener("input",()=>{ fmtTouched=true; syncInterp(); });
$("#f_ext").addEventListener("change",()=>{ $("#f_ext").value=normExt($("#f_ext").value); syncInterp(); });
$("#f_interp").addEventListener("input",()=>{ interpTouched=$("#f_interp").value.trim()!==""; if(!interpTouched) syncInterp(); else { syncInterp(); } });
$("#f_args").addEventListener("input",updateCmd);
$("#f_open").addEventListener("change",()=>{ openTouched=true; });
$("#f_save").onclick=saveForm; $("#f_cancel").onclick=()=>hide("#m_form"); $("#f_del").onclick=delForm;
$("#fm_addrow").onclick=()=>addFmtRow("","");
$("#fm_save").onclick=saveFormats; $("#fm_cancel").onclick=()=>hide("#m_fmt");
$("#b_stop").onclick=async()=>{ if(logId) await api("/api/stop/"+logId,{}); refresh(); };
$("#b_stopall").onclick=async()=>{ await api("/api/stopall",{}); refresh(); };

let offArmed=false, offT=null;
function resetOff(){ offArmed=false; $("#b_off").textContent="⏻ Off"; $("#b_off").classList.remove("arm"); }
$("#b_off").onclick=async()=>{
  if(!offArmed){ offArmed=true; $("#b_off").textContent="Tap again to turn off"; $("#b_off").classList.add("arm"); offT=setTimeout(resetOff,4000); return; }
  clearTimeout(offT);
  const r=await api("/api/quit",{});
  if(!r.ok){ resetOff(); toast(r.error||"Couldn't turn it off"); return; }
  clearInterval(poll); Object.keys(pend).forEach(closePend);
  document.title="Launcher is off"; document.body.textContent="";
  const e=el("div","empty"); e.append(el("h2",null,"Launcher is off"), el("p",null,"Apps were asked to close (they get up to two minutes) and the launcher turns off once they have. To use it again, run python launcher.py."));
  document.body.append(e);
};
$("#b_close").onclick=()=>{ logId=null; logData=null; lastPre=""; renderLog(); };
$("#b_open").onclick=()=>{ const u=logData&&targetUrl(logData.url); if(u) window.open(u,"_blank"); };
document.querySelectorAll(".modal").forEach(m=>m.addEventListener("mousedown",e=>{ if(e.target===m) m.classList.remove("show"); }));
document.addEventListener("keydown",e=>{ if(e.key==="Escape") document.querySelectorAll(".modal.show").forEach(m=>m.classList.remove("show")); });

refresh(); const poll=setInterval(refresh,1500);
</script>
</body>
</html>
"""


def device_ips():
    """This device's own IPv4 addresses (not loopback)."""
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.append(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    for cmd in (["ip", "-4", "addr"], ["ifconfig"]):
        if shutil.which(cmd[0]):
            try:
                out = subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout
                ips += re.findall(r"inet (?:addr:)?(\d{1,3}(?:\.\d{1,3}){3})", out)
            except Exception:
                pass
    seen = []
    for i in ips:
        if not i.startswith(("127.", "0.", "169.254.")) and i not in seen:
            seen.append(i)
    return seen


def host_gateways():
    """On a Chromebook, Chrome runs on ChromeOS and reaches the Linux container through its
    gateway (100.115.x.1). That gateway is the same device, so it is allowed too."""
    if not shutil.which("ip"):
        return []
    try:
        out = subprocess.run(["ip", "route"], capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return []
    return [g for g in re.findall(r"default via (\d{1,3}(?:\.\d{1,3}){3})", out) if g.startswith("100.115.")]


def open_chrome(url):
    """Open url in Chrome: Android/Termux first, then Linux/ChromeOS."""
    am = shutil.which("am")
    if am:
        try:
            r = subprocess.run([am, "start", "-a", "android.intent.action.VIEW", "-d", url,
                                "-n", "com.android.chrome/com.google.android.apps.chrome.Main"],
                               capture_output=True, text=True, timeout=8)
            if r.returncode == 0 and "Error" not in (r.stdout + r.stderr):
                return True
        except Exception:
            pass
    for exe in ("termux-open-url", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "xdg-open"):
        p = shutil.which(exe)
        if p:
            try:
                subprocess.Popen([p, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
            except Exception:
                pass
    return False


def main():
    ap = argparse.ArgumentParser(description="App launcher with a phone-style HTML interface")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-open", action="store_true", help="don't open Chrome on start")
    ap.add_argument("--any", action="store_true", help="accept requests from any address (only if the device check blocks you)")
    args = ap.parse_args()
    global ALLOW_ANY, SRV
    ALLOW_ANY = args.any
    ips = device_ips()
    MY_IPS.update(ips)
    MY_IPS.update(host_gateways())
    # Listen on every address so the IP works, but requests are only accepted from this device itself.
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    except OSError as e:
        print(f"Can't start on port {args.port}: {e}\nTry another port: python launcher.py --port {args.port + 1}")
        sys.exit(1)
    SRV = srv
    host = ips[0] if ips else "localhost"
    url = f"http://{host}:{args.port}"
    print(f"Launcher running at {url}   (Ctrl+C to quit)")
    if not ips:
        print("Couldn't work out this device's IP, so localhost is used instead.")
    if not args.no_open and not open_chrome(url):
        print("Couldn't open Chrome automatically - open the address above yourself.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_running_and_wait()
        print("\nStopped.")


if __name__ == "__main__":
    main()
