# launcher.pyw
# MediaServer Manager
#
# Управляет:
#   - main.py (FastAPI/MediaServer)
#   - cloudflared (Quick Tunnel или именованный туннель)
#   - живыми логами
#   - системным треем
#   - автозапуском с Windows
#
# Что умеет эта версия:
#   - при первом запуске САМ прописывает себя в автозагрузку Windows
#     (HKCU\Run, права администратора не нужны);
#   - после перезагрузки стартует скрыто в трей и сам поднимает
#     сервер и туннель;
#   - все настройки сохраняются в manager_settings.json рядом со скриптом;
#   - поддерживает именованный Cloudflare Tunnel — постоянную ссылку;
#   - защита от двойного запуска;
#   - иконка в тре меняет цвет в зависимости от состояния;
#   - окно с прокруткой — ничего не сминается на маленьких экранах.
#
# Запуск: двойной клик по launcher.pyw

import os
import sys
import re
import json
import time
import signal
import shutil
import subprocess
import threading
import traceback
import webbrowser
from collections import deque
from pathlib import Path

try:
    import winreg
except ImportError:
    winreg = None  # не Windows

from PySide6.QtCore import Qt, QTimer, Signal, QObject
from PySide6.QtGui import QAction, QIcon, QPixmap, QPainter, QColor, QFont
from PySide6.QtWidgets import (
    QApplication, QWidget, QMainWindow, QLabel, QPushButton, QLineEdit,
    QVBoxLayout, QHBoxLayout, QFormLayout, QFrame, QTextEdit, QMessageBox,
    QSystemTrayIcon, QMenu, QCheckBox, QComboBox, QGroupBox, QScrollArea
)

try:
    from PySide6.QtNetwork import QLocalServer, QLocalSocket
    HAVE_QTNETWORK = True
except ImportError:
    HAVE_QTNETWORK = False

# ============================================================
# НАСТРОЙКИ ПО УМОЛЧАНИЮ
# ============================================================

APP_NAME = "MediaServer Manager"

SERVER_SCRIPT = "main.py"
SERVER_HOST = "127.0.0.1"
SERVER_PORT = 8000
SERVER_URL = f"http://{SERVER_HOST}:{SERVER_PORT}"

CLOUDFLARED_LOCAL = "cloudflared.exe"

MAX_LOG_LINES = 3000

AUTOSTART_SERVER = True
AUTOSTART_CLOUDFLARE = True

RECOVER_DELAY = 5

AUTOSTART_REG_NAME = "MediaServerManager"
INSTANCE_KEY = "MediaServerManagerSingleInstance"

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

SETTINGS_PATH = BASE_DIR / "manager_settings.json"

# ============================================================
# СОХРАНЯЕМЫЕ НАСТРОЙКИ (manager_settings.json)
# ============================================================

DEFAULT_SETTINGS = {
    # запускать Manager вместе с Windows
    "autostart_windows": True,
    # при запуске самой Windows (--autorun) сразу прятаться в трей
    "start_minimized": True,
    # автоматически поднимать упавшие процессы
    "auto_recover": True,

    # "quick" — Quick Tunnel, временная ссылка trycloudflare.com
    # "named" — именованный туннель, ПОСТОЯННАЯ ссылка (нужен домен на Cloudflare)
    "tunnel_mode": "quick",
    # постоянный адрес, например "https://media.ваш-домен.ру"
    "tunnel_hostname": "",
    # имя или UUID туннеля (то, что указывал в "cloudflared tunnel create")
    "tunnel_name": "",
    # путь к файлу <UUID>.json — необязательно, если он лежит в ~/.cloudflared
    "tunnel_cred_file": "",
    # токен туннеля из веб-панели — необязательно (альтернатива имени+cred)
    "tunnel_token": "",
}


def load_settings() -> dict:
    try:
        if SETTINGS_PATH.exists():
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                merged = dict(DEFAULT_SETTINGS)
                for key in DEFAULT_SETTINGS:
                    if key in data:
                        merged[key] = data[key]
                for key in ("autostart_windows", "start_minimized", "auto_recover"):
                    merged[key] = bool(merged[key])
                for key in ("tunnel_hostname", "tunnel_name",
                            "tunnel_cred_file", "tunnel_token"):
                    merged[key] = str(merged[key]).strip()
                if merged["tunnel_mode"] not in ("quick", "named"):
                    merged["tunnel_mode"] = "quick"
                return merged
    except Exception:
        pass
    return dict(DEFAULT_SETTINGS)


def save_settings(settings: dict):
    try:
        SETTINGS_PATH.write_text(
            json.dumps(settings, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass


SETTINGS = load_settings()
AUTO_RECOVER = SETTINGS["auto_recover"]

# True, когда Manager запустила сама Windows (в автозагрузке прописан флаг).
CLI_AUTORUN = "--autorun" in sys.argv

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


# ============================================================
# АВТОЗАПУСК WINDOWS
# ============================================================

# Текст последней ошибки автозапуска (для показа пользователю).
AUTOSTART_ERROR = ""


def build_autostart_command() -> str:
    """Команда, которую Windows выполнит при входе в систему."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --autorun'

    pythonw = Path(sys.executable)

    # Если запущено через python.exe — берём pythonw.exe,
    # чтобы после перезагрузки не открывалось чёрное консольное окно.
    if pythonw.name.lower() == "python.exe":
        candidate = pythonw.with_name("pythonw.exe")
        if candidate.exists():
            pythonw = candidate

    script = Path(__file__).resolve()
    return f'"{pythonw}" "{script}" --autorun'


def get_windows_autostart_command():
    if winreg is None:
        return None
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_READ,
        ) as key:
            value, _ = winreg.QueryValueEx(key, AUTOSTART_REG_NAME)
            return value
    except Exception:
        return None


def enable_windows_autostart(enabled: bool) -> bool:
    """Автозапуск без администратора через HKCU\\Run.

    Возвращает True при успехе. При ошибке её текст кладётся
    в AUTOSTART_ERROR, чтобы показать пользователю настоящую причину.
    """
    global AUTOSTART_ERROR
    AUTOSTART_ERROR = ""

    if winreg is None:
        AUTOSTART_ERROR = "winreg недоступен (не Windows)"
        return False

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            key_path,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            if enabled:
                # ВАЖНО: первый аргумент — открытый ключ реестра.
                winreg.SetValueEx(
                    key,
                    AUTOSTART_REG_NAME,
                    0,
                    winreg.REG_SZ,
                    build_autostart_command(),
                )
            else:
                try:
                    winreg.DeleteValue(key, AUTOSTART_REG_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception as e:
        AUTOSTART_ERROR = f"{type(e).__name__}: {e}"
        return False


def is_windows_autostart_enabled() -> bool:
    return get_windows_autostart_command() is not None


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

        self.log_history = deque(maxlen=MAX_LOG_LINES)
        self.log_lock = threading.Lock()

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

        except Exception as e:
            self.log(source, f"Ошибка чтения вывода: {e}")
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _detect_cloudflare_url(self, text):
        # Quick Tunnel обычно печатает:
        # https://xxxx.trycloudflare.com
        match = re.search(
            r"https://[a-zA-Z0-9.-]+\.trycloudflare\.com",
            text,
            re.IGNORECASE,
        )

        if not match:
            return

        url = match.group(0).rstrip(".,);]")

        if url != self.cloudflare_url:
            self.cloudflare_url = url
            self.signals.public_url.emit(url)
            self.log("LAUNCHER", f"Публичная ссылка получена: {url}")

    # --------------------------------------------------------
    # SERVER
    # --------------------------------------------------------

    def start_server(self):
        if self.server_running():
            self.log("LAUNCHER", "Сервер уже запущен.")
            return

        if not SERVER_SCRIPT_PATH.exists():
            self.log("ERROR", f"Не найден {SERVER_SCRIPT} в {BASE_DIR}")
            self.signals.error.emit(
                f"Не найден файл {SERVER_SCRIPT}.\n\n"
                f"Ожидаемый путь:\n{SERVER_SCRIPT_PATH}"
            )
            return

        self.server_manual_stop = False

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"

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

        cloudflared = find_cloudflared()

        if not cloudflared:
            message = (
                "cloudflared.exe не найден.\n\n"
                "Сделай одно из двух:\n\n"
                "1. Положи cloudflared.exe рядом с launcher.pyw\n"
                "или\n"
                "2. Установи cloudflared в PATH.\n\n"
                "Официальная страница загрузки:\n"
                "https://developers.cloudflare.com/cloudflare-one/"
                "connections/connect-networks/downloads/"
            )
            self.log("ERROR", "cloudflared.exe не найден.")
            self.signals.error.emit(message)
            return

        named_mode = SETTINGS.get("tunnel_mode") == "named"

        # ---- сборка команды ---------------------------------------
        if named_mode:
            hostname = SETTINGS.get("tunnel_hostname", "")
            token = SETTINGS.get("tunnel_token", "")
            name = SETTINGS.get("tunnel_name", "")
            cred = SETTINGS.get("tunnel_cred_file", "")

            if not hostname:
                self.log("ERROR", "Не задан постоянный адрес туннеля.")
                self.signals.error.emit(
                    "Включён режим именованного туннеля, но не указан "
                    "постоянный адрес.\n\n"
                    "Заполни поле «Постоянный адрес» в разделе "
                    "«Туннель Cloudflare»."
                )
                return

            if not token and not name:
                self.log("ERROR", "Не заданы ни токен, ни имя туннеля.")
                self.signals.error.emit(
                    "Включён режим именованного туннеля, но не указаны ни "
                    "токен, ни имя/UUID туннеля.\n\n"
                    "Заполни соответствующие поля в разделе "
                    "«Туннель Cloudflare»."
                )
                return

            if token:
                cmd = [
                    cloudflared, "tunnel", "--no-autoupdate",
                    "run", "--token", token,
                ]
            else:
                cmd = [
                    cloudflared, "tunnel", "--no-autoupdate", "run",
                    "--url", SERVER_URL,
                ]
                if cred:
                    cmd += ["--cred-file", cred]
                cmd.append(name)
        else:
            cmd = [
                cloudflared, "tunnel", "--no-autoupdate",
                "--url", SERVER_URL,
            ]

            # Если в стандартной папке .cloudflared есть config.yml,
            # Quick Tunnel может не запуститься.
            user_profile = Path(
                os.environ.get("USERPROFILE", str(Path.home()))
            )
            config = user_profile / ".cloudflared" / "config.yml"
            if config.exists():
                self.log(
                    "WARNING",
                    f"Обнаружен {config}. Quick Tunnel может быть "
                    "несовместим с существующим config.yml.",
                )

        if not self.server_running():
            self.log(
                "WARNING",
                "MediaServer не запущен. Сначала запускаю его."
            )
            self.start_server()
            time.sleep(1)

        self.cloudflare_manual_stop = False
        if named_mode:
            self.cloudflare_url = SETTINGS.get("tunnel_hostname", "")
        else:
            self.cloudflare_url = ""
        self.signals.public_url.emit(self.cloudflare_url)

        env = os.environ.copy()

        kwargs = dict(
            cwd=str(BASE_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            creationflags=hidden_creationflags(),
        )

        try:
            self.cloudflare_process = subprocess.Popen(cmd, **kwargs)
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

        self.log("LAUNCHER", f"Cloudflare Tunnel запущен. PID={pid}")

        if named_mode:
            self.log("LAUNCHER", f"Постоянная ссылка: {self.cloudflare_url}")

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
                if SETTINGS.get("tunnel_mode") == "named":
                    self.log(
                        "LAUNCHER",
                        "Проверь имя туннеля, cred-файл и то, что туннель "
                        "создан командой 'cloudflared tunnel create'."
                    )

        self.signals.process_state.emit("cloudflare", False, code)

        if AUTO_RECOVER and not self.cloudflare_manual_stop:
            self.log(
                "LAUNCHER",
                f"Автовосстановление Cloudflare через {RECOVER_DELAY} сек."
            )
            threading.Thread(
                target=self._delayed_restart_cloudflare,
                daemon=True,
            ).start()

    def _delayed_restart_cloudflare(self):
        time.sleep(RECOVER_DELAY)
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
        if SETTINGS.get("tunnel_mode") == "named":
            self.log("LAUNCHER", "Перезапуск Cloudflare Tunnel...")
        else:
            self.log(
                "LAUNCHER",
                "Перезапуск Cloudflare. Ссылка будет изменена (Quick Tunnel)."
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
        self.logs_window = None

        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(640, 500)
        self.resize(900, 760)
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
        # Всё содержимое — в прокрутку: на маленьких экранах и при
        # масштабировании Windows ничего не сминается и не срезается.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)

        central = QWidget()

        root = QVBoxLayout(central)
        root.setContentsMargins(22, 20, 22, 20)
        root.setSpacing(12)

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

        self.url_status = QLabel("Общий доступ не запущен")
        self.url_status.setObjectName("muted")

        url_layout.addWidget(self.url_status)

        root.addWidget(url_group)

        # ------------------------------------------------------------
        # Tunnel settings
        # ------------------------------------------------------------
        tunnel_group = QGroupBox("Туннель Cloudflare")
        tunnel_layout = QVBoxLayout(tunnel_group)
        tunnel_layout.setContentsMargins(14, 18, 14, 14)
        tunnel_layout.setSpacing(10)

        # Режим: подпись + выпадающий список в одну строку.
        mode_row = QHBoxLayout()
        mode_label = QLabel("Режим:")

        self.tunnel_mode_combo = QComboBox()
        self.tunnel_mode_combo.addItem(
            "Quick Tunnel — временная ссылка", "quick"
        )
        self.tunnel_mode_combo.addItem(
            "Именованный туннель — постоянная ссылка", "named"
        )
        # выставляем режим ДО подключения сигнала, чтобы не дёргать обработчик
        index = 1 if SETTINGS["tunnel_mode"] == "named" else 0
        self.tunnel_mode_combo.setCurrentIndex(index)

        mode_row.addWidget(mode_label)
        mode_row.addWidget(self.tunnel_mode_combo, 1)
        tunnel_layout.addLayout(mode_row)

        # Поля — стандартная форма: подпись справа выровнена, поле
        # занимает всю оставшуюся ширину. Ничего не разъезжается.
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.tunnel_hostname_edit = QLineEdit()
        self.tunnel_hostname_edit.setPlaceholderText(
            "https://media.ваш-домен.ру"
        )
        self.tunnel_hostname_edit.setText(SETTINGS["tunnel_hostname"])
        self.tunnel_hostname_edit.setToolTip(
            "Адрес, выданный командой\n"
            "cloudflared tunnel route dns <имя> media.твой-домен.ру"
        )

        self.tunnel_name_edit = QLineEdit()
        self.tunnel_name_edit.setPlaceholderText("например: mediaserver")
        self.tunnel_name_edit.setText(SETTINGS["tunnel_name"])

        self.tunnel_cred_edit = QLineEdit()
        self.tunnel_cred_edit.setPlaceholderText("можно оставить пустым")
        self.tunnel_cred_edit.setText(SETTINGS["tunnel_cred_file"])
        self.tunnel_cred_edit.setToolTip(
            "Путь к файлу <UUID>.json из папки .cloudflared.\n"
            "Если оставить пустым, cloudflared найдёт его сам."
        )

        self.tunnel_token_edit = QLineEdit()
        self.tunnel_token_edit.setPlaceholderText("можно оставить пустым")
        self.tunnel_token_edit.setText(SETTINGS["tunnel_token"])
        self.tunnel_token_edit.setToolTip(
            "Токен из веб-панели Cloudflare (Zero Trust).\n"
            "Альтернатива паре «имя + cred-файл»."
        )

        for w in (
            self.tunnel_hostname_edit,
            self.tunnel_name_edit,
            self.tunnel_cred_edit,
            self.tunnel_token_edit,
        ):
            w.setMinimumWidth(240)

        self.tunnel_hostname_edit.textEdited.connect(
            lambda t: self._save_tunnel_setting("tunnel_hostname", t)
        )
        self.tunnel_name_edit.textEdited.connect(
            lambda t: self._save_tunnel_setting("tunnel_name", t)
        )
        self.tunnel_cred_edit.textEdited.connect(
            lambda t: self._save_tunnel_setting("tunnel_cred_file", t)
        )
        self.tunnel_token_edit.textEdited.connect(
            lambda t: self._save_tunnel_setting("tunnel_token", t)
        )

        form.addRow("Постоянный адрес:", self.tunnel_hostname_edit)
        form.addRow("Имя / UUID туннеля:", self.tunnel_name_edit)
        form.addRow("Файл ключей (cred):", self.tunnel_cred_edit)
        form.addRow("Токен:", self.tunnel_token_edit)

        tunnel_layout.addLayout(form)

        # Подсказка отдельной строкой снизу — с переносом слов,
        # QVBoxLayout считает высоту таких подписей корректно.
        tunnel_hint = QLabel(
            "Постоянная ссылка требует домен, добавленный в Cloudflare "
            "(бесплатно, карта не нужна), и туннель, созданный один раз "
            "командами cloudflared: login → create → route dns."
        )
        tunnel_hint.setObjectName("muted")
        tunnel_hint.setWordWrap(True)
        tunnel_layout.addWidget(tunnel_hint)

        root.addWidget(tunnel_group)

        self._apply_tunnel_mode_state()
        self.tunnel_mode_combo.currentIndexChanged.connect(
            self.on_tunnel_mode_changed
        )

        # ------------------------------------------------------------
        # Buttons
        # ------------------------------------------------------------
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
        self.open_public_button.clicked.connect(self.open_public_site)
        self.logs_button.clicked.connect(self.open_logs)

        bottom.addWidget(self.open_local_button)
        bottom.addWidget(self.open_public_button)
        bottom.addStretch()
        bottom.addWidget(self.logs_button)

        root.addLayout(bottom)

        # Settings
        settings_group = QGroupBox("Запуск")
        settings_layout = QHBoxLayout(settings_group)
        settings_layout.setContentsMargins(14, 14, 14, 14)

        self.autostart_checkbox = QCheckBox(
            "Запускать вместе с Windows"
        )
        self.autostart_checkbox.setChecked(SETTINGS["autostart_windows"])
        self.autostart_checkbox.toggled.connect(self.toggle_autostart)
        self.autostart_checkbox.setEnabled(is_windows())

        self.minimized_checkbox = QCheckBox(
            "После запуска Windows — сразу в трей"
        )
        self.minimized_checkbox.setChecked(SETTINGS["start_minimized"])
        self.minimized_checkbox.toggled.connect(self.toggle_start_minimized)

        self.recovery_checkbox = QCheckBox(
            "Автовосстановление процессов"
        )
        self.recovery_checkbox.setChecked(SETTINGS["auto_recover"])
        self.recovery_checkbox.toggled.connect(self.toggle_recovery)

        settings_layout.addWidget(self.autostart_checkbox)
        settings_layout.addWidget(self.minimized_checkbox)
        settings_layout.addWidget(self.recovery_checkbox)

        root.addWidget(settings_group)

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

        scroll.setWidget(central)
        self.setCentralWidget(scroll)

    # --------------------------------------------------------
    # SIGNALS
    # --------------------------------------------------------

    def _connect_signals(self):
        self.manager.signals.line.connect(self.on_log)
        self.manager.signals.public_url.connect(self.on_public_url)
        self.manager.signals.process_state.connect(self.on_process_state)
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
                    "Общий доступ активен", "running"
                )
            else:
                self.cloudflare_card.set_status(
                    "Не запущен", "stopped"
                )

        self._update_buttons()
        self._update_tray_icon()

    def _update_tray_icon(self):
        if self.server_running and self.cloudflare_running:
            state = "running"
        elif self.server_running or self.cloudflare_running:
            state = "partial"
        else:
            state = "stopped"
        self.tray.setIcon(make_status_icon(state))

    def _update_buttons(self):
        self.start_button.setEnabled(not self.server_running)
        self.restart_button.setEnabled(self.server_running)
        self.stop_button.setEnabled(self.server_running)

        self.cloudflare_start_button.setEnabled(not self.cloudflare_running)
        self.cloudflare_restart_button.setEnabled(self.cloudflare_running)
        self.cloudflare_stop_button.setEnabled(self.cloudflare_running)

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
            self.url_status.setText("Общий доступ не запущен")
            self.url_status.setProperty("state", "")

        self.url_status.style().unpolish(self.url_status)
        self.url_status.style().polish(self.url_status)

        self._update_buttons()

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

        if self.logs_window:
            try:
                self.logs_window.add_line(source, text)
            except RuntimeError:
                self.logs_window = None

    def on_error(self, message):
        self.footer_status.setText("Ошибка")

        QMessageBox.critical(self, "MediaServer Manager", message)

    def open_logs(self):
        if self.logs_window:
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
        SETTINGS["autostart_windows"] = enabled
        save_settings(SETTINGS)

        if enable_windows_autostart(enabled):
            self.footer_status.setText(
                "Автозапуск Windows " +
                ("включён" if enabled else "выключен")
            )
        else:
            # Теперь показываем настоящую причину, а не просто «не удалось».
            reason = AUTOSTART_ERROR or "неизвестная причина"
            self.footer_status.setText("Не удалось изменить автозапуск")
            self.manager.log("ERROR", f"Ошибка автозапуска: {reason}")

    def toggle_start_minimized(self, enabled):
        SETTINGS["start_minimized"] = enabled
        save_settings(SETTINGS)
        self.footer_status.setText(
            "После запуска Windows окно " +
            ("будет скрыто в трей" if enabled else "будет показано")
        )

    def toggle_recovery(self, enabled):
        global AUTO_RECOVER
        AUTO_RECOVER = enabled
        SETTINGS["auto_recover"] = enabled
        save_settings(SETTINGS)
        self.footer_status.setText(
            "Автовосстановление " +
            ("включено" if enabled else "выключено")
        )

    # --------------------------------------------------------
    # TUNNEL SETTINGS
    # --------------------------------------------------------

    def _apply_tunnel_mode_state(self):
        named = self.tunnel_mode_combo.currentData() == "named"
        for w in (
            self.tunnel_hostname_edit,
            self.tunnel_name_edit,
            self.tunnel_cred_edit,
            self.tunnel_token_edit,
        ):
            w.setEnabled(named)

    def on_tunnel_mode_changed(self, index):
        mode = self.tunnel_mode_combo.currentData()
        SETTINGS["tunnel_mode"] = mode
        save_settings(SETTINGS)
        self._apply_tunnel_mode_state()

        if mode == "named":
            self.footer_status.setText(
                "Режим: именованный туннель (постоянная ссылка)"
            )
        else:
            self.footer_status.setText(
                "Режим: Quick Tunnel (временная ссылка)"
            )

    def _save_tunnel_setting(self, key, value):
        SETTINGS[key] = value.strip()
        save_settings(SETTINGS)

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

        self.copy_selected_button = QPushButton("Копировать выделенное")
        self.copy_all_button = QPushButton("Копировать всё")
        self.clear_button = QPushButton("Очистить")

        self.copy_selected_button.clicked.connect(self.copy_selected)
        self.copy_all_button.clicked.connect(self.copy_all)
        self.clear_button.clicked.connect(lambda: self.text.clear())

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

        self._ensure_single_instance()

        self.signals = LogSignals()
        self.manager = ProcessManager(self.signals)

        # Включаем автозапуск с Windows (при первом запуске — автоматически).
        self._ensure_autostart()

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

    # --------------------------------------------------------
    # ОДИН ЭКЗЕМПЛЯР
    # --------------------------------------------------------

    def _ensure_single_instance(self):
        """Не даём запустить второй экземпляр Manager."""
        if not HAVE_QTNETWORK:
            return

        sock = QLocalSocket()
        sock.connectToServer(INSTANCE_KEY)
        if sock.waitForConnected(300):
            sock.disconnectFromServer()
            if CLI_AUTORUN:
                # Windows уже запустила копию (пользователь опередил
                # автозагрузку) — тихо выходим.
                sys.exit(0)
            QMessageBox.information(
                None,
                APP_NAME,
                "MediaServer Manager уже запущен.\n\n"
                "Посмотри в системный трей (возможно, стрелка рядом "
                "с часами).",
            )
            sys.exit(0)

        QLocalServer.removeServer(INSTANCE_KEY)
        self.instance_server = QLocalServer()
        self.instance_server.listen(INSTANCE_KEY)

    # --------------------------------------------------------
    # АВТОЗАПУСК
    # --------------------------------------------------------

    def _ensure_autostart(self):
        """
        При первом запуске включает автозапуск автоматически.
        Дальше следит, чтобы ключ в реестре не потерялся (антивирус,
        перенос папки, ручное удаление) и восстанавливает его.
        """
        if not is_windows():
            return

        first_run = not SETTINGS_PATH.exists()
        if first_run:
            SETTINGS["autostart_windows"] = True

        if SETTINGS["autostart_windows"]:
            if get_windows_autostart_command() != build_autostart_command():
                if enable_windows_autostart(True):
                    self.manager.log(
                        "LAUNCHER",
                        "Автозапуск с Windows включён (HKCU\\Run).",
                    )
                else:
                    reason = AUTOSTART_ERROR or "неизвестная причина"
                    self.manager.log(
                        "ERROR",
                        f"Не удалось включить автозапуск: {reason}",
                    )
        elif is_windows_autostart_enabled():
            enable_windows_autostart(False)

        if first_run:
            save_settings(SETTINGS)

    # --------------------------------------------------------
    # TRAY
    # --------------------------------------------------------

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
        cloud_start.triggered.connect(self.manager.start_cloudflare)
        menu.addAction(cloud_start)

        cloud_restart = QAction("Перезапустить общий доступ", menu)
        cloud_restart.triggered.connect(self.manager.restart_cloudflare)
        menu.addAction(cloud_restart)

        cloud_stop = QAction("Остановить общий доступ", menu)
        cloud_stop.triggered.connect(self.manager.stop_cloudflare)
        menu.addAction(cloud_stop)

        menu.addSeparator()

        local = QAction("Открыть локальный сайт", menu)
        local.triggered.connect(lambda: webbrowser.open(SERVER_URL))
        menu.addAction(local)

        public = QAction("Открыть общий сайт", menu)
        public.triggered.connect(self.window.open_public_site)
        menu.addAction(public)

        copy = QAction("Копировать общую ссылку", menu)
        copy.triggered.connect(self.window.copy_public_url)
        menu.addAction(copy)

        logs = QAction("Открыть логи", menu)
        logs.triggered.connect(self.window.open_logs)
        menu.addAction(logs)

        menu.addSeparator()

        exit_action = QAction("Полностью выйти", menu)
        exit_action.triggered.connect(self.window.real_close)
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

    # --------------------------------------------------------
    # START
    # --------------------------------------------------------

    def start(self):
        if not self.tray.isVisible():
            self.tray.show()

        if AUTOSTART_SERVER:
            self.manager.start_server()

        def start_cloud():
            if AUTOSTART_CLOUDFLARE:
                self.manager.start_cloudflare()

        # Дать FastAPI время на bind порта.
        QTimer.singleShot(1200, start_cloud)

        # Windows запустила Manager сама (--autorun) и включён старт
        # в трей — окно не показываем.
        if CLI_AUTORUN and SETTINGS["start_minimized"]:
            self.window.hide()
            self.tray.showMessage(
                APP_NAME,
                "MediaServer запущен в фоне. Сервер и туннель "
                "поднимаются автоматически.",
                QSystemTrayIcon.Information,
                2500,
            )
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

QScrollArea {
    border: none;
    background: #181a1f;
}

QScrollBar:vertical {
    background: #14161a;
    width: 12px;
    margin: 0;
}

QScrollBar::handle:vertical {
    background: #343941;
    border-radius: 6px;
    min-height: 30px;
}

QScrollBar::handle:vertical:hover {
    background: #3d434d;
}

QScrollBar::add-line:vertical,
QScrollBar::sub-line:vertical {
    height: 0;
    width: 0;
}

QScrollBar::add-page:vertical,
QScrollBar::sub-page:vertical {
    background: none;
}

QScrollBar:horizontal {
    background: #14161a;
    height: 12px;
    margin: 0;
}

QScrollBar::handle:horizontal {
    background: #343941;
    border-radius: 6px;
    min-width: 30px;
}

QScrollBar::handle:horizontal:hover {
    background: #3d434d;
}

QScrollBar::add-line:horizontal,
QScrollBar::sub-line:horizontal {
    height: 0;
    width: 0;
}

QScrollBar::add-page:horizontal,
QScrollBar::sub-page:horizontal {
    background: none;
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

QLineEdit:disabled {
    color: #5d6570;
}

QComboBox {
    background: #111317;
    border: 1px solid #30353d;
    border-radius: 7px;
    padding: 8px 11px;
    color: #e8eaed;
}

QComboBox:hover {
    border: 1px solid #4d5968;
}

QComboBox::drop-down {
    border: none;
    width: 22px;
}

QComboBox QAbstractItemView {
    background: #202329;
    border: 1px solid #343941;
    selection-background-color: #30363f;
    color: #e7e9ec;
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