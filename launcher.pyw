# launcher.pyw
# MediaServer Manager
#
# Управляет:
#   - main.py (FastAPI/MediaServer)
#   - cloudflared Quick Tunnel
#   - живыми логами
#   - системным треем
#   - автозапуском Windows
#
# Рекомендуемая структура:
# MediaServer/
#   main.py
#   launcher.pyw
#   cloudflared.exe        <- можно положить сюда
#   ...
#
# Установка:
#   pip install -r requirements.txt
#
# Запуск:
#   двойной клик по launcher.pyw
#
# ВАЖНО:
# Quick Tunnel не требует отдельного окна/консоли и обычно не требует запуска
# от администратора. Если cloudflared уже установлен и находится в PATH,
# программа найдёт его автоматически. Если нет — положи cloudflared.exe
# рядом с launcher.pyw.

import os
import sys
import re
import json
import socket
import time
import queue
import random
import signal
import shutil
import subprocess
import threading
import traceback
import webbrowser
import winreg
from collections import deque
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal, QObject
from PySide6.QtGui import QAction, QIcon, QPixmap, QPainter, QColor, QFont
from PySide6.QtWidgets import (
    QApplication, QWidget, QMainWindow, QLabel, QPushButton, QLineEdit,
    QVBoxLayout, QHBoxLayout, QGridLayout, QFrame, QTextEdit, QMessageBox,
    QSystemTrayIcon, QMenu, QCheckBox, QGroupBox, QSizePolicy, QSpacerItem
)

# ============================================================
# НАСТРОЙКИ
# ============================================================

APP_NAME = "MediaServer Manager"

SERVER_SCRIPT = "main.py"
SERVER_HOST = "127.0.0.1"
# Порт тестовой ветки (E:\anime-site). Оригинал (F:\сайт) живёт на 8000 и
# запускается собственным launcher.pyw — так обе версии могут работать
# одновременно и не мешают друг другу.
SERVER_PORT = int(os.getenv("MS_PORT", "8001"))
SERVER_URL = f"http://{SERVER_HOST}:{SERVER_PORT}"

# Если cloudflared.exe лежит рядом с launcher.pyw — используется он.
# Иначе ищется в PATH.
CLOUDFLARED_LOCAL = "cloudflared.exe"

# Публикация адреса туннеля на сайт GitHub Pages:
# при получении новой ссылки туннеляlauncher сам обновит api-url.json
# в репозитории и запушит. Файл фронт читает при загрузке.
PAGES_REPO_DIR = r"E:\anime-site-pages"
PAGES_API_FILENAME = "api-url.json"
SITE_URL = "https://cha3er.github.io"

# Режим туннеля для бэкенда: CORS + кросс-доменные cookie для Pages.
TUNNEL_ORIGIN = "https://cha3er.github.io"

MAX_LOG_LINES = 3000

AUTOSTART_SERVER = True
AUTOSTART_CLOUDFLARE = True
START_MINIMIZED = False
AUTO_RECOVER = True

RECOVER_DELAY = 5

# Quick Tunnel иногда не успевает получить адрес у api.trycloudflare.com
# (context deadline exceeded) — это почти всегда временный сбой сети/провайдера.
# Перезапускаем туннель с экспоненциально растущей паузой, чтобы не долбить
# API каждые 5 секунд и не усугублять блокировку.
CLOUDFLARE_MAX_RECOVER_DELAY = 60

# ============================================================
# ПУТИ
# ============================================================

def base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE_DIR = base_dir()
SERVER_SCRIPT_PATH = BASE_DIR / SERVER_SCRIPT
LOCAL_CLOUDFLARED = BASE_DIR / CLOUDFLARED_LOCAL
ICON_PATH = BASE_DIR / "favicon.ico"
SVG_ICON_PATH = BASE_DIR / "favicon.svg"

# ============================================================
# СЛУЖЕБНОЕ
# ============================================================

def crash_log(text: str):
    try:
        (BASE_DIR / "manager_crash.log").write_text(text, encoding="utf-8")
    except Exception:
        pass


def find_cloudflared():
    """Ищет cloudflared рядом с приложением и в PATH."""
    candidates = [
        LOCAL_CLOUDFLARED,
        BASE_DIR / "cloudflared-windows-amd64.exe",
        BASE_DIR / "cloudflared-windows-386.exe",
    ]

    for p in candidates:
        if p.exists():
            return str(p)

    found = shutil.which("cloudflared")
    if found:
        return found

    return None


def is_windows():
    return sys.platform.startswith("win")


def hidden_creationflags():
    if not is_windows():
        return 0
    return 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP


def enable_windows_autostart(enabled: bool):
    """Автозапуск без администратора через HKCU\\Run."""
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    value_name = "MediaServerManager"

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            key_path,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            if enabled:
                if getattr(sys, "frozen", False):
                    command = f'"{sys.executable}"'
                else:
                    # pythonw.exe + launcher.pyw
                    pythonw = Path(sys.executable)
                    if pythonw.name.lower() == "python.exe":
                        pythonw = pythonw.with_name("pythonw.exe")
                    command = f'"{pythonw}" "{Path(__file__).resolve()}"'
                winreg.SetValueEx(value_name, 0, winreg.REG_SZ, command)
            else:
                try:
                    winreg.DeleteValue(key, value_name)
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False


def is_windows_autostart_enabled():
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_READ,
        ) as key:
            winreg.QueryValueEx(key, "MediaServerManager")
        return True
    except Exception:
        return False


# ============================================================
# ИКОНКИ
# ============================================================

def make_status_icon(state="stopped", size=64):
    """Простая иконка для трея, не требует внешних файлов."""
    pix = QPixmap(size, size)
    pix.fill(Qt.transparent)

    painter = QPainter(pix)
    painter.setRenderHint(QPainter.Antialiasing)

    colors = {
        "running": QColor("#2ecc71"),
        "partial": QColor("#f39c12"),
        "stopped": QColor("#7f8c8d"),
        "error": QColor("#e74c3c"),
    }

    color = colors.get(state, colors["stopped"])

    painter.setBrush(color)
    painter.setPen(Qt.NoPen)
    painter.drawEllipse(4, 4, size - 8, size - 8)

    painter.setBrush(QColor("#ffffff"))

    if state == "running":
        painter.drawRect(22, 22, 20, 20)
    elif state == "partial":
        points = [
            (32, 16),
            (45, 32),
            (32, 48),
            (19, 32),
        ]
        from PySide6.QtGui import QPolygon
        from PySide6.QtCore import QPoint
        painter.drawPolygon(QPolygon([QPoint(x, y) for x, y in points]))
    elif state == "error":
        painter.setPen(QColor("#ffffff"))
        painter.setFont(QFont("Segoe UI", 26, QFont.Bold))
        painter.drawText(0, 7, size, size - 7, Qt.AlignCenter, "!")
    else:
        from PySide6.QtGui import QPolygon
        from PySide6.QtCore import QPoint
        painter.drawPolygon(
            QPolygon([
                QPoint(27, 20),
                QPoint(27, 44),
                QPoint(44, 32),
            ])
        )

    painter.end()
    return QIcon(pix)


def load_app_icon():
    if ICON_PATH.exists():
        icon = QIcon(str(ICON_PATH))
        if not icon.isNull():
            return icon

    if SVG_ICON_PATH.exists():
        icon = QIcon(str(SVG_ICON_PATH))
        if not icon.isNull():
            return icon

    return make_status_icon("stopped")


# ============================================================
# SIGNALS
# ============================================================

class LogSignals(QObject):
    line = Signal(str, str)  # source, text
    process_state = Signal(str, bool, int)  # source, running, returncode
    public_url = Signal(str)
    publish_state = Signal(str, bool)  # текст статуса публикации, успех
    error = Signal(str)


# ============================================================
# PROCESS MANAGER
# ============================================================

class ProcessManager:
    def __init__(self, signals: LogSignals):
        self.signals = signals

        self.server_process = None
        self.cloudflare_process = None

        self.server_manual_stop = False
        self.cloudflare_manual_stop = False

        self.cloudflare_url = ""
        self.last_published_url = ""
        # Автопубликация ссылки API (api-url.json) — управляется чекбоксом в UI.
        self.auto_publish = True

        self.log_history = deque(maxlen=MAX_LOG_LINES)
        self.log_lock = threading.Lock()

        self.recovery_server_timer = None
        self.recovery_cloudflare_timer = None

        # Счётчик неудачных запусков туннеля подряд (для backoff).
        self.cloudflare_restart_attempts = 0
        self._quick_tunnel_hint_shown = False

    # --------------------------------------------------------
    # ЛОГИ
    # --------------------------------------------------------

    def log(self, source, text):
        line = f"[{source}] {text}"
        with self.log_lock:
            self.log_history.append(line)
        self.signals.line.emit(source, text)

    def get_logs(self):
        with self.log_lock:
            return list(self.log_history)

    # --------------------------------------------------------
    # СОСТОЯНИЕ
    # --------------------------------------------------------

    def server_running(self):
        return (
            self.server_process is not None
            and self.server_process.poll() is None
        )

    def server_port_busy(self):
        """Порт занят даже если процесс-сервер запущен вне менеджера."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            return s.connect_ex((SERVER_HOST, SERVER_PORT)) == 0

    def cloudflare_running(self):
        return (
            self.cloudflare_process is not None
            and self.cloudflare_process.poll() is None
        )

    # --------------------------------------------------------
    # ЧТЕНИЕ STDOUT
    # --------------------------------------------------------

    def _read_stream(self, proc, source):
        stream = proc.stdout

        try:
            for raw in iter(stream.readline, b""):
                if not raw:
                    break

                try:
                    text = raw.decode("utf-8", errors="replace").rstrip()
                except Exception:
                    text = str(raw).rstrip()

                if not text:
                    continue

                self.log(source, text)

                if source == "CLOUDFLARE":
                    self._detect_cloudflare_url(text)

                    # Отдельная подсказка для самой частой ошибки Quick Tunnel:
                    # запрос к api.trycloudflare.com не уложился в таймаут.
                    if (
                        "failed to request quick Tunnel" in text
                        and not self._quick_tunnel_hint_shown
                    ):
                        self._quick_tunnel_hint_shown = True
                        self.log(
                            "LAUNCHER",
                            "Cloudflare не выдал адрес туннеля (таймаут "
                            "api.trycloudflare.com). Обычно это временный сбой "
                            "сети/провайдера, VPN или прокси. Повторю попытку "
                            "автоматически.",
                        )

        except Exception as e:
            self.log(source, f"Ошибка чтения вывода: {e}")
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _detect_cloudflare_url(self, text):
        # Cloudflare печатает ссылку вида:
        # https://word-word-word-word.trycloudflare.com
        # ВАЖНО: не матчим api.trycloudflare.com из текста ошибок
        # ("failed to request quick Tunnel: Post https://api.trycloudflare.com")
        # — иначе в Pages публикуется мусор. Настоящий адрес туннеля
        # всегда содержит дефисы в поддомене.
        match = re.search(
            r"https://[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)+\.trycloudflare\.com",
            text,
            re.IGNORECASE,
        )

        if not match:
            return

        url = match.group(0).rstrip(".,);]")

        if url != self.cloudflare_url:
            self.cloudflare_url = url
            # Туннель поднялся — сбрасываем backoff автовосстановления.
            self.cloudflare_restart_attempts = 0
            self.signals.public_url.emit(url)
            self.log("LAUNCHER", f"Публичная ссылка получена: {url}")

            # Автопубликация адреса API на GitHub Pages (в фоне).
            if self.auto_publish and url != self.last_published_url:
                threading.Thread(
                    target=self.publish_url,
                    args=(url,),
                    daemon=True,
                ).start()

    # --------------------------------------------------------
    # ПУБЛИКАЦИЯ ССЫЛКИ API НА GITHUB PAGES
    # --------------------------------------------------------

    def publish_url(self, url):
        """Обновляет api-url.json в репозитории Pages и пушит в GitHub."""
        repo = Path(PAGES_REPO_DIR)
        api_file = repo / PAGES_API_FILENAME

        if not repo.exists():
            self.log(
                "ERROR",
                f"Репозиторий Pages не найден: {repo} — ссылка не опубликована."
            )
            self.signals.publish_state.emit(
                "Репозиторий Pages не найден", False
            )
            return

        self.signals.publish_state.emit("Публикую адрес API на сайт…", False)

        # git может отсутствовать в PATH (например, после переустановки
        # Windows или при запуске из-под устаревшей переменной окружения) —
        # тогда ищем его в стандартной папке установки Git for Windows.
        git_exe = shutil.which("git") or r"C:\Program Files\Git\cmd\git.exe"
        if not Path(git_exe).exists():
            self.log("ERROR", f"git не найден: {git_exe}")

        try:
            payload = json.dumps(
                {
                    "api": url,
                    "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
                },
                ensure_ascii=False,
                indent=2,
            )
            api_file.write_text(payload, encoding="utf-8")
            self.log("PAGES", f"api-url.json обновлён: {url}")

            def _run_git(*args):
                result = subprocess.run(
                    [git_exe, *args],
                    cwd=str(repo),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=hidden_creationflags(),
                    timeout=60,
                )
                if result.returncode != 0:
                    output = ((result.stdout or "") + (result.stderr or "")).strip()
                    # коммит не нужен, если ничего не изменилось — это норма
                    if (
                        "commit" in args
                        and "nothing to commit" in output.lower()
                    ):
                        return True, ""
                    raise RuntimeError(
                        f"git {args[0]}: {output[:300]}"
                    )
                return True, ""

            _run_git("add", PAGES_API_FILENAME)
            _run_git(
                "commit",
                "-m",
                f"Update API tunnel URL ({time.strftime('%d.%m %H:%M')})",
            )
            _run_git("push", "origin")

            self.last_published_url = url
            self.log("PAGES", "Адрес опубликован (живёт на Pages ~1 мин).")
            self.signals.publish_state.emit(
                "✓ Ссылка опубликована на сайте", True
            )
        except Exception as e:
            self.log("ERROR", f"Публикация не удалась: {e}")
            self.signals.publish_state.emit(
                "Публикация не удалась — смотри лог", False
            )

    # --------------------------------------------------------
    # ПОЛНАЯ ПУБЛИКАЦИЯ САЙТА (по кнопке в UI)
    # --------------------------------------------------------

    def redeploy_site(self):
        """Полная публикация фронтенда: сборка (build.mjs), копирование в
        репозиторий Pages и git push. Работает в фоновом потоке."""

        def work():
            try:
                repo = Path(PAGES_REPO_DIR)
                if not repo.exists():
                    raise RuntimeError(f"не найден репозиторий Pages: {repo}")

                self.signals.publish_state.emit("Собираю сайт (build.mjs)…", False)
                self.log("PAGES", "Полная публикация: запуск сборки…")

                # node может отсутствовать в PATH при запуске из-под
                # устаревшей переменной окружения — ищем в стандартном месте.
                node_exe = shutil.which("node") or r"C:\Program Files\nodejs\node.exe"
                if not Path(node_exe).exists():
                    raise RuntimeError(f"node не найден: {node_exe}")

                result = subprocess.run(
                    [node_exe, "build.mjs"],
                    cwd=str(BASE_DIR),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=hidden_creationflags(),
                    timeout=300,
                )
                if result.returncode != 0:
                    raise RuntimeError(
                        "build.mjs: " + ((result.stdout or "") + (result.stderr or ""))[-300:]
                    )
                self.log("PAGES", (result.stdout or "").strip().splitlines()[-1])

                self.signals.publish_state.emit("Копирую файлы на сайт…", False)

                import shutil as _sh

                _sh.copy2(BASE_DIR / "index.html", repo / "index.html")
                _sh.copy2(BASE_DIR / "index.html", repo / "404.html")
                for sub in ("css", "js"):
                    dst = repo / "static" / sub
                    dst.mkdir(parents=True, exist_ok=True)
                    for f in (BASE_DIR / "static" / sub).glob("*"):
                        if f.is_file():
                            _sh.copy2(f, dst / f.name)
                src_dst = repo / "src"
                src_dst.mkdir(parents=True, exist_ok=True)
                for f in (BASE_DIR / "src").glob("*"):
                    if f.is_file():
                        _sh.copy2(f, src_dst / f.name)

                self.signals.publish_state.emit("Отправляю на GitHub…", False)

                def _git(*args):
                    res = subprocess.run(
                        [git_exe, *args],
                        cwd=str(repo),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        creationflags=hidden_creationflags(),
                        timeout=120,
                    )
                    if res.returncode != 0:
                        out = ((res.stdout or "") + (res.stderr or "")).strip()
                        if "commit" in args and "nothing to commit" in out.lower():
                            return
                        raise RuntimeError(f"git {args[0]}: {out[-300:]}")

                _git("add", "-A")
                _git("commit", "-m", f"Publish site ({time.strftime('%d.%m %H:%M')})")
                _git("push", "origin")

                self.log("PAGES", "Сайт опубликован целиком (обновится ~1 мин).")
                self.signals.publish_state.emit(
                    "✓ Сайт опубликован целиком", True
                )
            except Exception as e:
                self.log("ERROR", f"Полная публикация не удалась: {e}")
                self.signals.publish_state.emit(
                    "Публикация сайта не удалась — смотри лог", False
                )

        threading.Thread(target=work, daemon=True).start()

    # --------------------------------------------------------
    # SERVER
    # --------------------------------------------------------

    def start_server(self):
        if self.server_running():
            self.log("LAUNCHER", "MediaServer уже запущен.")
            return

        if self.server_port_busy():
            self.log(
                "WARN",
                f"Порт {SERVER_PORT} уже занят другим процессом — "
                "сначала закрой его (вероятно, сервер запущен вручную)."
            )
            self.signals.error.emit(
                f"Порт {SERVER_PORT} уже занят сторонним процессом. "
                "Закрой старый сервер (окно консоли/диспетчер задач) "
                "и попробуй снова."
            )
            return

        if not SERVER_SCRIPT_PATH.exists():
            self.log(
                "ERROR",
                f"Не найден {SERVER_SCRIPT} в {BASE_DIR}"
            )
            self.signals.error.emit(
                f"Не найден файл {SERVER_SCRIPT}.\n\n"
                f"Ожидаемый путь:\n{SERVER_SCRIPT_PATH}"
            )
            return

        self.server_manual_stop = False

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        # Режим туннеля: CORS и SameSite=None для GitHub Pages.
        env["TUNNEL_ON"] = "1"
        env["TUNNEL_ORIGIN"] = TUNNEL_ORIGIN
        # Тестовая ветка слушает собственный порт (по умолчанию 8001).
        env["PORT"] = str(SERVER_PORT)

        kwargs = dict(
            cwd=str(BASE_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            creationflags=hidden_creationflags(),
        )

        try:
            self.server_process = subprocess.Popen(
                [sys.executable, "-u", str(SERVER_SCRIPT_PATH)],
                **kwargs,
            )
        except Exception as e:
            self.log("ERROR", f"Не удалось запустить сервер: {e}")
            self.signals.error.emit(str(e))
            return

        pid = self.server_process.pid

        threading.Thread(
            target=self._read_stream,
            args=(self.server_process, "SERVER"),
            daemon=True,
        ).start()

        threading.Thread(
            target=self._watch_server,
            args=(self.server_process,),
            daemon=True,
        ).start()

        self.log("LAUNCHER", f"MediaServer запущен. PID={pid}")
        self.signals.process_state.emit("server", True, 0)

    def _watch_server(self, proc):
        code = proc.wait()

        if proc is not self.server_process:
            return

        self.server_process = None

        if self.server_manual_stop:
            self.log("LAUNCHER", "MediaServer остановлен.")
        else:
            if code == 0:
                self.log("LAUNCHER", "MediaServer завершился (код 0).")
            else:
                self.log("ERROR", f"MediaServer завершился с кодом {code}.")

        self.signals.process_state.emit("server", False, code)

        if AUTO_RECOVER and not self.server_manual_stop:
            self.log(
                "LAUNCHER",
                f"Автовосстановление сервера через {RECOVER_DELAY} сек."
            )
            threading.Thread(
                target=self._delayed_restart_server,
                daemon=True,
            ).start()

    def _delayed_restart_server(self):
        time.sleep(RECOVER_DELAY)
        if not self.server_manual_stop and not self.server_running():
            self.start_server()

    def stop_server(self):
        self.server_manual_stop = True

        proc = self.server_process
        if not proc or proc.poll() is not None:
            self.server_process = None
            self.signals.process_state.emit("server", False, 0)
            return

        self.log("LAUNCHER", "Остановка MediaServer...")

        self._kill_process_tree(proc)

        self.server_process = None
        self.signals.process_state.emit("server", False, 0)

    def restart_server(self):
        self.log("LAUNCHER", "Перезапуск MediaServer...")
        self.stop_server()
        time.sleep(1)
        self.start_server()

    # --------------------------------------------------------
    # CLOUDFLARE
    # --------------------------------------------------------

    def start_cloudflare(self):
        if self.cloudflare_running():
            self.log("LAUNCHER", "Cloudflare Tunnel уже запущен.")
            return

        # Ручной запуск из GUI (или автозапуск при старте) сбрасывает backoff.
        # Автоперезапуск идёт из фонового потока и счётчик не трогает.
        if threading.current_thread() is threading.main_thread():
            self.cloudflare_restart_attempts = 0

        self._quick_tunnel_hint_shown = False

        cloudflared = find_cloudflared()

        if not cloudflared:
            message = (
                "cloudflared.exe не найден.\n\n"
                "Сделай одно из двух:\n\n"
                "1. Положи cloudflared.exe рядом с launcher.pyw\n"
                "или\n"
                "2. Установи cloudflared в PATH.\n\n"
                "Официальная страница загрузки:\n"
                "https://developers.cloudflare.com/tunnel/downloads/"
            )
            self.log("ERROR", "cloudflared.exe не найден.")
            self.signals.error.emit(message)
            return

        # Если в стандартной папке .cloudflared есть config.yml,
        # Quick Tunnel может не запуститься.
        user_profile = Path(os.environ.get("USERPROFILE", str(Path.home())))
        config = user_profile / ".cloudflared" / "config.yml"

        if config.exists():
            self.log(
                "WARNING",
                f"Обнаружен {config}. Quick Tunnel может быть несовместим "
                "с существующим config.yml."
            )

        if not self.server_running():
            if not self.server_port_busy():
                self.log(
                    "LAUNCHER",
                    "MediaServer не запущен. Сначала запускаю его."
                )
                self.start_server()
                # Даём серверу время подняться (до ~30 сек).
                for _ in range(60):
                    if self.server_port_busy():
                        break
                    time.sleep(0.5)
            if not self.server_port_busy():
                message = (
                    "MediaServer так и не поднялся на порту "
                    f"{SERVER_PORT} — туннель не запускаю.\n\n"
                    "Смотри логи сервера в окне «Логи»."
                )
                self.log("ERROR", "MediaServer не поднялся.")
                self.signals.error.emit(message)
                return

        self.cloudflare_manual_stop = False
        self.cloudflare_url = ""
        self.signals.public_url.emit("")

        env = os.environ.copy()

        # Не используем shell=True и не создаём консоль.
        kwargs = dict(
            cwd=str(BASE_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            creationflags=hidden_creationflags(),
        )

        try:
            self.cloudflare_process = subprocess.Popen(
                [
                    cloudflared,
                    "tunnel",
                    "--no-autoupdate",
                    # HTTP/2 over TCP вместо QUIC/UDP — заметно надёжнее,
                    # когда связь с edge Cloudflare нестабильна.
                    "--protocol",
                    "http2",
                    "--edge-ip-version",
                    "4",
                    "--url",
                    SERVER_URL,
                ],
                **kwargs,
            )
        except Exception as e:
            self.log("ERROR", f"Не удалось запустить Cloudflare: {e}")
            self.signals.error.emit(str(e))
            return

        pid = self.cloudflare_process.pid

        threading.Thread(
            target=self._read_stream,
            args=(self.cloudflare_process, "CLOUDFLARE"),
            daemon=True,
        ).start()

        threading.Thread(
            target=self._watch_cloudflare,
            args=(self.cloudflare_process,),
            daemon=True,
        ).start()

        self.log(
            "LAUNCHER",
            f"Cloudflare Quick Tunnel запущен. PID={pid}"
        )
        self.signals.process_state.emit("cloudflare", True, 0)

    def _watch_cloudflare(self, proc):
        code = proc.wait()

        if proc is not self.cloudflare_process:
            return

        self.cloudflare_process = None

        if self.cloudflare_manual_stop:
            self.log("LAUNCHER", "Cloudflare Tunnel остановлен.")
        else:
            if code == 0:
                self.log("LAUNCHER", "Cloudflare Tunnel завершился.")
            else:
                self.log(
                    "ERROR",
                    f"Cloudflare Tunnel завершился с кодом {code}."
                )

        self.signals.process_state.emit("cloudflare", False, code)

        if AUTO_RECOVER and not self.cloudflare_manual_stop:
            self.cloudflare_restart_attempts += 1

            # Экспоненциальная пауза с джиттером: 5, 10, 20, 40, 60, 60… сек.
            base = min(
                RECOVER_DELAY * (2 ** min(self.cloudflare_restart_attempts - 1, 10)),
                CLOUDFLARE_MAX_RECOVER_DELAY,
            )
            delay = base * random.uniform(0.85, 1.15)

            self.log(
                "LAUNCHER",
                "Автовосстановление Cloudflare через "
                f"{delay:.0f} сек. "
                f"(попытка {self.cloudflare_restart_attempts})"
            )
            threading.Thread(
                target=self._delayed_restart_cloudflare,
                args=(delay,),
                daemon=True,
            ).start()

    def _delayed_restart_cloudflare(self, delay=None):
        time.sleep(RECOVER_DELAY if delay is None else delay)
        if (
            not self.cloudflare_manual_stop
            and not self.cloudflare_running()
        ):
            self.start_cloudflare()

    def stop_cloudflare(self):
        self.cloudflare_manual_stop = True

        proc = self.cloudflare_process
        if not proc or proc.poll() is not None:
            self.cloudflare_process = None
            self.cloudflare_url = ""
            self.signals.public_url.emit("")
            self.signals.process_state.emit("cloudflare", False, 0)
            return

        self.log("LAUNCHER", "Остановка Cloudflare Tunnel...")

        self._kill_process_tree(proc)

        self.cloudflare_process = None
        self.cloudflare_url = ""
        self.signals.public_url.emit("")
        self.signals.process_state.emit("cloudflare", False, 0)

    def restart_cloudflare(self):
        self.log(
            "LAUNCHER",
            "Перезапуск Cloudflare. Ссылка будет изменена Quick Tunnel."
        )
        self.stop_cloudflare()
        time.sleep(1)
        self.start_cloudflare()

    # --------------------------------------------------------
    # PROCESS KILL
    # --------------------------------------------------------

    def _kill_process_tree(self, proc):
        try:
            pid = proc.pid

            if is_windows():
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=0x08000000,
                    timeout=10,
                )
            else:
                try:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                except Exception:
                    proc.terminate()

        except Exception as e:
            self.log("ERROR", f"Ошибка остановки процесса: {e}")

    # --------------------------------------------------------
    # ВСЁ
    # --------------------------------------------------------

    def start_all(self):
        self.start_server()
        time.sleep(1)
        self.start_cloudflare()

    def stop_all(self):
        self.stop_cloudflare()
        self.stop_server()


# ============================================================
# GUI
# ============================================================

class StatusCard(QFrame):
    def __init__(self, title, initial="Остановлен"):
        super().__init__()
        self.setObjectName("statusCard")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(3)

        title_label = QLabel(title)
        title_label.setObjectName("cardTitle")

        self.status = QLabel(initial)
        self.status.setObjectName("statusText")

        layout.addWidget(title_label)
        layout.addWidget(self.status)

    def set_status(self, text, state):
        self.status.setText(text)
        self.status.setProperty("state", state)
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)


class MainWindow(QMainWindow):
    def __init__(self, manager: ProcessManager, tray: QSystemTrayIcon):
        super().__init__()

        self.manager = manager
        self.tray = tray
        self.allow_real_close = False

        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(850, 650)
        self.resize(920, 700)
        self.setWindowIcon(load_app_icon())

        self.server_running = False
        self.cloudflare_running = False

        self._build_ui()
        self._connect_signals()
        self._load_initial_state()

    # --------------------------------------------------------
    # UI
    # --------------------------------------------------------

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)

        root = QVBoxLayout(central)
        root.setContentsMargins(22, 20, 22, 20)
        root.setSpacing(14)

        # Header
        header = QHBoxLayout()

        title_box = QVBoxLayout()
        title = QLabel("MediaServer Manager")
        title.setObjectName("mainTitle")

        subtitle = QLabel("Управление сервером и Cloudflare Tunnel")
        subtitle.setObjectName("subtitle")

        title_box.addWidget(title)
        title_box.addWidget(subtitle)

        header.addLayout(title_box)
        header.addStretch()

        root.addLayout(header)

        # Status
        cards = QHBoxLayout()
        cards.setSpacing(12)

        self.server_card = StatusCard("MEDIA SERVER")
        self.cloudflare_card = StatusCard("CLOUDFLARE", "Не запущен")

        cards.addWidget(self.server_card)
        cards.addWidget(self.cloudflare_card)

        root.addLayout(cards)

        # Public URL
        url_group = QGroupBox("Общий доступ")
        url_layout = QVBoxLayout(url_group)
        url_layout.setContentsMargins(14, 18, 14, 14)
        url_layout.setSpacing(8)

        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText(
            "Публичная ссылка появится после запуска Cloudflare..."
        )
        self.url_edit.setReadOnly(True)

        url_row = QHBoxLayout()
        url_row.addWidget(self.url_edit, 1)

        self.copy_button = QPushButton("Копировать")
        self.copy_button.setObjectName("primaryButton")
        self.copy_button.clicked.connect(self.copy_public_url)

        url_row.addWidget(self.copy_button)

        url_layout.addLayout(url_row)

        publish_row = QHBoxLayout()
        publish_row.setSpacing(10)

        self.autopublish_checkbox = QCheckBox(
            "Публиковать ссылку API автоматически (только api-url.json)"
        )
        self.autopublish_checkbox.setChecked(True)
        self.autopublish_checkbox.setToolTip(
            "При каждом запуске лаунчер сам обновляет файл api-url.json в\n"
            "репозитории сайта (адрес туннеля меняется). Весь сайт при этом\n"
            "НЕ переопубликовывается. Сними галку, если хочешь обновлять файл\n"
            "вручную на странице GitHub."
        )
        self.autopublish_checkbox.toggled.connect(
            lambda on: setattr(self.manager, "auto_publish", bool(on))
        )

        self.publish_site_button = QPushButton("Опубликовать сайт целиком")
        self.publish_site_button.setToolTip(
            "Собрать фронтенд (build.mjs), скопировать в репозиторий Pages\n"
            "и отправить на GitHub. Нужна только после правок кода сайта."
        )
        self.publish_site_button.clicked.connect(self.manager.redeploy_site)

        publish_row.addWidget(self.autopublish_checkbox, 1)
        publish_row.addWidget(self.publish_site_button)

        url_layout.addLayout(publish_row)

        self.url_status = QLabel("Общий доступ не запущен")
        self.url_status.setObjectName("muted")

        url_layout.addWidget(self.url_status)

        root.addWidget(url_group)

        # Buttons
        server_group = QGroupBox("MediaServer")
        server_layout = QHBoxLayout(server_group)
        server_layout.setContentsMargins(14, 18, 14, 14)

        self.start_button = QPushButton("Запустить")
        self.restart_button = QPushButton("Перезапустить")
        self.stop_button = QPushButton("Остановить")

        self.start_button.clicked.connect(self.manager.start_server)
        self.restart_button.clicked.connect(self.manager.restart_server)
        self.stop_button.clicked.connect(self.manager.stop_server)

        server_layout.addWidget(self.start_button)
        server_layout.addWidget(self.restart_button)
        server_layout.addWidget(self.stop_button)

        root.addWidget(server_group)

        cloud_group = QGroupBox("Общий доступ Cloudflare")
        cloud_layout = QHBoxLayout(cloud_group)
        cloud_layout.setContentsMargins(14, 18, 14, 14)

        self.cloudflare_start_button = QPushButton("Запустить")
        self.cloudflare_restart_button = QPushButton("Перезапустить")
        self.cloudflare_stop_button = QPushButton("Остановить")

        self.cloudflare_start_button.clicked.connect(
            self.manager.start_cloudflare
        )
        self.cloudflare_restart_button.clicked.connect(
            self.manager.restart_cloudflare
        )
        self.cloudflare_stop_button.clicked.connect(
            self.manager.stop_cloudflare
        )

        cloud_layout.addWidget(self.cloudflare_start_button)
        cloud_layout.addWidget(self.cloudflare_restart_button)
        cloud_layout.addWidget(self.cloudflare_stop_button)

        root.addWidget(cloud_group)

        # Bottom row
        bottom = QHBoxLayout()

        self.open_local_button = QPushButton("Открыть локально")
        self.open_public_button = QPushButton("Открыть общий сайт")
        self.logs_button = QPushButton("Открыть логи")

        self.open_local_button.clicked.connect(
            lambda: webbrowser.open(SERVER_URL)
        )
        self.open_public_button.clicked.connect(
            self.open_public_site
        )
        self.logs_button.clicked.connect(self.open_logs)

        bottom.addWidget(self.open_local_button)
        bottom.addWidget(self.open_public_button)
        bottom.addStretch()
        bottom.addWidget(self.logs_button)

        root.addLayout(bottom)

        # Settings
        settings = QGroupBox("Запуск")
        settings_layout = QHBoxLayout(settings)
        settings_layout.setContentsMargins(14, 14, 14, 14)

        self.autostart_checkbox = QCheckBox("Запускать Manager вместе с Windows")
        self.autostart_checkbox.setChecked(
            is_windows_autostart_enabled()
        )
        self.autostart_checkbox.toggled.connect(
            self.toggle_autostart
        )

        self.minimized_checkbox = QCheckBox(
            "После запуска сразу в трей"
        )
        self.minimized_checkbox.setChecked(START_MINIMIZED)

        self.recovery_checkbox = QCheckBox(
            "Автоматически восстанавливать процессы"
        )
        self.recovery_checkbox.setChecked(AUTO_RECOVER)
        self.recovery_checkbox.toggled.connect(
            self.toggle_recovery
        )

        settings_layout.addWidget(self.autostart_checkbox)
        settings_layout.addWidget(self.minimized_checkbox)
        settings_layout.addWidget(self.recovery_checkbox)

        root.addWidget(settings)

        # Footer
        footer = QHBoxLayout()
        self.footer_status = QLabel("Готово")
        self.footer_status.setObjectName("muted")

        footer.addWidget(self.footer_status)
        footer.addStretch()

        tray_hint = QLabel("Закрытие окна → трей")
        tray_hint.setObjectName("muted")
        footer.addWidget(tray_hint)

        root.addLayout(footer)

    # --------------------------------------------------------
    # SIGNALS
    # --------------------------------------------------------

    def _connect_signals(self):
        self.manager.signals.line.connect(self.on_log)
        self.manager.signals.public_url.connect(self.on_public_url)
        self.manager.signals.publish_state.connect(self.on_publish_state)
        self.manager.signals.process_state.connect(
            self.on_process_state
        )
        self.manager.signals.error.connect(self.on_error)

    def _load_initial_state(self):
        self._update_buttons()

    # --------------------------------------------------------
    # STATE
    # --------------------------------------------------------

    def on_process_state(self, source, running, code):
        if source == "server":
            self.server_running = running

            if running:
                self.server_card.set_status("Работает", "running")
            else:
                self.server_card.set_status("Остановлен", "stopped")

        elif source == "cloudflare":
            self.cloudflare_running = running

            if running:
                self.cloudflare_card.set_status(
                    "Общий доступ активен",
                    "running",
                )
            else:
                self.cloudflare_card.set_status(
                    "Не запущен",
                    "stopped",
                )

        self._update_buttons()

    def _update_buttons(self):
        self.start_button.setEnabled(not self.server_running)
        self.restart_button.setEnabled(self.server_running)
        self.stop_button.setEnabled(self.server_running)

        self.cloudflare_start_button.setEnabled(
            not self.cloudflare_running
        )
        self.cloudflare_restart_button.setEnabled(
            self.cloudflare_running
        )
        self.cloudflare_stop_button.setEnabled(
            self.cloudflare_running
        )

        has_url = bool(self.url_edit.text().strip())
        self.copy_button.setEnabled(has_url)
        self.open_public_button.setEnabled(has_url)

    # --------------------------------------------------------
    # URL
    # --------------------------------------------------------

    def on_public_url(self, url):
        self.url_edit.setText(url)

        if url:
            self.url_status.setText(
                "✓ Ссылка готова — можно отправить друзьям"
            )
            self.url_status.setProperty("state", "good")
        else:
            self.url_status.setText(
                "Общий доступ не запущен"
            )
            self.url_status.setProperty("state", "")

        self.url_status.style().unpolish(self.url_status)
        self.url_status.style().polish(self.url_status)

        self._update_buttons()

    def on_publish_state(self, text, ok):
        self.url_status.setText(text)
        self.url_status.setProperty("state", "good" if ok else "error")
        self.url_status.style().unpolish(self.url_status)
        self.url_status.style().polish(self.url_status)
        self.footer_status.setText(text[:140])

    def copy_public_url(self):
        url = self.url_edit.text().strip()

        if not url:
            return

        QApplication.clipboard().setText(url)

        self.footer_status.setText("✓ Публичная ссылка скопирована")

        QTimer.singleShot(
            2500,
            lambda: self.footer_status.setText("Готово")
        )

    def open_public_site(self):
        url = self.url_edit.text().strip()
        if url:
            webbrowser.open(url)

    # --------------------------------------------------------
    # LOGS
    # --------------------------------------------------------

    def on_log(self, source, text):
        self.footer_status.setText(text[:140])

        # ВАЖНО: не пересылаем строку в logs_window вручную — окно логов само
        # подписано на manager.signals.line (см. LogsWindow.__init__). Иначе
        # каждая строка добавлялась дважды.

    def on_error(self, message):
        self.footer_status.setText("Ошибка")

        QMessageBox.critical(
            self,
            "MediaServer Manager",
            message
        )

    def open_logs(self):
        if hasattr(self, "logs_window") and self.logs_window:
            try:
                if self.logs_window.isVisible():
                    self.logs_window.raise_()
                    self.logs_window.activateWindow()
                else:
                    self.logs_window.show()
                    self.logs_window.raise_()
                    self.logs_window.activateWindow()
                return
            except RuntimeError:
                self.logs_window = None

        self.logs_window = LogsWindow(self.manager)
        self.logs_window.show()
        self.logs_window.raise_()
        self.logs_window.activateWindow()

    # --------------------------------------------------------
    # SETTINGS
    # --------------------------------------------------------

    def toggle_autostart(self, enabled):
        if enable_windows_autostart(enabled):
            self.footer_status.setText(
                "Автозапуск Windows " +
                ("включён" if enabled else "выключен")
            )
        else:
            self.footer_status.setText(
                "Не удалось изменить автозапуск"
            )

    def toggle_recovery(self, enabled):
        global AUTO_RECOVER
        AUTO_RECOVER = enabled
        self.footer_status.setText(
            "Автовосстановление " +
            ("включено" if enabled else "выключено")
        )

    # --------------------------------------------------------
    # CLOSE -> TRAY
    # --------------------------------------------------------

    def closeEvent(self, event):
        if self.allow_real_close:
            event.accept()
            return

        self.hide()
        self.tray.showMessage(
            APP_NAME,
            "MediaServer продолжает работать в фоне.",
            QSystemTrayIcon.Information,
            1800,
        )
        event.ignore()

    def real_close(self):
        self.allow_real_close = True
        self.manager.stop_all()
        QApplication.quit()


class LogsWindow(QWidget):
    def __init__(self, manager):
        super().__init__()

        self.manager = manager

        self.setWindowTitle("Логи — MediaServer Manager")
        self.resize(1000, 650)
        self.setMinimumSize(650, 400)
        self.setWindowIcon(load_app_icon())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)

        toolbar = QHBoxLayout()

        self.copy_selected_button = QPushButton(
            "Копировать выделенное"
        )
        self.copy_all_button = QPushButton("Копировать всё")
        self.clear_button = QPushButton("Очистить")

        self.copy_selected_button.clicked.connect(
            self.copy_selected
        )
        self.copy_all_button.clicked.connect(
            self.copy_all
        )
        self.clear_button.clicked.connect(
            lambda: self.text.clear()
        )

        toolbar.addWidget(self.copy_selected_button)
        toolbar.addWidget(self.copy_all_button)
        toolbar.addWidget(self.clear_button)
        toolbar.addStretch()

        layout.addLayout(toolbar)

        self.text = QTextEdit()
        self.text.setReadOnly(True)
        self.text.setFont(QFont("Consolas", 10))
        self.text.setLineWrapMode(QTextEdit.NoWrap)

        layout.addWidget(self.text)

        for line in self.manager.get_logs():
            self._insert_raw(line)

        self.manager.signals.line.connect(self.add_line)

    def _insert_raw(self, line):
        self.text.append(line)

    def add_line(self, source, text):
        # Если окно уже уничтожено Qt, сигнал сюда не попадёт в нормальной
        # ситуации, но проверка оставлена для надёжности.
        self.text.append(f"[{source}] {text}")

        scrollbar = self.text.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def copy_selected(self):
        cursor = self.text.textCursor()

        if cursor.hasSelection():
            QApplication.clipboard().setText(
                cursor.selectedText().replace("\u2029", "\n")
            )
        else:
            self.copy_all()

    def copy_all(self):
        QApplication.clipboard().setText(self.text.toPlainText())

    def closeEvent(self, event):
        event.accept()


# ============================================================
# APP
# ============================================================

class MediaServerApp:
    def __init__(self):
        self.qt_app = QApplication(sys.argv)
        self.qt_app.setApplicationName(APP_NAME)
        self.qt_app.setQuitOnLastWindowClosed(False)
        self.qt_app.setWindowIcon(load_app_icon())

        self.signals = LogSignals()
        self.manager = ProcessManager(self.signals)

        self.app_icon = load_app_icon()

        self.tray = QSystemTrayIcon(self.qt_app)
        self.tray.setIcon(self.app_icon)
        self.tray.setToolTip(APP_NAME)

        self.window = MainWindow(self.manager, self.tray)

        self._build_tray_menu()

        self.tray.activated.connect(self.on_tray_activated)

        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()
        else:
            crash_log("Windows сообщает, что системный трей недоступен.")

    def _build_tray_menu(self):
        menu = QMenu()

        open_action = QAction("Открыть MediaServer Manager", menu)
        open_action.triggered.connect(self.show_window)
        menu.addAction(open_action)

        menu.addSeparator()

        server_start = QAction("Запустить сервер", menu)
        server_start.triggered.connect(self.manager.start_server)
        menu.addAction(server_start)

        server_restart = QAction("Перезапустить сервер", menu)
        server_restart.triggered.connect(self.manager.restart_server)
        menu.addAction(server_restart)

        server_stop = QAction("Остановить сервер", menu)
        server_stop.triggered.connect(self.manager.stop_server)
        menu.addAction(server_stop)

        menu.addSeparator()

        cloud_start = QAction("Запустить общий доступ", menu)
        cloud_start.triggered.connect(
            self.manager.start_cloudflare
        )
        menu.addAction(cloud_start)

        cloud_restart = QAction("Перезапустить общий доступ", menu)
        cloud_restart.triggered.connect(
            self.manager.restart_cloudflare
        )
        menu.addAction(cloud_restart)

        cloud_stop = QAction("Остановить общий доступ", menu)
        cloud_stop.triggered.connect(
            self.manager.stop_cloudflare
        )
        menu.addAction(cloud_stop)

        menu.addSeparator()

        local = QAction("Открыть локальный сайт", menu)
        local.triggered.connect(
            lambda: webbrowser.open(SERVER_URL)
        )
        menu.addAction(local)

        public = QAction("Открыть общий сайт", menu)
        public.triggered.connect(
            self.window.open_public_site
        )
        menu.addAction(public)

        copy = QAction("Копировать общую ссылку", menu)
        copy.triggered.connect(
            self.window.copy_public_url
        )
        menu.addAction(copy)

        logs = QAction("Открыть логи", menu)
        logs.triggered.connect(
            self.window.open_logs
        )
        menu.addAction(logs)

        menu.addSeparator()

        exit_action = QAction("Полностью выйти", menu)
        exit_action.triggered.connect(
            self.window.real_close
        )
        menu.addAction(exit_action)

        self.tray.setContextMenu(menu)

    def on_tray_activated(self, reason):
        # Левый клик по иконке открывает окно.
        if reason == QSystemTrayIcon.Trigger:
            self.show_window()

    def show_window(self):
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()

    def start(self):
        # Убеждаемся, что значок трея действительно показан.
        if not self.tray.isVisible():
            self.tray.show()

    # Автозапуск сервера и Cloudflare.
        if AUTOSTART_SERVER:
            self.manager.start_server()

        def start_cloud():
            if AUTOSTART_CLOUDFLARE:
                self.manager.start_cloudflare()

        # Дать FastAPI небольшое время на bind порта.
        QTimer.singleShot(1200, start_cloud)

        if START_MINIMIZED:
            QTimer.singleShot(1500, self.window.hide)
        else:
            self.show_window()

        return self.qt_app.exec()


# ============================================================
# STYLESHEET
# ============================================================

STYLE = r"""
QWidget {
    background: #181a1f;
    color: #e6e8eb;
    font-family: "Segoe UI";
    font-size: 10pt;
}

QMainWindow {
    background: #181a1f;
}

QLabel#mainTitle {
    font-size: 22pt;
    font-weight: 700;
    color: #f4f5f7;
}

QLabel#subtitle {
    color: #8e96a3;
    font-size: 10pt;
}

QLabel#muted {
    color: #858d99;
}

QGroupBox {
    border: 1px solid #2b2f36;
    border-radius: 10px;
    margin-top: 10px;
    padding-top: 8px;
    font-weight: 600;
    color: #b8bec8;
}

QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 5px;
}

QFrame#statusCard {
    background: #202329;
    border: 1px solid #2b2f36;
    border-radius: 10px;
}

QLabel#cardTitle {
    color: #858d99;
    font-size: 9pt;
    font-weight: 700;
    letter-spacing: 1px;
}

QLabel#statusText {
    font-size: 13pt;
    font-weight: 600;
    color: #858d99;
}

QLabel#statusText[state="running"] {
    color: #2ecc71;
}

QLabel#statusText[state="stopped"] {
    color: #858d99;
}

QLabel#statusText[state="error"] {
    color: #e74c3c;
}

QLabel#url_status[state="good"] {
    color: #2ecc71;
}

QLineEdit {
    background: #111317;
    border: 1px solid #30353d;
    border-radius: 7px;
    padding: 9px 11px;
    color: #e8eaed;
    selection-background-color: #3a6ea5;
}

QLineEdit:focus {
    border: 1px solid #4d5968;
}

QPushButton {
    background: #282d34;
    border: 1px solid #353b44;
    border-radius: 7px;
    padding: 9px 14px;
    color: #e7e9ec;
}

QPushButton:hover {
    background: #323840;
}

QPushButton:pressed {
    background: #22262c;
}

QPushButton:disabled {
    background: #202329;
    color: #5d6570;
    border-color: #292d33;
}

QPushButton#primaryButton {
    background: #315f8f;
    border-color: #3d73aa;
    font-weight: 600;
}

QPushButton#primaryButton:hover {
    background: #3a6ea5;
}

QCheckBox {
    color: #aeb5bf;
    spacing: 7px;
}

QCheckBox::indicator {
    width: 17px;
    height: 17px;
}

QTextEdit {
    background: #101216;
    border: 1px solid #2b2f36;
    border-radius: 7px;
    color: #d7dbe0;
    selection-background-color: #3a6ea5;
}

QMenu {
    background: #202329;
    border: 1px solid #343941;
    color: #e7e9ec;
}

QMenu::item {
    padding: 7px 24px;
}

QMenu::item:selected {
    background: #30363f;
}
"""


# ============================================================
# MAIN
# ============================================================

def main():
    try:
        app = MediaServerApp()
        app.qt_app.setStyleSheet(STYLE)
        return app.start()

    except Exception:
        crash_log(traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
