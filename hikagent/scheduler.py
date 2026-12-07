"""Windows Task Scheduler integration for silent morning & evening snapshots."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from .config import BASE_DIR

TASK_MORNING = "HikAgent-Morning"
TASK_EVENING = "HikAgent-Evening"
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _pythonw_path() -> Path:
    cur = Path(sys.executable)
    sib = cur.with_name("pythonw.exe")
    if sib.exists():
        return sib
    if cur.exists():
        return cur
    pw = BASE_DIR / ".venv" / "Scripts" / "pythonw.exe"
    if pw.exists():
        return pw
    return BASE_DIR / ".venv" / "Scripts" / "python.exe"


def _validate_hhmm(value: str) -> str:
    val = value.strip()
    if not _TIME_RE.match(val):
        raise ValueError(f"Неверный формат времени '{value}', ожидается ЧЧ:ММ (например 08:30)")
    return val


def install_tasks(morning: str = "08:30", evening: str = "20:30") -> dict[str, Any]:
    m_time = _validate_hhmm(morning)
    e_time = _validate_hhmm(evening)
    py_exe = _pythonw_path()
    runner = BASE_DIR / "run.py"

    results: dict[str, Any] = {}
    for name, slot, hhmm in (
        (TASK_MORNING, "morning", m_time),
        (TASK_EVENING, "evening", e_time),
    ):
        tr = f'"{py_exe}" "{runner}" capture --slot {slot}'
        cmd = [
            "schtasks.exe",
            "/Create",
            "/TN",
            name,
            "/SC",
            "DAILY",
            "/ST",
            hhmm,
            "/TR",
            tr,
            "/F",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            results[name] = {
                "ok": proc.returncode == 0,
                "time": hhmm,
                "slot": slot,
                "output": (proc.stdout or proc.stderr or "").strip(),
            }
        except Exception as exc:
            results[name] = {"ok": False, "time": hhmm, "slot": slot, "output": str(exc)}

    all_ok = all(v["ok"] for v in results.values())
    return {"ok": all_ok, "tasks": results}


def remove_tasks() -> dict[str, Any]:
    results: dict[str, Any] = {}
    for name in (TASK_MORNING, TASK_EVENING):
        try:
            proc = subprocess.run(["schtasks.exe", "/Delete", "/TN", name, "/F"], capture_output=True, text=True, timeout=15)
            results[name] = {
                "ok": proc.returncode == 0,
                "output": (proc.stdout or proc.stderr or "").strip(),
            }
        except Exception as exc:
            results[name] = {"ok": False, "output": str(exc)}
    return {"ok": True, "tasks": results}


def get_tasks_status() -> dict[str, Any]:
    status: dict[str, Any] = {}
    for name in (TASK_MORNING, TASK_EVENING):
        try:
            proc = subprocess.run(
                ["schtasks.exe", "/Query", "/TN", name, "/FO", "LIST", "/V"],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except Exception as exc:
            status[name] = {"installed": False, "next_run": None, "last_result": None, "state": f"недоступно ({exc})"}
            continue
        if proc.returncode != 0:
            status[name] = {"installed": False, "next_run": None, "last_result": None, "state": "не установлена"}
            continue
        lines = proc.stdout.splitlines()
        next_run = ""
        state = ""
        last_res = ""
        for ln in lines:
            low = ln.lower()
            if ":" in ln:
                val = ln.split(":", 1)[1].strip()
                if "next run time" in low or "время следующего запуска" in low:
                    next_run = val
                elif "status" in low or "состояние" in low:
                    state = val
                elif "last result" in low or "предыдущий результат" in low:
                    last_res = val
        status[name] = {
            "installed": True,
            "next_run": next_run or None,
            "last_result": last_res or None,
            "state": state or "Ready",
        }
    return status
