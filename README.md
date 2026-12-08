# ModSync

<div align="center">

![Python](https://img.shields.io/badge/Python-3.10%2B-blue?logo=python&logoColor=white)
![pywebview](https://img.shields.io/badge/GUI-pywebview%20%2B%20WebView2-green)
![libtorrent](https://img.shields.io/badge/P2P-libtorrent-orange)
![License](https://img.shields.io/badge/License-MIT-yellow)
![Game](https://img.shields.io/badge/Game-7%20Days%20to%20Die-red)

**A game launcher and mod synchronization tool for 7 Days to Die servers.**
Host your modpack, and your players always join with the right files.

[🇷🇺 Русская версия](#-русская-версия)

</div>

---

## Overview

ModSync has two applications:

- **ModSync Server** runs next to the dedicated server. It watches the `Mods` folder, publishes a build and seeds it over BitTorrent.
- **ModSync Launcher** is used by players. It syncs mods with the selected server, launches the game with or without EAC, and connects to the server.

Servers announce themselves to the master server on [bar7dtd.ru](http://bar7dtd.ru). Players pick a server from the list or enter an address manually.

---

## Features

**Launcher**

- **Play button**: sync mods → launch the game → wait for the main menu → connect via `steam://connect`. After that the launcher minimizes to the tray.
- **Launch options**: EAC on/off, skip intro, custom arguments.
- **Server list** from the master server, showing online count, game port, EAC and password flags.
- **First-run wizard** covering language and rules, the game path, server, Steam account and sync mode.
- **Incremental sync**: only changed files are downloaded, checked against content hashes.
- **P2P seeding** helps other players download faster, and it can be disabled.
- **My changes**: mark your own mod so it is never moved to `disabled_mods`, or freeze files of a server mod so updates don't overwrite them. Missing files are still downloaded, and «Restore server version» undoes the mark.

**Server**

- **P2P distribution** with an embedded tracker and libtorrent seeding.
- **Live file watching**: republishes only when mod content actually changes.
- **Exclude masks**: files such as `*/Saves/*` or `*.log` never become part of a build.
- **Keep players' files**: marked files and folders go only to players who don't have them yet. Configs tuned by a player stay as they are (launcher 2.2+).
- **Auto-publish on server restart**: detects when `7DaysToDieServer.exe` restarts.
- **Steam ID whitelist** or an external auth URL.
- **UPnP / NAT-PMP** port forwarding.
- **Master server announce** of the game port, EAC state and password flag.

Both apps have a dark UI with EN/RU localization and a tray icon.

---

## Downloads

Pre-built Windows executables are on the [Releases](https://github.com/Leo111444/ModSync/releases) page, so you don't need Python.
Extract the zip and keep the `_internal` folder next to the `.exe`.

Both apps need the Microsoft Edge WebView2 Runtime. It is preinstalled on Windows 10/11.

---

## Running from source

```bash
pip install -r requirements.txt

python server_web/main.py   # ModSync Server
python client_web/main.py   # ModSync Launcher
```

Requirements: Python 3.10+, libtorrent, pywebview, pystray, Pillow, watchdog.

---

## Building executables

Run from the app folder (`client_web` or `server_web`):

```bash
pip install pyinstaller
pyinstaller --noconfirm --windowed --name "ModSync Launcher" --icon favicon.ico ^
  --paths .. --add-data "ui;ui" --add-data "favicon.ico;." main.py
```

For the server, use `--name "ModSync Server"`.

---

## How it works

```
Server                              Launcher
  │                                    │
  ├─ Watches Mods folder               │
  ├─ Builds torrent snapshot           │
  ├─ Seeds (libtorrent) + /announce    │
  ├─ Announces to master server ──►  bar7dtd.ru ◄── server list
  │                                    │
  │   ◄── GET /api/v2/build ───────────┤  current build id
  │   ◄── GET /api/v2/manifest ────────┤  file list + hashes
  │   ◄── GET /api/v2/torrent ─────────┤  .torrent file
  │   ←────── BitTorrent P2P ─────────►│  pieces from server and peers
  │                                    │
  │                                    ├─ launches 7DaysToDie(_EAC).exe
  │   ◄──── steam://connect/ip:port ───┤  joins the game server
```

---

## Project structure

```
ModSync/
├── modsync_v2.py          # Shared core: BitTorrent engine, tracker, builds, master client
├── client_web/            # ModSync Launcher
│   ├── main.py            # window + tray
│   ├── api.py             # JS ↔ Python bridge
│   ├── core/              # sync, game launch, Steam, config, i18n
│   └── ui/                # index.html, app.js, style.css
└── server_web/            # ModSync Server
    ├── main.py
    ├── api.py
    ├── core/              # HTTP server, controller, file watcher, i18n
    └── ui/
```

---

## License

MIT

---
---

# 🇷🇺 Русская версия

<div align="center">

**Лаунчер игры и синхронизация модов для серверов 7 Days to Die.**
Ведёшь сервер, и игроки всегда заходят с актуальными модами.

</div>

---

## О проекте

ModSync состоит из двух приложений:

- **ModSync Server** работает рядом с выделенным сервером. Он следит за папкой `Mods`, публикует сборку и раздаёт её через BitTorrent.
- **ModSync Launcher** нужен игрокам. Он синхронизирует моды с выбранным сервером, запускает игру с EAC или без и подключается к серверу.

Серверы регистрируются на мастер-сервере [bar7dtd.ru](http://bar7dtd.ru). Игрок выбирает сервер из списка или вводит адрес вручную.

---

## Возможности

**Лаунчер**

- **Кнопка «Играть»**: синхронизация модов → запуск игры → ожидание главного меню → подключение через `steam://connect`. Затем лаунчер сворачивается в трей.
- **Параметры запуска**: EAC вкл/выкл, пропуск заставки, свои аргументы.
- **Список серверов** с мастер-сервера: онлайн, игровой порт, EAC и пароль.
- **Мастер первого запуска**: язык и правила, путь к игре, сервер, аккаунт Steam, режим синхронизации.
- **Инкрементальная синхронизация**: скачиваются только изменённые файлы, проверка идёт по хэшу содержимого.
- **P2P-раздача** помогает другим игрокам качать быстрее. Её можно отключить.
- **Мои изменения**: отметьте свой мод, и он не будет переноситься в `disabled_mods`, или заморозьте файлы серверного мода, чтобы обновления их не перезаписывали. Недостающие файлы всё равно скачаются, а кнопка «Вернуть серверную версию» снимает отметку.

**Сервер**

- **P2P-раздача** со встроенным трекером через libtorrent.
- **Слежение за файлами**: сборка переиздаётся, только если содержимое модов действительно изменилось.
- **Маски исключений**: файлы вроде `*/Saves/*` или `*.log` не попадают в сборку.
- **Не перезаписывать у игроков**: отмеченные файлы и папки получают только те, у кого их ещё нет. Настроенные игроком конфиги остаются как есть (лаунчер 2.2+).
- **Авто-публикация при рестарте**: сервер замечает перезапуск `7DaysToDieServer.exe`.
- **Whitelist Steam ID** или внешний URL авторизации.
- **UPnP / NAT-PMP** для проброса порта.
- **Анонс на мастер-сервер** игрового порта, режима EAC и признака пароля.

У обоих приложений тёмный интерфейс, локализация EN/RU и иконка в трее.

---

## Скачать

Готовые `.exe` для Windows лежат на странице [Releases](https://github.com/Leo111444/ModSync/releases), Python для них не нужен.
Распакуй zip и оставь папку `_internal` рядом с `.exe`.

Обоим приложениям нужен Microsoft Edge WebView2 Runtime. В Windows 10/11 он уже установлен.

---

## Запуск из исходников

```bash
pip install -r requirements.txt

python server_web/main.py   # ModSync Server
python client_web/main.py   # ModSync Launcher
```

Требования: Python 3.10+, libtorrent, pywebview, pystray, Pillow, watchdog.

---

## Сборка в EXE

Команда запускается из папки приложения (`client_web` или `server_web`):

```bash
pip install pyinstaller
pyinstaller --noconfirm --windowed --name "ModSync Launcher" --icon favicon.ico ^
  --paths .. --add-data "ui;ui" --add-data "favicon.ico;." main.py
```

Для сервера укажи `--name "ModSync Server"`.

---

## Как это работает

```
Сервер                              Лаунчер
  │                                    │
  ├─ Следит за папкой Mods             │
  ├─ Создаёт торрент-снапшот           │
  ├─ Раздаёт (libtorrent) + /announce  │
  ├─ Анонс на мастер-сервер ──►  bar7dtd.ru ◄── список серверов
  │                                    │
  │   ◄── GET /api/v2/build ───────────┤  текущая сборка
  │   ◄── GET /api/v2/manifest ────────┤  список файлов с хэшами
  │   ◄── GET /api/v2/torrent ─────────┤  .torrent
  │   ←────── BitTorrent P2P ─────────►│  куски от сервера и пиров
  │                                    │
  │                                    ├─ запускает 7DaysToDie(_EAC).exe
  │   ◄──── steam://connect/ip:port ───┤  подключение к игровому серверу
```

---

## Структура проекта

```
ModSync/
├── modsync_v2.py          # Общее ядро: BitTorrent, трекер, сборки, клиент мастер-сервера
├── client_web/            # ModSync Launcher
│   ├── main.py            # окно + трей
│   ├── api.py             # мост JS ↔ Python
│   ├── core/              # синхронизация, запуск игры, Steam, настройки, i18n
│   └── ui/                # index.html, app.js, style.css
└── server_web/            # ModSync Server
    ├── main.py
    ├── api.py
    ├── core/              # HTTP-сервер, контроллер, слежение за файлами, i18n
    └── ui/
```

---

## Лицензия

MIT
