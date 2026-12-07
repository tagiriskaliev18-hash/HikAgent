# HikAgent — Локальный ИИ-агент и дэшборд для Hikvision

Лёгкий автономный агент в одной папке (без замусоривания системного диска `C:`):
- **Дэшборд камер (`127.0.0.1:8787`)**: все каналы NVR, статусы `OK / ВНИМ / ОФФЛАЙН`, архив по датам (`Утро` / `Вечер` / `Ручной`), детальный инспектор кадра, кнопка **«NVR в IE»** (классический Internet Explorer для ActiveX) и встроенный чат с локальной моделью Ollama.
- **Утренние и вечерние снимки**: автоматически раскладывает кадры по папкам `snapshots/YYYY-MM-DD/morning/` и `evening/` (ISAPI + резерв `ffmpeg` RTSP).
- **Уведомления Windows (Toast)**: при оффлайне камеры, чёрном/засвеченном/однотонном/зависшем кадре или ошибке HDD.
- **Локальный ИИ-ассистент**: работает через локальный Ollama, сам вызывает инструменты диагностики камер, портов (`80/443/554/8000`), дисков и архива.

## Установка на любой Windows-ПК одной командой

Открой **PowerShell** на нужном ПК и выполни:
```powershell
irm https://raw.githubusercontent.com/tagiriskaliev18-hash/HikAgent/main/install.ps1 | iex
```
Скрипт сам скачает проект (в `D:\HikAgent` или `%USERPROFILE%\HikAgent`), при необходимости поставит лёгкий `uv` + Python 3.11, соберёт `.venv`, создаст `hik-agent.cmd` в `PATH`, сделает ярлык **`Hikvision Monitor`** на Рабочем столе и запустит мастер ввода IP, логина и пароля NVR.

Альтернатива (через Git):
```powershell
git clone https://github.com/tagiriskaliev18-hash/HikAgent.git D:\HikAgent; D:\HikAgent\install.cmd
```

## Основные команды CLI

```bat
hik-agent                    # открыть веб-дэшборд (http://127.0.0.1:8787)
hik-agent cli                # интерактивный чат с ИИ-агентом в консоли
hik-agent ask "..."          # быстрый вопрос одной командой
hik-agent setup              # настройка IP, портов, логина и пароля NVR
hik-agent capture            # снять все камеры сейчас в папку с текущей датой
hik-agent status             # статус NVR, дисков и всех камер
hik-agent schedule install   # поставить утреннюю и вечернюю задачи в Планировщик Windows
hik-agent open-ie            # открыть NVR в классическом Internet Explorer
```
