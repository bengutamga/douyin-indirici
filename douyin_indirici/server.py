"""Arayüzü sunan küçük yerel sunucu (sadece bu bilgisayardan erişilebilir)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

from . import APP_NAME, __version__, i18n, links, report
from .history import History
from .media import author_folder
from .i18n import msg
from .engine import MODE_HOT, MODE_LOGIN, MODE_PROFILE, MODE_RETRY, MODE_SINGLE, Engine, Job
from .paths import clean_settings, load_settings, save_settings


def resource_dir() -> Path:
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / "douyin_indirici"
    return Path(__file__).resolve().parent


class AppState:
    def __init__(self) -> None:
        self.engine = Engine()
        self.settings = load_settings()
        i18n.set_language(self.settings["lang"])
        self.last_poll = 0.0
        self.port = 0


def choose_folder_windows(initial: str) -> Optional[str]:
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "Add-Type -AssemblyName System.Windows.Forms;"
        "$o=New-Object System.Windows.Forms.Form -Property @{TopMost=$true;ShowInTaskbar=$false};"
        "$f=New-Object System.Windows.Forms.FolderBrowserDialog;"
        f"$f.Description={json.dumps(i18n.translate('server.folder_dialog_title'))};"
        "$f.ShowNewFolderButton=$true;"
        f"$f.SelectedPath={json.dumps(initial)};"
        "if($f.ShowDialog($o) -eq 'OK'){Write-Output $f.SelectedPath}"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, timeout=600,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        value = out.stdout.decode("utf-8", "replace").strip()
        return value or None
    except Exception:
        return None


def open_folder(path: str) -> bool:
    target = Path(path)
    while not target.exists() and target != target.parent:
        target = target.parent
    try:
        if sys.platform == "win32":
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
        return True
    except Exception:
        return False


def make_handler(state: AppState):
    index_path = resource_dir() / "ui" / "index.html"

    class Handler(BaseHTTPRequestHandler):
        server_version = "DouyinIndirici"

        def log_message(self, *args) -> None:  # sessiz
            pass

        # ---- güvenlik: sadece bu bilgisayardan, sadece bizim arayüzden
        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            return host in ("127.0.0.1", "localhost")

        def _origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True
            return origin.split("://", 1)[-1].split(":")[0] in ("127.0.0.1", "localhost")

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data: Any, code: int = 200) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _read_json(self) -> Dict[str, Any]:
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                raise ValueError("json bekleniyordu")
            length = int(self.headers.get("Content-Length") or 0)
            if length > 100_000:
                raise ValueError("too large")
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("invalid")
            return data

        def do_GET(self) -> None:
            if not self._host_ok():
                return self._send(403, b"forbidden", "text/plain")
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                try:
                    body = index_path.read_bytes()
                except OSError:
                    return self._send(500, b"index.html missing", "text/plain; charset=utf-8")
                return self._send(200, body, "text/html; charset=utf-8")
            if path == "/api/strings":
                lang = i18n.current_language()
                return self._json({"lang": lang, "setting": state.settings.get("lang", "auto"),
                                   "languages": i18n.available_languages(),
                                   "platform": "desktop", "strings": i18n.strings_for(lang)})
            if path == "/api/ping":
                return self._json({"app": "douyin-indirici", "version": __version__})
            if path == "/api/state":
                state.last_poll = time.monotonic()
                since = 0
                if "since=" in self.path:
                    try:
                        since = int(self.path.split("since=", 1)[1].split("&")[0])
                    except ValueError:
                        since = 0
                snap = state.engine.snapshot(since)
                snap["settings"] = state.settings
                snap["version"] = __version__
                snap["app_name"] = APP_NAME
                return self._json(snap)
            return self._send(404, b"not found", "text/plain")

        def do_POST(self) -> None:
            if not self._host_ok() or not self._origin_ok():
                return self._send(403, b"forbidden", "text/plain")
            try:
                data = self._read_json()
            except Exception:
                return self._json({"error": msg("server.bad_request").to_json()}, 400)
            path = self.path.split("?", 1)[0]

            if path == "/api/parse":
                return self._json(links.parse_for_ui(str(data.get("link") or "")))

            if path == "/api/settings":
                state.settings = clean_settings({**state.settings, **data})
                save_settings(state.settings)
                i18n.set_language(state.settings["lang"])
                return self._json({"settings": state.settings})

            if path == "/api/start":
                mode = data.get("mode")
                if mode not in (MODE_SINGLE, MODE_PROFILE, MODE_HOT):
                    return self._json({"error": msg("server.choose_mode").to_json()}, 400)
                state.settings = clean_settings({**state.settings, **(data.get("settings") or {})})
                save_settings(state.settings)
                link_text = str(data.get("link") or "")
                many = data.get("links")
                if not isinstance(many, list):
                    many = links.split_links(link_text)
                many = [str(x) for x in many][:500]
                error = state.engine.start(Job(link_text, mode, state.settings,
                                               # "yenileri indir" tek profilde de link kutusu boşken listeyle gelir
                                               links=many if len(many) > 1 or data.get("update") else [],
                                               update=bool(data.get("update"))))
                if error:
                    return self._json({"error": error.to_json()}, 400)
                return self._json({"ok": True})

            if path == "/api/login":
                error = state.engine.start(Job("", MODE_LOGIN, state.settings))
                if error:
                    return self._json({"error": error.to_json()}, 400)
                return self._json({"ok": True})

            if path == "/api/stop":
                state.engine.stop()
                return self._json({"ok": True})

            if path == "/api/pause":
                state.engine.pause()
                return self._json({"ok": True})

            if path == "/api/resume":
                state.engine.resume()
                return self._json({"ok": True})

            if path == "/api/retry":
                error = state.engine.start(Job("", MODE_RETRY, state.settings))
                if error:
                    return self._json({"error": error.to_json()}, 400)
                return self._json({"ok": True})

            if path == "/api/history-count":
                try:
                    h = History()
                    try:
                        n = h.count()
                    finally:
                        h.close()
                except Exception:
                    n = 0
                return self._json({"count": n})

            if path == "/api/history-list":
                try:
                    h = History()
                    try:
                        profiles = h.profiles()
                        scanned = {p["sec_uid"] for p in profiles if h.was_scanned(p["sec_uid"])}
                    finally:
                        h.close()
                except Exception:
                    profiles, scanned = [], set()
                out_root = Path(state.settings.get("out_dir") or "").expanduser()
                for p in profiles:
                    folder = out_root / author_folder(p["author"], p["sec_uid"])
                    p["folder"] = str(folder)
                    p["exists"] = folder.is_dir()
                    p["scanned"] = p["sec_uid"] in scanned
                return self._json({"profiles": profiles, "total": sum(p["count"] for p in profiles)})

            if path == "/api/history-forget":
                if state.engine.running:
                    return self._json({"error": msg("engine.already_running").to_json()}, 400)
                try:
                    h = History()
                    try:
                        n = h.forget(str(data.get("sec_uid") or ""))
                    finally:
                        h.close()
                except Exception as exc:
                    return self._json({"error": msg("engine.history_failed", error=str(exc)).to_json()}, 400)
                return self._json({"removed": n})

            if path == "/api/history-clear":
                if state.engine.running:
                    return self._json({"error": msg("engine.already_running").to_json()}, 400)
                try:
                    h = History()
                    try:
                        n = h.clear()
                    finally:
                        h.close()
                except Exception as exc:
                    return self._json({"error": msg("engine.history_failed", error=str(exc)).to_json()}, 400)
                return self._json({"message": msg("server.history_cleared", n=n).to_json(), "count": 0})

            if path == "/api/report":
                lang = i18n.current_language()
                info = [("Sürüm", __version__), ("Sistem", f"{sys.platform} · Python {sys.version.split()[0]}"),
                        ("Dil", lang)]
                text = report.build(info, state.settings, state.engine.snapshot(0), lang)
                return self._json({"text": text, "lines": text.count("\n")})

            if path == "/api/choose-folder":
                if sys.platform != "win32":
                    return self._json({"error": msg("server.no_folder_dialog").to_json()}, 400)
                chosen = choose_folder_windows(state.settings.get("out_dir", ""))
                if chosen:
                    state.settings = clean_settings({**state.settings, "out_dir": chosen})
                    save_settings(state.settings)
                return self._json({"settings": state.settings, "changed": bool(chosen)})

            if path == "/api/open-folder":
                target = str(data.get("path") or state.settings.get("out_dir") or "")
                if not target:
                    return self._json({"error": msg("server.no_folder").to_json()}, 400)
                if target == state.settings.get("out_dir"):
                    try:
                        Path(target).mkdir(parents=True, exist_ok=True)
                    except OSError:
                        pass
                return self._json({"ok": open_folder(target)})

            return self._json({"error": msg("server.unknown").to_json()}, 404)

    return Handler


def start_server(state: AppState, port: int = 0) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(state))
    server.daemon_threads = True
    state.port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
