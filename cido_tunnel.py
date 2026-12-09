import argparse, asyncio, base64, datetime, json, os, queue, re, sys, threading
import aiohttp, websockets
from websockets.exceptions import InvalidStatus

APP_NAME = "CIDO Tunnel"
DEFAULT_SERVER = "wss://cido.relaxdev.ru/ws/tunnel"
CONFIG_PATH = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "CIDO", "config.json")
_GUI = "--nogui" not in sys.argv
log_q = queue.Queue()

def log(msg):
    line = f"[{datetime.datetime.now():%H:%M:%S}] {msg}"
    if _GUI: log_q.put(("log", line))
    else: print(line)

def status(state):
    if _GUI: log_q.put(("status", state))

def validate(domain, key):
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.[0-9]{2,3}", domain or ""):
        return "Домен: реальный адрес из панели, например 3644kds.25"
    if not (key or "").startswith("cido_tunnel_") or len(key) < 24:
        return "Ключ: скопируйте Private Tunnel API Key из панели"
    return None

async def pump(ws, session, port):
    async for raw in ws:
        msg = json.loads(raw)
        if "request_id" not in msg:
            continue
        rid = msg["request_id"]
        url = f"http://127.0.0.1:{port}{msg['path']}"
        headers = {k: v for k, v in (msg.get("headers") or {}).items()
                   if k.lower() not in ("host", "content-length", "accept-encoding")}
        body = base64.b64decode(msg["body"]) if msg.get("body") else None
        log(f"➡️  {msg['method']} {msg['path']}")
        try:
            async with session.request(msg["method"], url, headers=headers, data=body, allow_redirects=True) as r:
                data = await r.read()
                resp = {"type": "response", "request_id": rid, "status": r.status,
                        "headers": dict(r.headers), "body": base64.b64encode(data).decode()}
        except Exception as e:
            resp = {"type": "response", "request_id": rid, "status": 502,
                    "headers": {"content-type": "text/plain; charset=utf-8"},
                    "body": base64.b64encode(f"CIDO local error: {e}".encode()).decode()}
        log(f"⬅️  {resp['status']} · {len(base64.b64decode(resp['body']))} байт")
        await ws.send(json.dumps(resp))

async def connect_loop(domain, key, port, server, stop_evt=None):
    async with aiohttp.ClientSession() as session:
        while not (stop_evt and stop_evt.is_set()):
            try:
                async with websockets.connect(server, max_size=16 * 1024 * 1024) as ws:
                    await ws.send(json.dumps({"type": "auth", "domain": domain, "key": key}))
                    hello = json.loads(await ws.recv())
                    if hello.get("type") != "auth_ok":
                        log(f"❌ Авторизация отклонена: {hello.get('error')}")
                        status("error"); return
                    log(f"✅ Туннель установлен: {domain} -> 127.0.0.1:{port}")
                    status("online")
                    await pump(ws, session, port)
            except asyncio.CancelledError:
                break
            except InvalidStatus as e:
                log(f"❌ Сервер отверг рукопожатие: HTTP {e.response.status_code}. Проверьте, что на RelaxDev задеплоена версия с туннелем.")
                status("error"); return
            except (websockets.ConnectionClosed, OSError) as e:
                if stop_evt and stop_evt.is_set(): break
                log(f"⚠️  Обрыв канала: {e}. Переподключение через 3 с…")
                status("reconnect")
                await asyncio.sleep(3)
    log("🔌 Туннель остановлен.")
    status("offline")

# ---------- КОНСОЛЬНЫЙ РЕЖИМ (--nogui) ----------
async def console_main():
    ap = argparse.ArgumentParser(description="CIDO reverse tunnel client (console mode)")
    ap.add_argument("--domain", required=True); ap.add_argument("--key", required=True)
    ap.add_argument("--port", type=int, required=True); ap.add_argument("--server", default=DEFAULT_SERVER)
    a = ap.parse_args()
    err = validate(a.domain, a.key)
    if err: sys.exit("❌ " + err)
    await connect_loop(a.domain, a.key, a.port, a.server)

# ---------- GUI ----------
class TunnelEngine:
    def __init__(self):
        self.thread = None; self.loop = None; self.stop_evt = None
    @property
    def running(self):
        return bool(self.thread and self.thread.is_alive())
    def start(self, domain, key, port, server):
        if self.running: return False
        self.stop_evt = threading.Event()
        self.thread = threading.Thread(target=self._run, args=(domain, key, port, server), daemon=True)
        self.thread.start(); return True
    def stop(self):
        if self.running and self.loop:
            self.stop_evt.set()
            self.loop.call_soon_threadsafe(self._cancel)
    def _cancel(self):
        for t in asyncio.all_tasks(self.loop): t.cancel()
    def _run(self, *args):
        asyncio.run(self._main(*args))
    async def _main(self, domain, key, port, server):
        self.loop = asyncio.get_running_loop()
        await connect_loop(domain, key, port, server, self.stop_evt)

def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f: return json.load(f)
    except Exception: return {}

def save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f: json.dump(cfg, f, ensure_ascii=False, indent=2)

class App:
    COLORS = {"offline": ("#8fa3bf", "⚪ Офлайн"), "connecting": ("#fbbf24", "🟡 Подключение…"),
              "online": ("#4ade80", "🟢 Онлайн"), "reconnect": ("#fbbf24", "🟡 Переподключение…"),
              "error": ("#f87171", "🔴 Ошибка")}
    def __init__(self, root):
        import tkinter as tk
        from tkinter import scrolledtext
        self.tk, self.scrolledtext = tk, scrolledtext
        self.root = root; self.engine = TunnelEngine(); self.tray = None
        root.title(APP_NAME); root.geometry("560x600"); root.minsize(480, 480)
        root.configure(bg="#0f172a"); root.protocol("WM_DELETE_WINDOW", self.on_close)
        cfg = load_config()
        pad = {"padx": 14, "pady": 4}
        tk.Label(root, text="CIDO TUNNEL", bg="#0f172a", fg="#22d3ee",
                 font=("Segoe UI", 18, "bold")).pack(pady=(14, 2))
        self.status_var = tk.StringVar(value="⚪ Офлайн")
        self.status_lbl = tk.Label(root, textvariable=self.status_var, bg="#0f172a",
                                   fg="#8fa3bf", font=("Segoe UI", 12, "bold")); self.status_lbl.pack()
        for attr, label, default, show in (
                ("e_domain", "Цифровой домен", cfg.get("domain", ""), None),
                ("e_key", "Private Tunnel API Key", cfg.get("key", ""), "*"),
                ("e_port", "Локальный порт", cfg.get("port", "8080"), None)):
            tk.Label(root, text=label, bg="#0f172a", fg="#8fa3bf", anchor="w",
                     font=("Segoe UI", 10)).pack(fill="x", **pad)
            e = tk.Entry(root, font=("Consolas", 11), show=show or "")
            e.insert(0, str(default)); setattr(self, attr, e); e.pack(fill="x", **pad)
        btns = tk.Frame(root, bg="#0f172a"); btns.pack(pady=8)
        self.btn_start = tk.Button(btns, text="▶ Запустить", width=16, bg="#22d3ee", fg="#04121a",
                                   font=("Segoe UI", 11, "bold"), relief="flat", command=self.on_start)
        self.btn_start.pack(side="left", padx=6)
        self.btn_stop = tk.Button(btns, text="■ Остановить", width=16, bg="#334155", fg="#e2e8f0",
                                  font=("Segoe UI", 11, "bold"), relief="flat", state="disabled", command=self.on_stop)
        self.btn_stop.pack(side="left", padx=6)
        tk.Label(root, text="Журнал событий", bg="#0f172a", fg="#8fa3bf", anchor="w",
                 font=("Segoe UI", 10)).pack(fill="x", **pad)
        self.log_box = scrolledtext.ScrolledText(root, height=14, bg="#0b1220", fg="#a5f3fc",
                                                 insertbackground="#a5f3fc", font=("Consolas", 9), state="disabled")
        self.log_box.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        self.set_status("offline")
        log("Клиент готов. Заполните поля и нажмите «Запустить».")
        self.poll()
    def poll(self):
        try:
            while True:
                kind, payload = log_q.get_nowait()
                if kind == "log":
                    self.log_box.configure(state="normal")
                    self.log_box.insert("end", payload + "\n"); self.log_box.see("end")
                    self.log_box.configure(state="disabled")
                else:
                    self.set_status(payload)
        except queue.Empty:
            pass
        self.root.after(150, self.poll)
    def set_status(self, state):
        color, text = self.COLORS.get(state, self.COLORS["offline"])
        self.status_var.set(text); self.status_lbl.configure(fg=color)
        running = state in ("online", "reconnect", "connecting")
        self.btn_start.configure(state="disabled" if running else "normal")
        self.btn_stop.configure(state="normal" if running else "disabled")
    def on_start(self):
        domain = self.e_domain.get().strip().lower(); key = self.e_key.get().strip(); port = self.e_port.get().strip()
        err = validate(domain, key)
        if err: log("❌ " + err); return
        if not port.isdigit(): log("❌ Порт: только цифры, например 8080"); return
        save_config({"domain": domain, "key": key, "port": port, "server": DEFAULT_SERVER})
        self.set_status("connecting")
        self.engine.start(domain, key, int(port), DEFAULT_SERVER)
    def on_stop(self):
        self.engine.stop()
    def on_close(self):
        self.root.withdraw()
        self.setup_tray()
        log("📥 Свёрнуто в системный трей — туннель продолжает работать.")
    def setup_tray(self):
        if self.tray: return
        import pystray
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (64, 64), "#0f172a")
        d = ImageDraw.Draw(img); d.ellipse([10, 10, 54, 54], fill="#22d3ee"); d.ellipse([24, 24, 40, 40], fill="#0f172a")
        self.tray = pystray.Icon("cido", img, APP_NAME, pystray.Menu(
            pystray.MenuItem("Открыть CIDO Tunnel", lambda i, it: self.root.after(0, self.root.deiconify), default=True),
            pystray.MenuItem("Остановить туннель", lambda i, it: self.engine.stop()),
            pystray.MenuItem("Выход", self.tray_quit)))
        threading.Thread(target=self.tray.run, daemon=True).start()
    def tray_quit(self, icon, item):
        self.engine.stop()
        if self.tray: self.tray.stop()
        self.root.after(0, self.root.destroy)

if __name__ == "__main__":
    if not _GUI:
        try: asyncio.run(console_main())
        except KeyboardInterrupt: print("\n🔌 Туннель остановлен владельцем.")
    else:
        import tkinter as tk
        root = tk.Tk()
        App(root)
        root.mainloop()