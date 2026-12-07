"""Windows native Toast notifications and local alert audit log."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any

from .config import BASE_DIR


def _ps_single_quote(text: str) -> str:
    return text.replace("'", "''")


def append_alert_log(title: str, message: str, log_path: Path | None = None) -> None:
    target = log_path or (BASE_DIR / "alerts.log")
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    one_line_msg = " | ".join(line.strip() for line in message.splitlines() if line.strip())
    with target.open("a", encoding="utf-8") as fh:
        fh.write(f"[{ts}] {title}: {one_line_msg}\n")


def send_windows_toast(
    title: str,
    message: str,
    app_id: str = "Hikvision Monitor",
    log_path: Path | None = None,
) -> dict[str, Any]:
    """Show a native Windows WinRT toast notification and write to alerts.log."""
    append_alert_log(title, message, log_path=log_path)

    ps_script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
        "$tpl = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
        "$nodes = $tpl.GetElementsByTagName('text'); "
        f"$nodes.Item(0).AppendChild($tpl.CreateTextNode('{_ps_single_quote(title)}')) | Out-Null; "
        f"$nodes.Item(1).AppendChild($tpl.CreateTextNode('{_ps_single_quote(message)}')) | Out-Null; "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($tpl); "
        f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{_ps_single_quote(app_id)}').Show($toast);"
    )

    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return {"ok": False, "error": err}
        return {"ok": True, "error": None}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
