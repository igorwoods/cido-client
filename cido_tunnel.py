import argparse, asyncio, base64, ctypes, datetime, json, os, queue, re, subprocess, sys, threading, urllib.request
import aiohttp, websockets
from websockets.exceptions import InvalidStatus

APP_NAME = "CIDO Tunnel"
APP_VERSION = "1.5.0"
UPDATE_API = "https://api.github.com/repos/igorwoods/cido-client/releases/latest"
DEFAULT_SERVER = "wss://cido.relaxdev.ru/ws/tunnel"
CONFIG_PATH = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "CIDO", "config.json")
_GUI = "--nogui" not in sys.argv
log_q = queue.Queue()
BG, PANEL, ACCENT, TEXT, MUTED = "#0f172a", "#16233a", "#22d3ee", "#e8eef7", "#8fa3bf"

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
        return "Ключ: скопируйте Private Tunnel API Key из панели (кнопка 📋 вставит сама)"
    return None

def ver_tuple(s):
    nums = re.findall(r"\d+", s or "")
    return tuple(int(x) for x in (nums + ["0", "0", "0"])[:3])

def fetch_release():
    req = urllib.request.Request(UPDATE_API, headers={"User-Agent": "CIDO-Tunnel-Updater", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.load(r)
    tag = data.get("tag_name", "")
    url = next((a.get("browser_download_url") for a in data.get("assets", [])
                if a.get("name", "").lower().endswith(".exe")), None)
    return tag, url

def apply_update(url):
    tmpdir = os.environ.get("TEMP", os.path.expanduser("~"))
    tmp = os.path.join(tmpdir, "cido_tunnel_new.exe")
    urllib.request.urlretrieve(url, tmp)
    exe = sys.executable
    bat = os.path.join(tmpdir, "cido_update.bat")
    with open(bat, "w", encoding="utf-8") as f:
        f.write('@echo off\r\ntimeout /t 2 /nobreak >nul\r\nmove /Y "%s" "%s"\r\nstart "" "%s"\r\ndel "%%~f0"\r\n' % (tmp, exe, exe))
    subprocess.Popen(["cmd.exe", "/c", bat], creationflags=0x00000008)
    os._exit(0)

async def pump(ws, session, port):
    tasks = set()
    poll_chains = {}

    async def handle(msg):
        rid = msg["request_id"]
        url = f"http://127.0.0.1:{port}{msg['path']}"
        headers = {k: v for k, v in (msg.get("headers") or {}).items()
                   if k.lower() not in ("host", "content-length", "accept-encoding")}
        body = base64.b64decode(msg["body"]) if msg.get("body") else None
        log(f"➡️  {msg['method']} {msg['path']}")
        try:
            async with session.request(msg["method"], url, headers=headers, data=body,
                                       allow_redirects=True, timeout=aiohttp.ClientTimeout(total=55)) as r:
                data = await r.read()
                resp = {"type": "response", "request_id": rid, "status": r.status,
                        "headers": dict(r.headers), "body": base64.b64encode(data).decode()}
        except Exception as e:
            resp = {"type": "response", "request_id": rid, "status": 502,
                    "headers": {"content-type": "text/plain; charset=utf-8"},
                    "body": base64.b64encode(f"CIDO local error: {e}".encode()).decode()}
        log(f"⬅️  {resp['status']} · {len(base64.b64decode(resp['body']))} байт")
        await ws.send(json.dumps(resp))

    async for raw in ws:
        msg = json.loads(raw)
        if "request_id" not in msg:
            continue
        path = msg.get("path", "")
        m = re.search(r"[?&]sid=([^&]+)", path)
        if msg.get("method") == "GET" and "transport=polling" in path and m:
            sid = m.group(1)
            prev = poll_chains.get(sid)
            async def chained(msg=msg, prev=prev):
                if prev:
                    try: await prev
                    except Exception: pass
                await handle(msg)
            t = asyncio.create_task(chained())
            poll_chains[sid] = t
        else:
            t = asyncio.create_task(handle(msg))
        tasks.add(t)
        t.add_done_callback(tasks.discard)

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
                log(f"❌ Сервер отверг рукопожатие: HTTP {e.response.status_code}. Проверьте деплой сервера.")
                status("error"); return
            except (websockets.ConnectionClosed, OSError) as e:
                if stop_evt and stop_evt.is_set(): break
                log(f"⚠️  Обрыв канала: {e}. Переподключение через 3 с…")
                status("reconnect")
                await asyncio.sleep(3)
    log("🔌 Туннель остановлен.")
    status("offline")

async def console_main():
    ap = argparse.ArgumentParser(description="CIDO reverse tunnel client (console mode)")
    ap.add_argument("--domain", required=True); ap.add_argument("--key", required=True)
    ap.add_argument("--port", type=int, required=True); ap.add_argument("--server", default=DEFAULT_SERVER)
    a = ap.parse_args()
    err = validate(a.domain, a.key)
    if err: sys.exit("❌ " + err)
    await connect_loop(a.domain, a.key, a.port, a.server)

def enable_dpi():
    try: ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try: ctypes.windll.user32.SetProcessDPIAware()
        except Exception: pass

def build_theme(root):
    from tkinter import ttk
    style = ttk.Style(root)
    try: style.theme_use("clam")
    except Exception: pass
    style.configure(".", background=BG, foreground=TEXT, borderwidth=0)
    style.configure("TFrame", background=BG)
    style.configure("Card.TFrame", background=PANEL)
    style.configure("TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 10))
    style.configure("Card.TLabel", background=PANEL, foreground=MUTED, font=("Segoe UI", 10))
    style.configure("Title.TLabel", background=BG, foreground=ACCENT, font=("Segoe UI", 16, "bold"))
    style.configure("Status.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 11, "bold"))
    style.configure("TEntry", fieldbackground="#0b1220", foreground=TEXT, insertcolor=TEXT, padding=8, font=("Consolas", 11), borderwidth=1)
    style.map("TEntry", bordercolor=[("focus", ACCENT)])
    style.configure("Accent.TButton", background=ACCENT, foreground="#04121a", font=("Segoe UI", 11, "bold"), padding=10)
    style.map("Accent.TButton", background=[("active", "#67e8f9"), ("disabled", "#334155")], foreground=[("disabled", "#8fa3bf")])
    style.configure("Ghost.TButton", background=PANEL, foreground=TEXT, font=("Segoe UI", 10), padding=8)
    style.map("Ghost.TButton", background=[("active", "#22334f"), ("disabled", "#101a2c")], foreground=[("disabled", "#5c7089")])

def add_entry_menu(widget, root):
    import tkinter as tk
    menu = tk.Menu(root, tearoff=0, bg=PANEL, fg=TEXT, activebackground=ACCENT, activeforeground="#04121a", font=("Segoe UI", 10))
    menu.add_command(label="Вырезать", command=lambda: widget.event_generate("<<Cut>>"))
    menu.add_command(label="Копировать", command=lambda: widget.event_generate("<<Copy>>"))
    menu.add_command(label="Вставить", command=lambda: widget.event_generate("<<Paste>>"))
    menu.add_separator()
    menu.add_command(label="Очистить", command=lambda: widget.delete(0, "end"))
    widget.bind("<Button-3>", lambda e: menu.tk_popup(e.x_root, e.y_root))

class TunnelEngine:
    def __init__(self):
        self.thread = None; self.loop = None; self.stop_evt = None
    @property
    def running(self): return bool(self.thread and self.thread.is_alive())
    def start(self, domain, key, port, server):
        if self.running: return False
        self.stop_evt = threading.Event()
        self.thread = threading.Thread(target=self._run, args=(domain, key, port, server), daemon=True)
        self.thread.start(); return True
    def stop(self):
        if self.running and self.loop:
            self.stop_evt.set(); self.loop.call_soon_threadsafe(self._cancel)
    def _cancel(self):
        for t in asyncio.all_tasks(self.loop): t.cancel()
    def _run(self, *args): asyncio.run(self._main(*args))
    async def _main(self, *args):
        self.loop = asyncio.get_running_loop()
        await connect_loop(*args, self.stop_evt)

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
        from tkinter import ttk, scrolledtext
        self.tk, self.ttk = tk, ttk
        self.root = root; self.engine = TunnelEngine(); self.tray = None; self.key_visible = False
        build_theme(root)
        root.title(f"{APP_NAME} {APP_VERSION}")
        root.geometry("620x680"); root.minsize(540, 560)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        outer = ttk.Frame(root); outer.pack(fill="both", expand=True, padx=18, pady=14)
        ttk.Label(outer, text="CIDO TUNNEL", style="Title.TLabel").pack(anchor="w")
        ttk.Label(outer, text=f"Обратный туннель локального сервера в сеть CIDO · v{APP_VERSION}").pack(anchor="w", pady=(2, 8))
        self.status_var = tk.StringVar(value="⚪ Офлайн")
        self.status_lbl = ttk.Label(outer, textvariable=self.status_var, style="Status.TLabel")
        self.status_lbl.pack(anchor="w")
        card = ttk.Frame(outer, style="Card.TFrame"); card.pack(fill="x", pady=10)
        cfg = load_config()
        ttk.Label(card, text="Цифровой домен", style="Card.TLabel").pack(anchor="w", padx=14, pady=(12, 2))
        self.e_domain = ttk.Entry(card); self.e_domain.pack(fill="x", padx=14)
        self.e_domain.insert(0, cfg.get("domain", ""))
        ttk.Label(card, text="Private Tunnel API Key", style="Card.TLabel").pack(anchor="w", padx=14, pady=(10, 2))
        krow = ttk.Frame(card, style="Card.TFrame"); krow.pack(fill="x", padx=14)
        self.e_key = ttk.Entry(krow, show="*"); self.e_key.pack(side="left", fill="x", expand=True)
        self.e_key.insert(0, cfg.get("key", ""))
        ttk.Button(krow, text="📋", width=4, style="Ghost.TButton", command=self.paste_smart).pack(side="left", padx=(6, 0))
        self.btn_eye = ttk.Button(krow, text="👁", width=4, style="Ghost.TButton", command=self.toggle_key)
        self.btn_eye.pack(side="left", padx=(4, 0))
        ttk.Label(card, text="Локальный порт", style="Card.TLabel").pack(anchor="w", padx=14, pady=(10, 2))
        self.e_port = ttk.Entry(card); self.e_port.pack(fill="x", padx=14, pady=(0, 14))
        self.e_port.insert(0, str(cfg.get("port", "8080")))
        for w in (self.e_domain, self.e_key, self.e_port):
            add_entry_menu(w, root)
            w.bind("<<Paste>>", lambda e, w=w: root.after(20, lambda: self._clean(w)))
        btns = ttk.Frame(outer); btns.pack(fill="x")
        self.btn_start = ttk.Button(btns, text="▶  Запустить", style="Accent.TButton", command=self.on_start)
        self.btn_start.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.btn_stop = ttk.Button(btns, text="■  Остановить", style="Ghost.TButton", state="disabled", command=self.on_stop)
        self.btn_stop.pack(side="left", fill="x", expand=True)
        lrow = ttk.Frame(outer); lrow.pack(fill="x", pady=(12, 2))
        ttk.Label(lrow, text="Журнал событий").pack(side="left")
        ttk.Button(lrow, text="📋 Копировать лог", style="Ghost.TButton", command=self.copy_log).pack(side="right")
        self.log_box = scrolledtext.ScrolledText(root, height=12, bg="#0b1220", fg="#a5f3cf",
                                                 insertbackground="#a5f3fc", font=("Consolas", 9),
                                                 relief="flat", highlightthickness=1, highlightbackground="#22334f")
        self.log_box.pack(fill="both", expand=True, padx=18, pady=(0, 14))
        self.log_box.bind("<Key>", lambda e: None if (e.state & 0x4 and e.keysym.lower() in ("c", "a")) else "break")
        lm = tk.Menu(root, tearoff=0, bg=PANEL, fg=TEXT, activebackground=ACCENT, activeforeground="#04121a")
        lm.add_command(label="Копировать выделенное", command=lambda: self.log_box.event_generate("<<Copy>>"))
        lm.add_command(label="Выделить всё", command=lambda: self.log_box.tag_add("sel", "1.0", "end"))
        lm.add_command(label="Очистить журнал", command=lambda: self.log_box.delete("1.0", "end"))
        self.log_box.bind("<Button-3>", lambda e: lm.tk_popup(e.x_root, e.y_root))
        for tag, color in (("err", "#f87171"), ("warn", "#fbbf24"), ("ok", "#4ade80"), ("req", "#7dd3fc")):
            self.log_box.tag_configure(tag, foreground=color)
        self.set_status("offline")
        log("Клиент готов. Скопируйте команду запуска в панели и нажмите 📋 — поля заполнятся сами.")
        self.poll()
        self.check_update(silent=True)
    def _clean(self, w):
        v = re.sub(r"\s+", "", w.get())
        w.delete(0, "end"); w.insert(0, v)
    def copy_log(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.log_box.get("1.0", "end"))
        log("📋 Журнал скопирован в буфер обмена.")
    def poll(self):
        try:
            while True:
                kind, payload = log_q.get_nowait()
                if kind == "log":
                    tag = ("err" if "❌" in payload else "warn" if "⚠️" in payload
                           else "ok" if "✅" in payload else "req" if ("➡️" in payload or "⬅️" in payload) else "")
                    self.log_box.insert("end", payload + "\n", tag)
                    self.log_box.see("end")
                else:
                    self.set_status(payload)
        except queue.Empty:
            pass
        self.root.after(150, self.poll)
    def set_status(self, state):
        color, text = self.COLORS.get(state, self.COLORS["offline"])
        self.status_var.set(text); self.status_lbl.configure(foreground=color)
        running = state in ("online", "reconnect", "connecting")
        self.btn_start.configure(state="disabled" if running else "normal")
        self.btn_stop.configure(state="normal" if running else "disabled")
    def paste_smart(self):
        try: raw = self.root.clipboard_get()
        except Exception:
            log("❌ Буфер обмена недоступен."); return
        raw = raw.strip(); filled = []
        m = re.search(r"--domain\s+([A-Za-z0-9.\-]+)", raw)
        if m: self.e_domain.delete(0, "end"); self.e_domain.insert(0, m.group(1).lower()); filled.append("домен")
        mk = re.search(r"--key\s+(\S+)", raw) or re.search(r"(cido_tunnel_[A-Za-z0-9_\-]+)", raw)
        if mk: self.e_key.delete(0, "end"); self.e_key.insert(0, mk.group(1)); filled.append("ключ")
        m = re.search(r"--port\s+(\d+)", raw)
        if m: self.e_port.delete(0, "end"); self.e_port.insert(0, m.group(1)); filled.append("порт")
        if filled: log("📋 Из буфера заполнено: " + ", ".join(filled) + ".")
        else: log("❌ В буфере не найдено ни ключа, ни команды запуска.")
    def toggle_key(self):
        self.key_visible = not self.key_visible
        self.e_key.configure(show="" if self.key_visible else "*")
        self.btn_eye.configure(text="🙈" if self.key_visible else "👁")
    def on_start(self):
        domain = self.e_domain.get().strip().lower()
        key = re.sub(r"\s+", "", self.e_key.get())
        port = self.e_port.get().strip()
        err = validate(domain, key)
        if err: log("❌ " + err); return
        if not port.isdigit(): log("❌ Порт: только цифры, например 8080"); return
        save_config({"domain": domain, "key": key, "port": port, "server": DEFAULT_SERVER})
        self.set_status("connecting")
        self.engine.start(domain, key, int(port), DEFAULT_SERVER)
    def on_stop(self): self.engine.stop()
    # ----- ОБНОВЛЕНИЯ -----
    def check_update(self, silent=False):
        def work():
            try: tag, url = fetch_release()
            except Exception as e:
                if not silent: log(f"⚠️ Не удалось проверить обновления: {e}")
                return
            if not url: return
            if ver_tuple(tag) > ver_tuple(APP_VERSION):
                self.root.after(0, lambda: self.show_update(tag, url))
            elif not silent:
                log(f"✅ Актуальная версия {APP_VERSION}")
        threading.Thread(target=work, daemon=True).start()
    def show_update(self, tag, url):
        import tkinter as tk
        from tkinter import ttk
        forced = ver_tuple(tag)[0] > ver_tuple(APP_VERSION)[0]
        win = tk.Toplevel(self.root); win.title("Обновление CIDO Tunnel")
        win.configure(bg=BG); win.geometry("460x220"); win.transient(self.root); win.grab_set()
        if forced: win.protocol("WM_DELETE_WINDOW", lambda: None)
        ttk.Label(win, text="Доступна новая версия", style="Title.TLabel").pack(pady=(18, 4))
        ttk.Label(win, text=f"Установлена {APP_VERSION}, доступна {tag}." + (" Обновление обязательно." if forced else ""),
                  style="TLabel").pack()
        row = ttk.Frame(win); row.pack(pady=18)
        def do_update():
            log(f"⬇️ Скачиваю {tag} и обновляю файл на месте…")
            win.destroy()
            threading.Thread(target=lambda: self._apply(url), daemon=True).start()
        ttk.Button(row, text="⬇ Обновить сейчас", style="Accent.TButton", command=do_update).pack(side="left", padx=6)
        if not forced:
            ttk.Button(row, text="Позже", style="Ghost.TButton", command=win.destroy).pack(side="left", padx=6)
    def _apply(self, url):
        try:
            if not getattr(sys, "frozen", False):
                log("⚠️ Запуск из исходников: самообновление недоступно, скачайте exe из Releases."); return
            apply_update(url)
        except Exception as e:
            log(f"❌ Обновление не удалось: {e}")
    # ----- ТРЕЙ -----
    def on_close(self):
        self.root.withdraw(); self.setup_tray()
        log("📥 Свёрнуто в системный трей — туннель продолжает работать.")
    def setup_tray(self):
        if self.tray: return
        import pystray
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (64, 64), "#0f172a")
        d = ImageDraw.Draw(img); d.ellipse([10, 10, 54, 54], fill="#22d3ee"); d.ellipse([24, 24, 40, 40], fill="#0f172a")
        self.tray = pystray.Icon("cido", img, APP_NAME, pystray.Menu(
            pystray.MenuItem("Открыть CIDO Tunnel", lambda i, it: self.root.after(0, self.root.deiconify), default=True),
            pystray.MenuItem("Проверить обновления", lambda i, it: self.check_update(silent=False)),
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
        enable_dpi()
        import tkinter as tk
        root = tk.Tk()
        App(root)
        root.mainloop()