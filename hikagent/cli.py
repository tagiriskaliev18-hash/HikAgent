"""Single-entrypoint Multi-NVR CLI for HikAgent v2."""

from __future__ import annotations

import argparse
import getpass
from pathlib import Path
import sys
import urllib.request
import webbrowser
from typing import Any

from .agent import HikvisionAgent, list_ollama_models
from .capture import run_capture
from .config import (
    BASE_DIR,
    cfg_for_nvr,
    get_nvr_by_id,
    get_nvrs,
    is_nvr_configured,
    load_config,
    normalize_nvr,
    resolve_snapshots_dir,
    save_config,
)
from .demo import ensure_demo_archive
from .hikvision import HikvisionClient, open_nvr_ie, probe_nvr_ports
from .scheduler import get_tasks_status, install_tasks, remove_tasks
from .server import create_server


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _print_status(cfg: dict[str, Any]) -> int:
    if not is_nvr_configured(cfg):
        snap_dir = resolve_snapshots_dir(cfg)
        rep = ensure_demo_archive(snap_dir)
        print("Регистраторы не настроены (DEMO-режим). Для подключения выполните: hik-agent setup")
        for c in rep.get("cameras", []):
            iss = "; ".join(c.get("issues", [])) or "-"
            print(f"  [{c.get('nvr_name')}] CH {c['channel']:02d}  {c['name']:<18}  {c['status'].upper():<8}  {iss}")
        return 0

    any_ok = False
    for nvr in get_nvrs(cfg):
        hv = HikvisionClient(cfg_for_nvr(cfg, nvr))
        dev = hv.get_device_info(timeout=6)
        hdd = hv.get_hdd_status(timeout=6)
        ch = hv.list_channels(timeout=6)
        ok = bool(dev.get("ok") or ch.get("ok"))
        any_ok = any_ok or ok
        print(f"\n=== {nvr['name']} ({nvr['host']}:{nvr['port']}) | online={ok} | model={dev.get('model') or '-'} ===")
        if dev.get("error"):
            print(f"  Ошибка NVR: {dev['error']}")
        for d in hdd.get("disks", []):
            print(f"  HDD {d['name']}: {d['status']} (free {d['free_mb']} MB / {d['capacity_mb']} MB)")
        for c in ch.get("channels", []):
            state = "OK" if c["online"] else "OFFLINE"
            print(f"  CH {c['channel']:02d}  {c['name']:<20}  {state:<8}  {c.get('ip') or '-'}")
    return 0 if any_ok else 1


def _prompt_single_nvr(cfg: dict[str, Any], index: int, existing: dict[str, Any] | None = None, used_ids: set[str] | None = None) -> dict[str, Any]:
    cur = dict(existing or {})
    default_name = cur.get("name") or f"Регистратор {index}"
    print(f"\n--- Настройка регистратора #{index} ---")
    name = input(f"Название (например Офис / Склад) [{default_name}]: ").strip() or default_name
    host = input(f"IP или хост регистратора [{cur.get('host') or '192.168.1.64'}]: ").strip() or cur.get("host") or "192.168.1.64"

    print(f"Проверяю открытые порты на {host}...")
    open_map = probe_nvr_ports(host)
    open_list = [p for p, ok in open_map.items() if ok]
    use_https = bool(cur.get("use_https", False))
    port = int(cur.get("port") or 80)
    if open_list:
        print(f"Найдены открытые порты: {', '.join(str(p) for p in open_list)}")
        if open_map.get(80):
            use_https, port = False, 80
        elif open_map.get(443):
            use_https, port = True, 443
        elif open_map.get(8080):
            use_https, port = False, 8080
        elif open_map.get(8443):
            use_https, port = True, 8443
    else:
        print("Предупреждение: стандартные порты (80/443/554/8000) не ответили — проверьте сеть.")

    https_def = "y" if use_https else "n"
    hs = input(f"Использовать HTTPS? (y/n) [{https_def}]: ").strip().lower()
    if hs in ("y", "yes", "д", "да"):
        use_https = True
        if port == 80:
            port = 443
    elif hs in ("n", "no", "н", "нет"):
        use_https = False
        if port == 443:
            port = 80

    p_in = input(f"{'HTTPS' if use_https else 'HTTP'}-порт [{port}]: ").strip()
    if p_in.isdigit():
        port = int(p_in)

    rtsp_port = int(cur.get("rtsp_port") or 554)
    r_in = input(f"RTSP-порт [{rtsp_port}]: ").strip()
    if r_in.isdigit():
        rtsp_port = int(r_in)

    user = input(f"Логин (обычно строчными: admin) [{cur.get('username') or 'admin'}]: ").strip() or cur.get("username") or "admin"
    pw = getpass.getpass("Пароль регистратора (скрытый ввод, Enter — оставить текущий): ")
    password = pw if pw else str(cur.get("password") or "")

    nvr = normalize_nvr(
        {
            "id": cur.get("id") or "",
            "name": name,
            "host": host,
            "port": port,
            "rtsp_port": rtsp_port,
            "use_https": use_https,
            "username": user,
            "password": password,
        },
        index=index,
        existing_ids=used_ids,
    )

    print("Проверка подключения...")
    hv = HikvisionClient(cfg_for_nvr(cfg, nvr))
    dev = hv.get_device_info(timeout=6)
    if (not dev.get("ok")) and ("401" in str(dev.get("error") or "")) and nvr["username"] != nvr["username"].lower():
        alt = nvr["username"].lower()
        print(f"401 для '{nvr['username']}', пробую '{alt}'...")
        nvr["username"] = alt
        hv = HikvisionClient(cfg_for_nvr(cfg, nvr))
        dev2 = hv.get_device_info(timeout=6)
        if dev2.get("ok"):
            dev = dev2
    if dev.get("ok"):
        ch_r = hv.list_channels(timeout=5)
        print(f"OK: {dev.get('device_name') or dev.get('model')} | каналов: {len(ch_r.get('channels', []))}")
    else:
        ch_r = hv.list_channels(timeout=6)
        if ch_r.get("ok") and ch_r.get("channels"):
            print(f"OK (режим просмотра '{nvr['username']}'): найдено каналов: {len(ch_r.get('channels', []))}")
        else:
            print(f"Предупреждение: {dev.get('error')}")
            if ch_r.get("error") and ch_r.get("error") != dev.get("error"):
                print(f"  Каналы: {ch_r.get('error')}")
    return nvr


def _run_setup(cfg: dict[str, Any]) -> int:
    print("=== Мастер настройки Hikvision Monitor (поддержка нескольких NVR) ===")
    existing = get_nvrs(cfg)
    nvrs: list[dict[str, Any]] = []
    used_ids: set[str] = set()

    first = _prompt_single_nvr(cfg, 1, existing=existing[0] if existing else None, used_ids=used_ids)
    nvrs.append(first)
    used_ids.add(first["id"])
    cfg["nvrs"] = list(nvrs)
    save_config(cfg)

    idx = 2
    while True:
        default_add = "y" if idx <= len(existing) else "n"
        more = input(f"\nДобавить ещё один регистратор (#{idx})? (y/n) [{default_add}]: ").strip().lower()
        if (more == "" and default_add == "y") or more in ("y", "yes", "д", "да"):
            nxt = _prompt_single_nvr(cfg, idx, existing=existing[idx - 1] if idx <= len(existing) else None, used_ids=used_ids)
            nvrs.append(nxt)
            used_ids.add(nxt["id"])
            cfg["nvrs"] = list(nvrs)
            save_config(cfg)
            idx += 1
        else:
            break

    cfg["nvrs"] = nvrs

    m_s = input(f"\nВремя утреннего снимка ЧЧ:ММ [{cfg['schedule']['morning']}]: ").strip()
    if m_s:
        cfg["schedule"]["morning"] = m_s
    e_s = input(f"Время вечернего снимка ЧЧ:ММ [{cfg['schedule']['evening']}]: ").strip()
    if e_s:
        cfg["schedule"]["evening"] = e_s

    saved = save_config(cfg)
    print(f"Конфигурация сохранена ({len(nvrs)} NVR) -> {saved}")

    inst = input("Установить авто-снимки в Планировщик Windows? (y/n) [y]: ").strip().lower()
    if inst in ("", "y", "yes", "д", "да"):
        res = install_tasks(cfg["schedule"]["morning"], cfg["schedule"]["evening"])
        print("Задачи Планировщика:", "установлены" if res.get("ok") else res)

    cap_now = input("Сделать первый живой снимок всех камер прямо сейчас? (y/n) [y]: ").strip().lower()
    if cap_now in ("", "y", "yes", "д", "да"):
        rep = run_capture(cfg, slot=None, notify=True)
        summ = rep.get("summary", {})
        print(f"Снимок готов: OK={summ.get('ok', 0)} WARN={summ.get('warning', 0)} OFF={summ.get('offline', 0)}")

    open_ui = input("Открыть дэшборд со всеми камерами прямо сейчас? (y/n) [y]: ").strip().lower()
    if open_ui in ("", "y", "yes", "д", "да"):
        return _launch_ui_server(cfg, open_browser=True)
    return 0


def _run_chat_loop(cfg: dict[str, Any]) -> int:
    agent = HikvisionAgent(cfg)
    print(f"Hikvision AI Agent ({agent.model}) | Папка: {BASE_DIR}")
    print("Команды: /status, /capture, /exit. Задайте любой вопрос о камерах и подключениях.")
    history: list[dict[str, str]] = []
    while True:
        try:
            q = input("\nВы> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not q:
            continue
        if q in ("/exit", "/quit", "exit", "quit"):
            return 0
        if q == "/status":
            _print_status(cfg)
            continue
        if q == "/capture":
            res = run_capture(cfg, slot="manual", notify=True)
            print(f"Снимок: ok={res.get('ok')} summary={res.get('summary')} error={res.get('error')}")
            continue

        ans = agent.chat(q, history=history)
        for tc in ans.get("tool_calls", []):
            print(f"  [tool] {tc['summary']}")
        print(f"\nАгент ({ans.get('elapsed_ms', 0)} мс)> {ans.get('reply')}")
        history.append({"role": "user", "content": q})
        history.append({"role": "assistant", "content": ans.get("reply", "")})


def _is_our_server_running(host: str, port: int) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://{host}:{port}/api/config", timeout=1.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def _launch_ui_server(
    cfg: dict[str, Any],
    requested_port: int = 0,
    open_browser: bool = True,
    cfg_path: Path | None = None,
) -> int:
    host = "127.0.0.1"
    base_port = int(requested_port or cfg.get("ui", {}).get("port") or 8787)

    if _is_our_server_running(host, base_port):
        url = f"http://{host}:{base_port}/?v=2.3"
        if open_browser:
            webbrowser.open(url)
        print(f"Hikvision Monitor уже запущен -> {url}")
        return 0

    srv = None
    bound_port = base_port
    for p in range(base_port, base_port + 8):
        try:
            srv = create_server(host=host, port=p, cfg_path=cfg_path)
            bound_port = p
            break
        except OSError:
            continue

    if srv is None:
        msg = f"Не удалось занять локальный порт {base_port}-{base_port + 7}."
        (BASE_DIR / "ui.log").write_text(msg + "\n", encoding="utf-8")
        print(msg, file=sys.stderr)
        return 1

    url = f"http://{host}:{bound_port}/?v=2.3"
    print(f"Hikvision Monitor запущен -> {url} (Ctrl+C для выхода)")
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()
    return 0


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    ap = argparse.ArgumentParser(prog="hik-agent", description="Hikvision Monitor v2 — Multi-NVR Live & Snapshots + AI")
    sub = ap.add_subparsers(dest="cmd")

    p_ui = sub.add_parser("ui", help="Запустить веб-дэшборд (по умолчанию)")
    p_ui.add_argument("--port", type=int, default=0)
    p_ui.add_argument("--no-browser", action="store_true")
    p_ui.add_argument("--config", default="", help="Альтернативный путь к config.json")

    sub.add_parser("cli", help="Интерактивный чат с ИИ-агентом в терминале")
    sub.add_parser("chat", help="Алиас для cli")

    p_ask = sub.add_parser("ask", help="Задать один вопрос ИИ-агенту и выйти")
    p_ask.add_argument("question", nargs="+")

    p_cap = sub.add_parser("capture", help="Снять кадры со всех камер в папку YYYY-MM-DD/<nvr>/<slot>")
    p_cap.add_argument("--slot", choices=["morning", "evening", "manual"], default=None)
    p_cap.add_argument("--nvr", default="", help="ID конкретного регистратора (по умолчанию — все)")
    p_cap.add_argument("--channel", type=int, default=0)
    p_cap.add_argument("--no-notify", action="store_true")

    sub.add_parser("status", help="Показать статус всех NVR, дисков и камер")
    sub.add_parser("setup", help="Мастер настройки одного или нескольких регистраторов NVR")

    p_sch = sub.add_parser("schedule", help="Управление задачами Планировщика Windows")
    p_sch.add_argument("action", nargs="?", choices=["status", "install", "remove"], default="status")

    p_ie = sub.add_parser("open-ie", help="Открыть веб-интерфейс NVR в классическом Internet Explorer")
    p_ie.add_argument("--nvr", default="")

    args = ap.parse_args(argv)
    cmd = args.cmd or "ui"
    cfg_path = Path(args.config) if getattr(args, "config", "") else None
    cfg = load_config(cfg_path)

    if cmd == "ui":
        return _launch_ui_server(
            cfg,
            requested_port=int(args.port or 0),
            open_browser=not getattr(args, "no_browser", False),
            cfg_path=cfg_path,
        )

    if cmd in ("cli", "chat"):
        return _run_chat_loop(cfg)

    if cmd == "ask":
        q = " ".join(args.question).strip()
        ans = HikvisionAgent(cfg).chat(q)
        for tc in ans.get("tool_calls", []):
            print(f"[tool] {tc['summary']}")
        print(ans.get("reply", ""))
        return 0 if ans.get("ok") else 1

    if cmd == "capture":
        ch_filter = [args.channel] if args.channel > 0 else None
        res = run_capture(cfg, slot=args.slot, channels_filter=ch_filter, notify=not args.no_notify, nvr_id=args.nvr or None)
        if not res.get("ok"):
            print(f"Ошибка: {res.get('error')}", file=sys.stderr)
            return 1
        summ = res.get("summary", {})
        print(
            f"Готово ({res.get('date')}/{res.get('slot')}): "
            f"OK={summ.get('ok', 0)} WARN={summ.get('warning', 0)} OFF={summ.get('offline', 0)}"
        )
        return 0

    if cmd == "status":
        return _print_status(cfg)

    if cmd == "setup":
        return _run_setup(cfg)

    if cmd == "schedule":
        if args.action == "install":
            res = install_tasks(cfg["schedule"]["morning"], cfg["schedule"]["evening"])
            print(res)
            return 0 if res.get("ok") else 1
        if args.action == "remove":
            print(remove_tasks())
            return 0
        st = get_tasks_status()
        for name, info in st.items():
            print(f"{name}: installed={info['installed']} state={info['state']} next={info['next_run']}")
        return 0

    if cmd == "open-ie":
        nvr = get_nvr_by_id(cfg, args.nvr or None)
        if not nvr:
            print("Ошибка: регистратор не настроен", file=sys.stderr)
            return 1
        res = open_nvr_ie(cfg_for_nvr(cfg, nvr))
        if not res.get("ok"):
            print(f"Ошибка: {res.get('error')}", file=sys.stderr)
            return 1
        print(f"Открыто в Internet Explorer -> {res.get('url')}")
        return 0

    return 0
