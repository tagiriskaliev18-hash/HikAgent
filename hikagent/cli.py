"""Single-entrypoint CLI for HikAgent (UI, interactive AI chat, capture, setup, schedule, IE launcher)."""

from __future__ import annotations

import argparse
import getpass
import sys
import urllib.request
import webbrowser
from typing import Any

from .agent import HikvisionAgent, list_ollama_models
from .capture import run_capture
from .config import BASE_DIR, is_nvr_configured, load_config, resolve_snapshots_dir, save_config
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
        print("NVR не настроен (показывается DEMO-снимок). Для подключения выполните: hik-agent setup")
    else:
        hv = HikvisionClient(cfg)
        dev = hv.get_device_info(timeout=6)
        hdd = hv.get_hdd_status(timeout=6)
        ch = hv.list_channels(timeout=6)
        print(f"NVR: {cfg['nvr']['host']}:{cfg['nvr']['port']} | online={dev.get('ok')} | model={dev.get('model') or '-'}")
        if dev.get("error"):
            print(f"Ошибка NVR: {dev['error']}")
        if hdd.get("disks"):
            for d in hdd["disks"]:
                print(f"  HDD {d['name']}: {d['status']} (free {d['free_mb']} MB / {d['capacity_mb']} MB)")
        for c in ch.get("channels", []):
            state = "OK" if c["online"] else "OFFLINE"
            print(f"  CH {c['channel']:02d}  {c['name']:<20}  {state:<8}  {c.get('ip') or '-'}")
        return 0 if (dev.get("ok") or ch.get("ok")) else 1

    for c in rep.get("cameras", []):
        iss = "; ".join(c.get("issues", [])) or "-"
        print(f"  CH {c['channel']:02d}  {c['name']:<18}  {c['status'].upper():<8}  {iss}")
    return 0


def _run_setup(cfg: dict[str, Any]) -> int:
    print("=== Настройка подключения к Hikvision NVR ===")
    nvr = cfg["nvr"]
    host = input(f"IP или хост регистратора [{nvr.get('host') or '192.168.1.64'}]: ").strip()
    nvr["host"] = host or nvr.get("host") or "192.168.1.64"

    print(f"Проверяю открытые порты на {nvr['host']}...")
    open_map = probe_nvr_ports(nvr["host"])
    open_list = [p for p, ok in open_map.items() if ok]
    if open_list:
        print(f"Найдены открытые порты: {', '.join(str(p) for p in open_list)}")
        if open_map.get(80):
            nvr["use_https"] = False
            nvr["port"] = 80
        elif open_map.get(443):
            nvr["use_https"] = True
            nvr["port"] = 443
        elif open_map.get(8080):
            nvr["use_https"] = False
            nvr["port"] = 8080
        elif open_map.get(8443):
            nvr["use_https"] = True
            nvr["port"] = 8443
        if open_map.get(554):
            nvr["rtsp_port"] = 554
        if not any(open_map.get(p) for p in (80, 443, 8080, 8443)) and open_map.get(8000):
            print("Внимание: открыт порт 8000 (SDK), но HTTP/HTTPS (80/443) не отвечает — проверьте веб-порт в настройках NVR.")
    else:
        print("Предупреждение: ни один стандартный порт (80/443/554/8000) не ответил — проверьте IP или сеть.")

    https_default = "y" if nvr.get("use_https") else "n"
    https_s = input(f"Использовать HTTPS? (y/n) [{https_default}]: ").strip().lower()
    if https_s in ("y", "yes", "д", "да"):
        nvr["use_https"] = True
    elif https_s in ("n", "no", "н", "нет"):
        nvr["use_https"] = False

    cur_port = int(nvr.get("port") or (443 if nvr.get("use_https") else 80))
    if nvr.get("use_https") and cur_port == 80:
        cur_port = 443
    elif not nvr.get("use_https") and cur_port == 443:
        cur_port = 80
    proto_lbl = "HTTPS" if nvr.get("use_https") else "HTTP"
    port_s = input(f"{proto_lbl}-порт [{cur_port}]: ").strip()
    nvr["port"] = int(port_s) if port_s.isdigit() else cur_port

    rtsp_s = input(f"RTSP-порт [{nvr.get('rtsp_port', 554)}]: ").strip()
    if rtsp_s.isdigit():
        nvr["rtsp_port"] = int(rtsp_s)

    user = input(f"Логин NVR (обычно строчными: admin) [{nvr.get('username', 'admin')}]: ").strip()
    if user:
        nvr["username"] = user

    pw = getpass.getpass("Пароль NVR (скрытый ввод, Enter — оставить текущий): ")
    if pw:
        nvr["password"] = pw

    m_s = input(f"Время утреннего снимка ЧЧ:ММ [{cfg['schedule']['morning']}]: ").strip()
    if m_s:
        cfg["schedule"]["morning"] = m_s
    e_s = input(f"Время вечернего снимка ЧЧ:ММ [{cfg['schedule']['evening']}]: ").strip()
    if e_s:
        cfg["schedule"]["evening"] = e_s

    ollama = list_ollama_models(cfg["llm"]["ollama_url"])
    default_model = cfg["llm"]["model"]
    if ollama["online"] and ollama["models"]:
        print(f"Доступные модели Ollama: {', '.join(ollama['models'])}")
        if default_model not in ollama["models"]:
            default_model = ollama["models"][0]
    model_s = input(f"Модель Ollama [{default_model}]: ").strip()
    cfg["llm"]["model"] = model_s or default_model

    saved = save_config(cfg)
    print(f"Конфигурация сохранена -> {saved}")

    print("Проверка подключения к NVR...")
    hv = HikvisionClient(cfg)
    dev = hv.get_device_info(timeout=6)
    if (not dev.get("ok")) and ("401" in str(dev.get("error") or "")) and nvr["username"] != nvr["username"].lower():
        alt_user = nvr["username"].lower()
        print(f"401 для '{nvr['username']}', пробую логин строчными '{alt_user}'...")
        nvr["username"] = alt_user
        hv = HikvisionClient(cfg)
        dev2 = hv.get_device_info(timeout=6)
        if dev2.get("ok"):
            dev = dev2
            save_config(cfg)
            print(f"Логин автоматически исправлен на '{alt_user}' и сохранён.")

    if dev.get("ok"):
        print(f"OK: {dev.get('device_name')} ({dev.get('model')}, FW {dev.get('firmware')})")
        ch_res = hv.list_channels(timeout=6)
        if ch_res.get("channels"):
            print(f"Найдено каналов/камер: {len(ch_res['channels'])}")
    else:
        print(f"Предупреждение: {dev.get('error')}")
        if nvr.get("use_https") and nvr.get("port") == 80:
            print("Подсказка: включён HTTPS на порту 80 — обычно нужен HTTP (HTTPS=n) на порту 80 или HTTPS на порту 443.")

    inst = input("Установить авто-снимки в Планировщик Windows? (y/n) [y]: ").strip().lower()
    if inst in ("", "y", "yes", "д", "да"):
        res = install_tasks(cfg["schedule"]["morning"], cfg["schedule"]["evening"])
        print("Задачи Планировщика:", "установлены" if res.get("ok") else res)

    if dev.get("ok"):
        cap_now = input("Сделать первый живой снимок всех камер прямо сейчас? (y/n) [y]: ").strip().lower()
        if cap_now in ("", "y", "yes", "д", "да"):
            rep = run_capture(cfg, slot=None, notify=True)
            summ = rep.get("summary", {})
            print(
                f"Снимок готов ({rep.get('date')}/{rep.get('slot')}): "
                f"OK={summ.get('ok', 0)} WARN={summ.get('warning', 0)} OFF={summ.get('offline', 0)}"
            )

        open_ui = input("Открыть дэшборд со всеми камерами прямо сейчас? (y/n) [y]: ").strip().lower()
        if open_ui in ("", "y", "yes", "д", "да"):
            port = int(cfg.get("ui", {}).get("port") or 8787)
            srv = create_server(host="127.0.0.1", port=port)
            url = f"http://127.0.0.1:{port}"
            print(f"Hikvision Monitor запущен -> {url} (Ctrl+C для выхода)")
            webbrowser.open(url)
            try:
                srv.serve_forever()
            except KeyboardInterrupt:
                srv.shutdown()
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


def _launch_ui_server(cfg: dict[str, Any], requested_port: int = 0, open_browser: bool = True) -> int:
    host = "127.0.0.1"
    base_port = int(requested_port or cfg.get("ui", {}).get("port") or 8787)

    # If Hikvision Monitor is already running on base_port, simply focus/open browser without crashing
    if _is_our_server_running(host, base_port):
        url = f"http://{host}:{base_port}"
        if open_browser:
            webbrowser.open(url)
        print(f"Hikvision Monitor уже запущен -> {url}")
        return 0

    srv = None
    bound_port = base_port
    for p in range(base_port, base_port + 8):
        try:
            srv = create_server(host=host, port=p)
            bound_port = p
            break
        except OSError:
            continue

    if srv is None:
        msg = f"Не удалось занять локальный порт {base_port}-{base_port + 7}."
        (BASE_DIR / "ui.log").write_text(msg + "\n", encoding="utf-8")
        print(msg, file=sys.stderr)
        return 1

    url = f"http://{host}:{bound_port}"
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
    ap = argparse.ArgumentParser(prog="hik-agent", description="Hikvision Monitor + Local Ollama AI Assistant")
    sub = ap.add_subparsers(dest="cmd")

    p_ui = sub.add_parser("ui", help="Запустить веб-дэшборд (по умолчанию)")
    p_ui.add_argument("--port", type=int, default=0, help="Порт локального сервера (по умолчанию из config.json, 8787)")
    p_ui.add_argument("--no-browser", action="store_true", help="Не открывать браузер автоматически")

    sub.add_parser("cli", help="Интерактивный чат с ИИ-агентом в терминале")
    sub.add_parser("chat", help="Алиас для cli")

    p_ask = sub.add_parser("ask", help="Задать один вопрос ИИ-агенту и выйти")
    p_ask.add_argument("question", nargs="+", help="Текст вопроса")

    p_cap = sub.add_parser("capture", help="Снять кадры со всех камер в папку YYYY-MM-DD/<slot>")
    p_cap.add_argument("--slot", choices=["morning", "evening", "manual"], default=None)
    p_cap.add_argument("--channel", type=int, default=0, help="Снять только один канал")
    p_cap.add_argument("--no-notify", action="store_true", help="Отключить Windows Toast")

    sub.add_parser("status", help="Показать статус NVR, дисков и камер")
    sub.add_parser("setup", help="Мастер настройки IP/логина/пароля NVR")

    p_sch = sub.add_parser("schedule", help="Управление задачами Планировщика Windows")
    p_sch.add_argument("action", nargs="?", choices=["status", "install", "remove"], default="status")

    sub.add_parser("open-ie", help="Открыть веб-интерфейс NVR в классическом Internet Explorer (ActiveX)")

    args = ap.parse_args(argv)
    cmd = args.cmd or "ui"
    cfg = load_config()

    if cmd == "ui":
        return _launch_ui_server(cfg, requested_port=int(args.port or 0), open_browser=not getattr(args, "no_browser", False))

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
        res = run_capture(cfg, slot=args.slot, channels_filter=ch_filter, notify=not args.no_notify)
        if not res.get("ok"):
            print(f"Ошибка: {res.get('error')}", file=sys.stderr)
            return 1
        summ = res.get("summary", {})
        print(
            f"Готово ({res['date']}/{res['slot']}): "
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
        res = open_nvr_ie(cfg)
        if not res.get("ok"):
            print(f"Ошибка: {res.get('error')}", file=sys.stderr)
            return 1
        print(f"Открыто в Internet Explorer -> {res.get('url')}")
        return 0

    return 0
