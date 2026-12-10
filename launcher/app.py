"""Local Web UI & process manager for Lumine 2 (Native Windows Server + Windows Client).

Uses only the Python standard library so it runs immediately with client/.venv
or any system Python 3.10+.
"""

from __future__ import annotations

import collections
import json
import mimetypes
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER_DIR = Path(__file__).resolve().parent
SERVER_DIR = REPO_ROOT / "server"
CLIENT_DIR = REPO_ROOT / "client"
MODELS_DIR = REPO_ROOT / "models"
MODEL_CATALOG: list[dict[str, str]] = [
    {
        "id": "w4a16",
        "label": "W4A16 Ultra-Light (sho0501, ~6.1 GB — Default for 12–16 GB GPUs)",
        "repo_id": "sho0501/Lumine2-EN-W4A16",
        "dir": str(MODELS_DIR / "w4a16"),
    },
    {
        "id": "int8-w4a16",
        "label": "INT8 + W4A16-GPTQ (DeSinc, ~7.3 GB — Default for 24 GB+ / Option for 16 GB; tight on ≤12 GB)",
        "repo_id": "DeSinc/Lumine2-EN-INT8-W4A16-GPTQ",
        "dir": str(MODELS_DIR / "int8-w4a16"),
    },
]


def _detect_gpu_vram_gb() -> float | None:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            text=True,
            timeout=3,
            stderr=subprocess.DEVNULL,
        ).strip()
        first = out.splitlines()[0].strip()
        return round(float(first) / 1024.0, 1)
    except Exception:
        return None


DETECTED_VRAM_GB = _detect_gpu_vram_gb()
_RECOMMENDED_MODEL_ID = "int8-w4a16" if (DETECTED_VRAM_GB is not None and DETECTED_VRAM_GB >= 20.0) else "w4a16"
DEFAULT_HF_MODEL_REPO = os.environ.get(
    "LUMINE_HF_MODEL_REPO",
    "DeSinc/Lumine2-EN-INT8-W4A16-GPTQ" if _RECOMMENDED_MODEL_ID == "int8-w4a16" else "sho0501/Lumine2-EN-W4A16",
)
DEFAULT_MODEL_DIR = (
    MODELS_DIR / _RECOMMENDED_MODEL_ID
    if (MODELS_DIR / _RECOMMENDED_MODEL_ID / "config.json").is_file() or not (REPO_ROOT / "model" / "config.json").is_file()
    else REPO_ROOT / "model"
)
SERVER_PYTHON = SERVER_DIR / ".venv-windows" / "Scripts" / "python.exe"
SERVER_CACHE_DIR = SERVER_DIR / ".install-cache-windows"
CLIENT_PYTHON = CLIENT_DIR / ".venv" / "Scripts" / "python.exe"
CLIENT_CONFIG_PATH = CLIENT_DIR / "config.json"
PROMPTS_GAMES_DIR = CLIENT_DIR / "prompts" / "games"
USER_SETTINGS_PATH = LAUNCHER_DIR / "user_settings.json"

UI_HOST = os.environ.get("LUMINE_UI_HOST", "127.0.0.1")
UI_PORT = int(os.environ.get("LUMINE_UI_PORT", "7860"))
SESSION_TOKEN = secrets.token_urlsafe(24)


def win_to_wsl_path(path_str: str) -> str:
    """Convert a Windows path like C:\\Users\\... to /mnt/c/Users/..."""
    raw = path_str.strip()
    if raw.startswith("/"):
        return raw
    p = Path(raw)
    if p.drive:
        drive_letter = p.drive[0].lower()
        rest = p.as_posix()[len(p.drive):].lstrip("/")
        return f"/mnt/{drive_letter}/{rest}"
    return raw.replace("\\", "/")


class ManagedProcess:
    """Wraps a subprocess and captures its merged stdout/stderr into a ring buffer."""

    def __init__(self, name: str, max_lines: int = 800, on_line: Any = None) -> None:
        self.name = name
        self.proc: subprocess.Popen[str] | None = None
        self.logs: collections.deque[str] = collections.deque(maxlen=max_lines)
        self.lock = threading.Lock()
        self.started_at: float | None = None
        self.last_exit_code: int | None = None
        self.last_command: str = ""
        self.on_line = on_line

    def append_log(self, line: str) -> None:
        clean = line.rstrip()
        ts = datetime.now().strftime("%H:%M:%S")
        with self.lock:
            self.logs.append(f"[{ts}] {clean}")
        if self.on_line is not None:
            try:
                self.on_line(clean, ts)
            except Exception:
                pass

    def is_running(self) -> bool:
        with self.lock:
            return self.proc is not None and self.proc.poll() is None

    def start(
        self,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        display_cmd: str = "",
    ) -> tuple[bool, str]:
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                return False, f"{self.name} is already running."
            self.logs.clear()
            self.last_exit_code = None
            self.last_command = display_cmd or " ".join(cmd)
            self.started_at = time.time()

        self.append_log(f"Starting: {self.last_command}")
        try:
            creationflags = 0
            if os.name == "nt":
                creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd) if cwd else None,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )
        except Exception as exc:
            self.append_log(f"Failed to start {self.name}: {exc}")
            return False, f"Failed to start {self.name}: {exc}"

        with self.lock:
            self.proc = proc

        reader = threading.Thread(target=self._pump_output, args=(proc,), daemon=True)
        reader.start()
        return True, f"{self.name} started."

    def _pump_output(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                self.append_log(line)
        except Exception as exc:
            self.append_log(f"[log reader error] {exc}")
        finally:
            code = proc.wait()
            with self.lock:
                self.last_exit_code = code
                if self.proc is proc:
                    self.proc = None
            self.append_log(f"{self.name} exited with code {code}.")

    def stop(self, *, wsl_pkill_pattern: str | None = None) -> tuple[bool, str]:
        with self.lock:
            proc = self.proc

        if wsl_pkill_pattern:
            try:
                subprocess.run(
                    ["wsl.exe", "-e", "bash", "-lc", f"pkill -f '{wsl_pkill_pattern}' || true"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8,
                )
            except Exception:
                pass

        if proc is None or proc.poll() is not None:
            if wsl_pkill_pattern:
                self.append_log("Sent stop signal to WSL server.")
                return True, f"{self.name} stopped."
            return True, f"{self.name} is not running."

        self.append_log(f"Stopping {self.name}...")
        try:
            if os.name == "nt":
                proc.send_signal(signal.CTRL_BREAK_EVENT)
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            else:
                proc.terminate()
                proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

        return True, f"{self.name} stopped."

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            running = self.proc is not None and self.proc.poll() is None
            return {
                "running": running,
                "pid": self.proc.pid if running and self.proc else None,
                "started_at": self.started_at,
                "last_exit_code": self.last_exit_code,
                "last_command": self.last_command,
                "logs": list(self.logs),
            }


STEP_LINE_RE = re.compile(
    r"Step:\s*(\d+),\s*reasoning=(True|False),\s*status=([^,]+),\s*Thought:\s*(.*?),\s*Action:\s*(.*)$"
)
CROP_LINE_RE = re.compile(r"Capture window crop updated:\s*(.+)$")


class LumineManager:
    """Coordinates server, client, setup, and live health checks."""

    def __init__(self) -> None:
        self.server_proc = ManagedProcess("Server (Windows)")
        self.client_proc = ManagedProcess("Client (Windows)", on_line=self._on_client_line)
        self.setup_proc = ManagedProcess("Setup")
        self.server_port = 8000
        self.server_model_path = str(DEFAULT_MODEL_DIR)
        self._health_lock = threading.Lock()
        self._cached_health: dict[str, Any] = {"reachable": False}
        self._telemetry_lock = threading.Lock()
        self._step_times: collections.deque[float] = collections.deque(maxlen=12)
        self._telemetry: dict[str, Any] = self._empty_telemetry()
        self._health_thread = threading.Thread(target=self._health_loop, daemon=True)
        self._health_thread.start()

    @staticmethod
    def _empty_telemetry() -> dict[str, Any]:
        return {
            "latest_thought": "",
            "latest_thought_step": None,
            "latest_thought_time": "",
            "thought_history": [],
            "latest_step": 0,
            "latest_action": "",
            "live_hz": None,
            "crop_info": "",
        }

    def _on_client_line(self, line: str, ts: str) -> None:
        crop_m = CROP_LINE_RE.search(line)
        if crop_m:
            with self._telemetry_lock:
                self._telemetry["crop_info"] = crop_m.group(1).strip()
            return
        m = STEP_LINE_RE.search(line)
        if not m:
            return
        step_num = int(m.group(1))
        reasoning = m.group(2) == "True"
        thought = m.group(4).strip()
        action = m.group(5).strip()
        now = time.monotonic()
        with self._telemetry_lock:
            self._step_times.append(now)
            hz = None
            if len(self._step_times) >= 2:
                dt = self._step_times[-1] - self._step_times[0]
                if dt > 0:
                    hz = round((len(self._step_times) - 1) / dt, 2)
            self._telemetry["latest_step"] = step_num
            self._telemetry["latest_action"] = action
            self._telemetry["live_hz"] = hz
            if reasoning and thought:
                self._telemetry["latest_thought"] = thought
                self._telemetry["latest_thought_step"] = step_num
                self._telemetry["latest_thought_time"] = ts
                hist = self._telemetry["thought_history"]
                hist.insert(0, {"step": step_num, "time": ts, "text": thought})
                if len(hist) > 6:
                    del hist[6:]

    def get_telemetry(self) -> dict[str, Any]:
        with self._telemetry_lock:
            return {
                **self._telemetry,
                "thought_history": list(self._telemetry["thought_history"]),
            }

    def _health_loop(self) -> None:
        while True:
            result = self.poll_server_health()
            with self._health_lock:
                self._cached_health = result
            time.sleep(1.5)

    def get_cached_health(self) -> dict[str, Any]:
        with self._health_lock:
            return dict(self._cached_health)

    def check_environment(self) -> dict[str, Any]:
        model_dir = Path(self.server_model_path) if self.server_model_path else DEFAULT_MODEL_DIR
        has_config = (model_dir / "config.json").is_file()
        shards = sorted(p.name for p in model_dir.glob("*.safetensors")) if model_dir.is_dir() else []
        server_venv = SERVER_PYTHON.is_file()
        client_venv = CLIENT_PYTHON.is_file()
        models_info = [
            {
                **m,
                "installed": (Path(m["dir"]) / "config.json").is_file(),
            }
            for m in MODEL_CATALOG
        ]
        return {
            "repo_root": str(REPO_ROOT),
            "default_model_path": str(DEFAULT_MODEL_DIR),
            "default_model_wsl": win_to_wsl_path(str(DEFAULT_MODEL_DIR)),
            "model_config_found": has_config,
            "model_shards_count": len(shards),
            "server_venv_ready": server_venv,
            "client_venv_ready": client_venv,
            "start_ampere_exists": (SERVER_DIR / "install_windows.ps1").is_file(),
            "default_hf_repo": DEFAULT_HF_MODEL_REPO,
            "recommended_model_id": _RECOMMENDED_MODEL_ID,
            "detected_vram_gb": DETECTED_VRAM_GB,
            "models": models_info,
        }

    def list_games(self) -> dict[str, Any]:
        cfg: dict[str, Any] = {}
        if CLIENT_CONFIG_PATH.is_file():
            try:
                cfg = json.loads(CLIENT_CONFIG_PATH.read_text(encoding="utf-8"))
            except Exception:
                cfg = {}
        games_cfg = cfg.get("games", {})
        default_inst = cfg.get("default_instruction", "Progress through the main storyline")
        prompts = sorted(p.stem for p in PROMPTS_GAMES_DIR.glob("*.txt")) if PROMPTS_GAMES_DIR.is_dir() else []
        items = []
        for name in prompts:
            entry = games_cfg.get(name, {})
            if name.endswith(("_en", "-en")):
                lang = "en"
                base = name[:-3]
            elif name.endswith(("_cn", "-cn", "_zh", "-zh")):
                lang = "zh"
                base = name[:-3]
            else:
                lang = "zh"
                base = name
            label_overrides = {
                "general_pc_game": "General PC Game (Any Game)",
                "half_life_2": "Half-Life 2",
                "portal_1": "Portal 1",
                "garrys_mod": "Garry's Mod (Sandbox)",
                "halo_2_mcc": "Halo 2 (MCC)",
                "skyrim": "Skyrim",
                "minecraft": "Minecraft",
                "spider_man_2": "Spider-Man 2",
                "cyberpunk_2077": "Cyberpunk 2077",
                "genshin_impact": "Genshin Impact",
            }
            label = label_overrides.get(base, base.replace("_", " ").replace("-", " ").title())
            items.append({
                "id": name,
                "label": label,
                "lang": lang,
                "process_name": entry.get("process_name", ""),
                "instruction": entry.get("instruction", default_inst),
            })
        return {"games": items, "default_instruction": default_inst}

    def poll_server_health(self, port: int | None = None) -> dict[str, Any]:
        p = port or self.server_port
        url = f"http://127.0.0.1:{p}/health"
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                try:
                    data = json.loads(body)
                except Exception:
                    data = {"raw": body}
                return {"reachable": True, "http_status": resp.status, "data": data}
        except Exception as exc:
            return {"reachable": False, "error": str(exc)}

    def reset_server_session(self, port: int | None = None) -> tuple[bool, str]:
        p = port or self.server_port
        url = f"http://127.0.0.1:{p}/reset"
        try:
            req = urllib.request.Request(url, data=b"{}", method="POST", headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                return True, f"Session reset (HTTP {resp.status})."
        except Exception as exc:
            return False, f"Failed to reset session: {exc}"

    def list_windows(self) -> list[dict[str, Any]]:
        if os.name != "nt":
            return []
        try:
            import psutil
            import win32gui
            import win32process
        except Exception:
            return []
        results: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        def cb(hwnd: int, _: Any) -> bool:
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    return True
                title = (win32gui.GetWindowText(hwnd) or "").strip()
                if not title:
                    return True
                left, top, right, bottom = win32gui.GetWindowRect(hwnd)
                w, h = right - left, bottom - top
                if w < 100 or h < 60:
                    return True
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                try:
                    proc_name = psutil.Process(pid).name()
                except Exception:
                    return True
                key = (proc_name.lower(), title)
                if key in seen:
                    return True
                seen.add(key)
                results.append({
                    "hwnd": hwnd,
                    "pid": pid,
                    "process_name": proc_name,
                    "title": title,
                    "width": w,
                    "height": h,
                })
            except Exception:
                pass
            return True

        try:
            win32gui.EnumWindows(cb, None)
        except Exception:
            return []
        results.sort(key=lambda x: (x["process_name"].lower(), x["title"].lower()))
        return results

    def pick_window_by_click(self, timeout_secs: float = 10.0) -> tuple[bool, dict[str, Any]]:
        if os.name != "nt":
            return False, {"message": "Window picker is only supported on Windows."}
        try:
            import ctypes
            from ctypes import wintypes
            import psutil
            import win32gui
            import win32process
        except Exception as exc:
            return False, {"message": f"Missing Windows UI modules: {exc}"}

        user32 = ctypes.windll.user32
        VK_LBUTTON = 0x01
        GA_ROOT = 2

        # Wait for the initial button-click release so we don't capture the browser itself.
        release_deadline = time.monotonic() + 2.0
        while time.monotonic() < release_deadline:
            if not (user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000):
                break
            time.sleep(0.02)
        time.sleep(0.08)

        deadline = time.monotonic() + timeout_secs
        while time.monotonic() < deadline:
            if user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000:
                pt = wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                hwnd = user32.WindowFromPoint(pt)
                if hwnd:
                    root = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
                    title = (win32gui.GetWindowText(root) or "").strip()
                    _, pid = win32process.GetWindowThreadProcessId(root)
                    try:
                        proc_name = psutil.Process(pid).name()
                    except Exception:
                        proc_name = ""
                    if proc_name:
                        return True, {
                            "process_name": proc_name,
                            "title": title,
                            "hwnd": int(root),
                            "message": f"Picked {proc_name} ({title or 'untitled'})",
                        }
            time.sleep(0.02)
        return False, {"message": "Timed out waiting for a window click."}

    def load_user_settings(self) -> dict[str, Any]:
        if USER_SETTINGS_PATH.is_file():
            try:
                data = json.loads(USER_SETTINGS_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("last", {})
                    data.setdefault("presets", {})
                    return data
            except Exception:
                pass
        return {"last": {}, "presets": {}}

    def _write_user_settings(self, data: dict[str, Any]) -> None:
        USER_SETTINGS_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    def save_last_settings(self, fields: dict[str, Any]) -> dict[str, Any]:
        data = self.load_user_settings()
        data["last"] = fields
        self._write_user_settings(data)
        return data

    def save_preset(self, name: str, fields: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        clean = name.strip()
        if not clean:
            return False, {"message": "Preset name cannot be empty."}
        data = self.load_user_settings()
        data["presets"][clean] = fields
        data["last"] = fields
        self._write_user_settings(data)
        return True, {"message": f"Saved preset '{clean}'.", "settings": data}

    def delete_preset(self, name: str) -> tuple[bool, dict[str, Any]]:
        data = self.load_user_settings()
        if name in data["presets"]:
            del data["presets"][name]
            self._write_user_settings(data)
            return True, {"message": f"Deleted preset '{name}'.", "settings": data}
        return False, {"message": f"Preset '{name}' not found.", "settings": data}

    def start_server(self, opts: dict[str, Any]) -> tuple[bool, str]:
        if not SERVER_PYTHON.is_file():
            return False, "Native Windows Server environment not found. Click 'Install / Repair Server' first."

        model_path_raw = str(opts.get("model_path") or DEFAULT_MODEL_DIR).strip()
        self.server_model_path = model_path_raw
        port = int(opts.get("port", 8000))
        self.server_port = port

        mode = str(opts.get("mode", "reasoning"))
        max_len = int(opts.get("max_len", 16384))
        mtp_kv_len = int(opts.get("mtp_kv_len", 4096))
        action_window = int(opts.get("action_window_frames", 20))
        force_thinking = int(opts.get("force_thinking_steps", 25))
        history_rounds = int(opts.get("reasoning_history_rounds", 6))
        reasoning_temp = float(opts.get("reasoning_temperature", 0.7))
        disable_reasoning_draft = bool(opts.get("disable_reasoning_draft", False))
        fast_w8a8_prefill = bool(opts.get("fast_w8a8_prefill", False))
        pinned_embed_offload = bool(opts.get("pinned_embed_offload", True))
        kv_cache_dtype = str(opts.get("kv_cache_dtype") or "bf16").strip()
        idle_reset = int(opts.get("idle_reset_secs", 3600))

        cmd = [
            str(SERVER_PYTHON),
            "-m",
            "sash.server",
            "--port",
            str(port),
            "--idle-reset-secs",
            str(idle_reset),
            "--no-reasoning" if mode == "instant" else "--reasoning",
        ]

        triton_cache = SERVER_CACHE_DIR / "triton"
        xdg_cache = SERVER_CACHE_DIR / "xdg"
        triton_cache.mkdir(parents=True, exist_ok=True)
        xdg_cache.mkdir(parents=True, exist_ok=True)

        env = os.environ.copy()
        env.update({
            "MODEL_PATH": model_path_raw,
            "ATTENTION_BACKEND": "portable",
            "MAX_LEN": str(max_len),
            "MTP_KV_LEN": str(mtp_kv_len),
            "ACTION_WINDOW_FRAMES": str(action_window),
            "FORCE_THINKING_STEPS": str(force_thinking),
            "REASONING_HISTORY_ROUNDS": str(history_rounds),
            "REASONING_TEMPERATURE": str(reasoning_temp),
            "KV_CACHE_DTYPE": kv_cache_dtype,
            "PINNED_EMBED_OFFLOAD": "1" if pinned_embed_offload else "0",
            "AMPERE_FAST_W8A8_PREFILL": "1" if fast_w8a8_prefill else "0",
            "TRITON_CACHE_DIR": str(triton_cache),
            "XDG_CACHE_HOME": str(xdg_cache),
            "PYTHONUNBUFFERED": "1",
        })
        if disable_reasoning_draft:
            env["REASONING_DRAFT_VOCAB"] = "0"
        w8a8_note = ", FAST_W8A8_PREFILL=1" if fast_w8a8_prefill else ""
        return self.server_proc.start(
            cmd,
            cwd=SERVER_DIR,
            env=env,
            display_cmd=f"python -m sash.server --port {port} --idle-reset-secs {idle_reset} ({mode}, MODEL_PATH={model_path_raw}{w8a8_note})",
        )

    def stop_server(self) -> tuple[bool, str]:
        return self.server_proc.stop()

    def start_client(self, opts: dict[str, Any]) -> tuple[bool, str]:
        if not CLIENT_PYTHON.is_file():
            return False, "Client virtual environment not found. Click 'Install Client' first."

        game = str(opts.get("game") or "").strip()
        if not game:
            return False, "Please select a game prompt."

        instruction = str(opts.get("instruction") or "").strip()
        process_name = str(opts.get("process_name") or "").strip()
        start_delay = float(opts.get("start_delay", 5))
        max_steps = int(opts.get("max_steps", 0))
        monitor_index = int(opts.get("monitor_index", 1))
        frame_size = str(opts.get("frame_size") or "1280x720").strip()
        crop_window = bool(opts.get("crop_window", True))
        handoff_grace_ms = float(opts.get("handoff_grace_ms", 750))
        user_mouse_pause_ms = float(opts.get("user_mouse_pause_ms", 750))
        api_url = str(opts.get("api_url") or f"http://127.0.0.1:{self.server_port}/v1/chat/completions").strip()

        with self._telemetry_lock:
            self._step_times.clear()
            self._telemetry = self._empty_telemetry()

        cmd = [
            str(CLIENT_PYTHON),
            "run.py",
            "--game",
            game,
            "--start-delay",
            str(start_delay),
            "--max-steps",
            str(max_steps),
            "--monitor-index",
            str(monitor_index),
            "--frame-size",
            frame_size,
            "--handoff-grace-ms",
            str(handoff_grace_ms),
            "--user-mouse-pause-ms",
            str(user_mouse_pause_ms),
        ]
        if not crop_window:
            cmd.append("--no-crop-window")
        if process_name:
            cmd.extend(["--process-name", process_name])
        if instruction:
            cmd.extend(["--instruction", instruction])

        env = os.environ.copy()
        env["MODEL_API_URL"] = api_url
        env["PYTHONUNBUFFERED"] = "1"
        return self.client_proc.start(cmd, cwd=CLIENT_DIR, env=env)

    def stop_client(self) -> tuple[bool, str]:
        return self.client_proc.stop()

    def download_model(self, repo_id: str | None = None, target_dir: str | None = None) -> tuple[bool, str]:
        hf_repo = (repo_id or DEFAULT_HF_MODEL_REPO).strip()
        if not hf_repo:
            return False, "Hugging Face repo ID cannot be empty."
        if not SERVER_PYTHON.is_file():
            return False, "Install the Native Windows Server environment first (provides huggingface_hub)."
        dest = Path(target_dir).resolve() if target_dir else DEFAULT_MODEL_DIR
        dest.mkdir(parents=True, exist_ok=True)
        py_snippet = (
            "from huggingface_hub import snapshot_download; "
            f"print('Downloading {hf_repo} -> {str(dest)} ...', flush=True); "
            f"snapshot_download(repo_id={hf_repo!r}, local_dir={str(dest)!r}); "
            "print('Model download complete!', flush=True)"
        )
        cmd = [str(SERVER_PYTHON), "-c", py_snippet]
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        return self.setup_proc.start(cmd, cwd=REPO_ROOT, env=env, display_cmd=f"Download {hf_repo} -> {dest}")

    def run_setup(self, target: str) -> tuple[bool, str]:
        if target == "client":
            cmd = [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(CLIENT_DIR / "install.ps1"),
            ]
            return self.setup_proc.start(cmd, cwd=CLIENT_DIR, display_cmd="powershell -File client/install.ps1")
        if target == "server":
            cmd = [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(SERVER_DIR / "install_windows.ps1"),
            ]
            return self.setup_proc.start(cmd, cwd=SERVER_DIR, display_cmd="powershell -File server/install_windows.ps1")
        return False, f"Unknown setup target: {target}"

    def shutdown_all(self) -> None:
        self.stop_client()
        self.stop_server()
        self.setup_proc.stop()


MANAGER = LumineManager()


class RequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        # Suppress noisy per-poll access logs in console.
        return

    def _send_bytes(self, content_type: str, data: bytes, status: int = HTTPStatus.OK, no_store: bool = False) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            if no_store:
                self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self._send_bytes("application/json; charset=utf-8", raw, status=status, no_store=True)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        body = self.rfile.read(length)
        try:
            return json.loads(body.decode("utf-8"))
        except Exception:
            return {}

    def _check_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        allowed = {f"127.0.0.1:{UI_PORT}", f"localhost:{UI_PORT}", f"{UI_HOST.lower()}:{UI_PORT}"}
        if host not in allowed:
            self._send_json({"error": "Forbidden host"}, status=HTTPStatus.FORBIDDEN)
            return False
        return True

    def _check_api_auth(self) -> bool:
        if not self._check_host():
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin:
            allowed_origins = {
                f"http://127.0.0.1:{UI_PORT}",
                f"http://localhost:{UI_PORT}",
                f"http://{UI_HOST.lower()}:{UI_PORT}",
            }
            if origin not in allowed_origins:
                self._send_json({"error": "Forbidden origin"}, status=HTTPStatus.FORBIDDEN)
                return False
        tok = (self.headers.get("X-Lumine-Token") or "").strip()
        if not secrets.compare_digest(tok, SESSION_TOKEN):
            self._send_json({"error": "Invalid session token"}, status=HTTPStatus.FORBIDDEN)
            return False
        return True

    def do_GET(self) -> None:
        if not self._check_host():
            return
        path = self.path.split("?", 1)[0]
        if path == "/" or path == "/index.html":
            html_text = (LAUNCHER_DIR / "index.html").read_text(encoding="utf-8")
            html_text = html_text.replace("__LUMINE_TOKEN__", SESSION_TOKEN)
            self._send_bytes("text/html; charset=utf-8", html_text.encode("utf-8"), no_store=True)
            return

        if path.startswith("/api/") and not self._check_api_auth():
            return

        if path == "/api/status":
            health = MANAGER.get_cached_health()
            self._send_json({
                "env": MANAGER.check_environment(),
                "server_port": MANAGER.server_port,
                "server_health": health,
                "server": MANAGER.server_proc.snapshot(),
                "client": MANAGER.client_proc.snapshot(),
                "setup": MANAGER.setup_proc.snapshot(),
                "telemetry": MANAGER.get_telemetry(),
            })
            return

        if path == "/api/games":
            self._send_json(MANAGER.list_games())
            return

        if path == "/api/windows":
            self._send_json({"windows": MANAGER.list_windows()})
            return

        if path == "/api/settings":
            self._send_json(MANAGER.load_user_settings())
            return

        # Serve any static file inside launcher/
        candidate = (LAUNCHER_DIR / path.lstrip("/")).resolve()
        if candidate.is_file() and LAUNCHER_DIR in candidate.parents:
            ctype, _ = mimetypes.guess_type(str(candidate))
            data = candidate.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if not self._check_api_auth():
            return
        path = self.path.split("?", 1)[0]
        data = self._read_json()

        if path == "/api/server/start":
            ok, msg = MANAGER.start_server(data)
            self._send_json({"ok": ok, "message": msg}, status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
            return
        if path == "/api/server/stop":
            ok, msg = MANAGER.stop_server()
            self._send_json({"ok": ok, "message": msg})
            return
        if path == "/api/server/reset":
            ok, msg = MANAGER.reset_server_session(data.get("port"))
            self._send_json({"ok": ok, "message": msg}, status=HTTPStatus.OK if ok else HTTPStatus.BAD_GATEWAY)
            return
        if path == "/api/client/start":
            ok, msg = MANAGER.start_client(data)
            self._send_json({"ok": ok, "message": msg}, status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
            return
        if path == "/api/client/stop":
            ok, msg = MANAGER.stop_client()
            self._send_json({"ok": ok, "message": msg})
            return
        if path == "/api/setup":
            ok, msg = MANAGER.run_setup(str(data.get("target", "")))
            self._send_json({"ok": ok, "message": msg}, status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
            return
        if path == "/api/download-model":
            ok, msg = MANAGER.download_model(data.get("repo_id"), data.get("target_dir"))
            self._send_json({"ok": ok, "message": msg}, status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
            return
        if path == "/api/stop-all":
            MANAGER.shutdown_all()
            self._send_json({"ok": True, "message": "Stopped all processes."})
            return
        if path == "/api/pick-window":
            ok, payload = MANAGER.pick_window_by_click()
            self._send_json({"ok": ok, **payload}, status=HTTPStatus.OK if ok else HTTPStatus.REQUEST_TIMEOUT)
            return
        if path == "/api/settings":
            saved = MANAGER.save_last_settings(data.get("last", data))
            self._send_json({"ok": True, "settings": saved})
            return
        if path == "/api/presets/save":
            ok, payload = MANAGER.save_preset(str(data.get("name", "")), data.get("fields", {}))
            self._send_json({"ok": ok, **payload}, status=HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
            return
        if path == "/api/presets/delete":
            ok, payload = MANAGER.delete_preset(str(data.get("name", "")))
            self._send_json({"ok": ok, **payload}, status=HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND)
            return

        self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)


def _open_ui_window(url: str) -> None:
    """Open the Control Panel in a standalone Edge/Chrome app window, or default browser."""
    if os.name == "nt":
        candidates = [
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        ]
        for exe in candidates:
            if exe.is_file():
                try:
                    subprocess.Popen([str(exe), f"--app={url}"])
                    return
                except Exception:
                    break
        for name in ("msedge", "chrome"):
            found = shutil.which(name)
            if found:
                try:
                    subprocess.Popen([found, f"--app={url}"])
                    return
                except Exception:
                    break
    webbrowser.open(url)


def main() -> None:
    server = ThreadingHTTPServer((UI_HOST, UI_PORT), RequestHandler)
    url = f"http://{UI_HOST}:{UI_PORT}"
    print(f"Lumine 2 Control Panel running at {url}", flush=True)
    print("Press Ctrl+C to stop the launcher and any running server/client.", flush=True)
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: _open_ui_window(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Lumine 2 Control Panel...", flush=True)
    finally:
        MANAGER.shutdown_all()
        server.server_close()


if __name__ == "__main__":
    main()
