"""Автоклейм бесплатного кейса в мини-аппе Random Games. Несколько аккаунтов.

  python bot.py                # запуск всех аккаунтов из config.json (бесконечно)
  python bot.py --once         # один проход по всем аккаунтам
  python bot.py --add NAME     # добавить аккаунт (вход по телефону и коду)
  python bot.py --list         # показать аккаунты и настройки уведомлений

Ключи (.env): API_ID, API_HASH, BOT_USERNAME, NOTIFY_BOT_TOKEN, NOTIFY_CHAT_ID, HEADFUL
Настройки (config.json): какие уведомления слать и список аккаунтов.
"""
import argparse, asyncio, json, os, random, re, sys, uuid
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv
from playwright.async_api import async_playwright, TimeoutError as PWTimeout
from telethon import TelegramClient
from telethon.tl.functions.messages import RequestWebViewRequest

BASE = Path(__file__).resolve().parent
ENV = BASE / ".env"
CONFIG = BASE / "config.json"
SHOTS = BASE / "screenshots"
SESSIONS = BASE / "sessions"
load_dotenv(ENV)

DEFAULT_CONFIG = {
    "notifications": {
        "opened": True,      # кейс открыт: результат/приз
        "cooldown": True,    # кейс уже открыт: сколько ждать (КД)
        "errors": True,      # ошибки и сбои
        "screenshot": True,  # прикладывать скриншот к сообщениям
        "startup": True,     # сообщение при запуске бота
    },
    "accounts": [{"name": "main", "session": "session"}],
}

RETRY_AFTER_ERROR = timedelta(minutes=15)
FALLBACK_WAIT = timedelta(hours=24, minutes=2)

# тексты на русском и английском (язык мини-аппа зависит от аккаунта)
RE_CASES = r"^\s*(Кейсы|Cases)\s*$"
RE_CASEPAGE = r"(You have|У вас)"
RE_OPEN = r"(Открыть бесплатно|Open (for )?free|Free open|Open case|Open now)"
RE_FREECASE = r"^\s*(Free Case|Бесплатный кейс)\s*$"
RE_SKIP = r"^\s*(Пропустить|Skip)\s*$"
RE_DONE = r"^\s*(Готово|Done|Ready|OK|Got it|Close|Continue)\s*$"
RE_COOLDOWN_MARK = r"(Available at|Доступно в|Available again|Доступно снова)"
LABEL_TIMER = re.compile(
    r"(?:Доступно снова|Available again|Next (?:available|free))\D{0,20}"
    r"(\d{2})[./](\d{2})[./](\d{4}),?\s*(\d{2}:\d{2}:\d{2})", re.I)
ANY_TIMER = re.compile(r"(\d{2})[./](\d{2})[./](\d{4}),?\s*(\d{2}:\d{2}:\d{2})")


def log(name, *a):
    print(datetime.now().strftime("[%d.%m %H:%M:%S]"), f"[{name}]", *a, flush=True)


# ---------------------------------------------------------------- конфиг
def load_config() -> dict:
    if not CONFIG.exists():
        save_config(DEFAULT_CONFIG)
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    notif = dict(DEFAULT_CONFIG["notifications"]); notif.update(cfg.get("notifications", {}))
    cfg["notifications"] = notif
    cfg.setdefault("accounts", DEFAULT_CONFIG["accounts"])
    return cfg


def save_config(cfg: dict):
    CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def notif_enabled(cfg, acc, kind) -> bool:
    return bool(acc.get("notifications", {}).get(kind, cfg["notifications"].get(kind, True)))


def session_path(acc) -> str:
    s = acc.get("session") or f"sessions/{acc['name']}"
    p = Path(s)
    p = p if p.is_absolute() else BASE / p
    p.parent.mkdir(parents=True, exist_ok=True)
    return str(p)


def make_client(acc) -> TelegramClient:
    api_id = int(acc.get("api_id") or os.getenv("API_ID", "0") or 0)
    api_hash = acc.get("api_hash") or os.getenv("API_HASH", "")
    if not api_id or not api_hash:
        sys.exit(f"Не заполнены API_ID / API_HASH. Файл .env должен лежать здесь: {ENV} "
                 f"(существует: {ENV.exists()})")
    return TelegramClient(session_path(acc), api_id, api_hash)


# ---------------------------------------------------------- уведомления
def _notify_sync(token, chat, text, photo):
    base = f"https://api.telegram.org/bot{token}/"
    if photo and Path(photo).exists():
        b = uuid.uuid4().hex
        parts = []
        for k, v in (("chat_id", chat), ("caption", text[:1024])):
            parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append((f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="p.png"\r\n'
                      'Content-Type: image/png\r\n\r\n').encode() + Path(photo).read_bytes() + b"\r\n")
        parts.append(f"--{b}--\r\n".encode())
        req = urllib.request.Request(base + "sendPhoto", b"".join(parts),
                                     {"Content-Type": f"multipart/form-data; boundary={b}"})
    else:
        req = urllib.request.Request(base + "sendMessage",
                                     json.dumps({"chat_id": chat, "text": text}).encode(),
                                     {"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=30).read()


async def notify(cfg, acc, kind, text, photo=None):
    """Шлёт сообщение в твоего бота, если этот тип уведомлений включён."""
    if not notif_enabled(cfg, acc, kind):
        return
    token = acc.get("notify_bot_token") or os.getenv("NOTIFY_BOT_TOKEN", "").strip()
    chat = acc.get("notify_chat_id") or os.getenv("NOTIFY_CHAT_ID", "").strip()
    if not (token and chat):
        return
    if not notif_enabled(cfg, acc, "screenshot"):
        photo = None
    try:
        await asyncio.to_thread(_notify_sync, token, chat, f"👤 {acc['name']}\n{text}", photo)
    except Exception as e:
        log(acc["name"], "не смог отправить уведомление:", repr(e))


def fmt_left(dt: datetime) -> str:
    sec = max(0, int((dt - datetime.now()).total_seconds()))
    return f"{sec // 3600}ч {sec % 3600 // 60}м"


def fmt_dt(dt: datetime) -> str:
    return dt.strftime("%d.%m.%Y %H:%M:%S")


# ----------------------------------------------------------- Telegram
async def get_webapp_url(client: TelegramClient, name: str) -> str:
    """URL мини-аппа с tgWebAppData: кнопка в сообщении -> меню бота -> WEBAPP_URL."""
    bot_name = os.environ["BOT_USERNAME"].lstrip("@")
    bot = await client.get_input_entity(bot_name)
    await client.send_message(bot, "/start")
    await asyncio.sleep(6)

    async for msg in client.iter_messages(bot, limit=10):
        for row in (msg.buttons or []):
            for b in row:
                kind = type(b.button).__name__
                if kind == "KeyboardButtonWebView":
                    log(name, "URL: кнопка в сообщении")
                    r = await client(RequestWebViewRequest(
                        peer=bot, bot=bot, platform="android", url=b.button.url))
                    return r.url
                if kind == "KeyboardButtonSimpleWebView":
                    from telethon.tl.functions.messages import RequestSimpleWebViewRequest
                    log(name, "URL: simple-кнопка в сообщении")
                    r = await client(RequestSimpleWebViewRequest(
                        bot=bot, platform="android", url=b.button.url))
                    return r.url

    try:
        from telethon.tl.functions.users import GetFullUserRequest
        full = await client(GetFullUserRequest(bot))
        mb = getattr(getattr(full.full_user, "bot_info", None), "menu_button", None)
        if getattr(mb, "url", None):
            log(name, "URL: кнопка меню бота")
            r = await client(RequestWebViewRequest(
                peer=bot, bot=bot, platform="android", url=mb.url, from_bot_menu=True))
            return r.url
    except Exception as e:
        log(name, "меню бота не получилось:", repr(e))

    webapp = os.getenv("WEBAPP_URL", "").strip()
    if webapp:
        log(name, "URL: из WEBAPP_URL")
        r = await client(RequestWebViewRequest(peer=bot, bot=bot, platform="android", url=webapp))
        return r.url
    raise RuntimeError("Не нашёл ни кнопку, ни меню бота. Задай WEBAPP_URL в .env")


# ------------------------------------------------------------ браузер
async def click_text(page, pattern, timeout=8000):
    """Кликает первый ВИДИМЫЙ элемент с подходящим текстом."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout / 1000
    loc = page.get_by_text(re.compile(pattern, re.I))
    while loop.time() < end:
        for el in await loc.all():
            try:
                if await el.is_visible():
                    await el.click(timeout=3000)
                    return
            except Exception:
                pass
        await page.wait_for_timeout(500)
    raise PWTimeout(f"нет видимого элемента: {pattern}")


async def count_visible_text(page, pattern) -> int:
    n = 0
    for el in await page.get_by_text(re.compile(pattern, re.I)).all():
        try:
            if await el.is_visible():
                n += 1
        except Exception:
            pass
    return n


async def is_visible_text(page, pattern) -> bool:
    for el in await page.get_by_text(re.compile(pattern, re.I)).all():
        try:
            if await el.is_visible():
                return True
        except Exception:
            pass
    return False


def parse_timer(text: str):
    m = LABEL_TIMER.search(text) or ANY_TIMER.search(text)
    if not m:
        return None
    d, mo, y, t = m.groups()
    for fmt in ("%d.%m.%Y %H:%M:%S", "%m.%d.%Y %H:%M:%S"):
        try:
            return datetime.strptime(f"{d}.{mo}.{y} {t}", fmt)
        except ValueError:
            pass
    return None


async def dump_debug(page, logs, name):
    SHOTS.mkdir(exist_ok=True)
    shot = SHOTS / f"error_{name}.png"
    await page.screenshot(path=shot)
    try:
        txt = await page.inner_text("body")
    except Exception as e:
        txt = f"<нет текста: {e!r}>"
    (SHOTS / f"debug_{name}.txt").write_text(
        f"URL: {page.url.split('#')[0]}\n\n--- TEXT ---\n{txt}\n\n--- LOG ---\n" + "\n".join(logs[-60:]),
        encoding="utf-8")
    return shot


async def claim(url: str, name: str, headful: bool) -> dict:
    """Возвращает {status: opened|cooldown|error, prize, next, shot, error}."""
    SHOTS.mkdir(exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=not headful)
        try:
            ctx = await browser.new_context(
                viewport={"width": 390, "height": 844}, device_scale_factor=2,
                is_mobile=True, has_touch=True, locale="ru-RU",
                user_agent=("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36 Telegram-Android/11.0"))
            await ctx.add_init_script("window.TelegramWebviewProxy={postEvent(){}};")
            page = await ctx.new_page()
            logs = []
            page.on("console", lambda m: logs.append(f"console.{m.type}: {m.text}"))
            page.on("pageerror", lambda e: logs.append(f"pageerror: {e}"))
            await page.goto(url, wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=20000)
            except PWTimeout:
                pass
            await page.wait_for_timeout(5000)

            # 1. вкладка «Кейсы»
            try:
                await click_text(page, RE_CASES, 40000)
            except PWTimeout:
                shot = await dump_debug(page, logs, name)
                return {"status": "error", "error": "не нашёл вкладку «Кейсы»", "shot": shot}

            # 2. ждём, пока страница кейса покажет статус: таймер КД или кнопку открытия
            loop = asyncio.get_running_loop()
            end = loop.time() + 30
            nxt, state = None, None
            opened_card = False
            while loop.time() < end:
                body = await page.inner_text("body")
                nxt = parse_timer(body)
                if nxt or re.search(RE_COOLDOWN_MARK, body):
                    state = "cooldown"; break
                if await is_visible_text(page, RE_OPEN):
                    state = "available"; break
                # открыт СПИСОК кейсов (несколько «You have …») -> заходим в карточку Free Case
                if not opened_card and await count_visible_text(page, RE_CASEPAGE) > 1:
                    try:
                        await click_text(page, RE_FREECASE, 3000)
                        opened_card = True
                        log(name, "открыл карточку Free Case из списка кейсов")
                        await page.wait_for_timeout(2500)
                        continue
                    except PWTimeout:
                        pass
                await page.wait_for_timeout(1000)
            if state == "cooldown":
                shot = SHOTS / f"cooldown_{name}.png"
                await page.screenshot(path=shot)
                return {"status": "cooldown", "next": nxt, "shot": shot}
            if state is None:
                shot = await dump_debug(page, logs, name)
                return {"status": "error", "error": "страница кейса не показала ни таймер, ни кнопку открытия",
                        "shot": shot}

            # 3. открываем кейс
            try:
                try:
                    await click_text(page, RE_OPEN, 6000)
                except PWTimeout:
                    await click_text(page, RE_FREECASE, 5000)
                    await page.wait_for_timeout(2000)
                    await click_text(page, RE_OPEN, 8000)
                log(name, "нажал «Открыть бесплатно»")
                try:
                    await click_text(page, RE_SKIP, 20000)      # пропуск анимации
                except PWTimeout:
                    await page.wait_for_timeout(8000)
                await page.wait_for_timeout(1500)
                shot = SHOTS / f"prize_{name}_{datetime.now():%Y%m%d_%H%M}.png"
                await page.screenshot(path=shot)
                body = await page.inner_text("body")
                m = re.search(r"(?:Кейс|Case)\s*\d+/\d+(.*?)(?:Готово|Done|Ready|OK|Got it|Close|Continue)",
                              body, re.S | re.I)
                prize = " ".join((m.group(1) if m else "").split()) or "смотри скриншот"
                try:
                    await click_text(page, RE_DONE, 10000)
                except PWTimeout:
                    pass
                await page.wait_for_timeout(2500)
                nxt = parse_timer(await page.inner_text("body"))
                if nxt:
                    return {"status": "opened", "prize": prize, "next": nxt, "shot": shot}
                err_shot = await dump_debug(page, logs, name)
                return {"status": "error", "error": "не удалось подтвердить открытие кейса",
                        "shot": err_shot}
            except PWTimeout:
                shot = await dump_debug(page, logs, name)
                return {"status": "error", "error": "не нашёл кнопку открытия кейса", "shot": shot}
        finally:
            await browser.close()


# --------------------------------------------------------- логика аккаунта
STATE: dict = {}   # name -> {"next": datetime | None, "last": str}
WAKE: dict = {}    # name -> asyncio.Event (разбудить аккаунт досрочно)


RUN = {"lock": None, "headful": False, "tasks": []}


def start_account(cfg, acc, client):
    """Запускает цикл аккаунта (в том числе добавленного на лету из меню)."""
    WAKE[acc["name"]] = asyncio.Event()
    RUN["tasks"].append(asyncio.create_task(
        account_loop(cfg, acc, client, RUN["lock"], RUN["headful"])))


def set_state(name, **kw):
    STATE.setdefault(name, {}).update(kw)


async def run_once(cfg, acc, client, headful) -> tuple[datetime | None, bool]:
    """Один проход. Возвращает (когда повторить, была ли ошибка)."""
    name = acc["name"]
    now = datetime.now().strftime("%H:%M")
    try:
        url = await get_webapp_url(client, name)
        res = await claim(url, name, headful)
    except Exception as e:
        log(name, "ошибка:", repr(e))
        set_state(name, last=f"⚠️ {now} ошибка")
        await notify(cfg, acc, "errors", f"⚠️ Ошибка: {e!r}")
        return None, True

    st, nxt = res["status"], res.get("next")
    if st == "opened":
        log(name, "кейс открыт ✅", res["prize"])
        set_state(name, last=f"🎁 {now} открыт: {res['prize'][:60]}")
        txt = f"🎁 Кейс открыт\nРезультат: {res['prize']}\n⏳ Следующий через {fmt_left(nxt)} ({fmt_dt(nxt)})"
        await notify(cfg, acc, "opened", txt, res["shot"])
    elif st == "cooldown":
        log(name, "кейс уже открыт, КД до", nxt and fmt_dt(nxt))
        set_state(name, last=f"ℹ️ {now} кейс уже открыт (КД)")
        left = f"через {fmt_left(nxt)} ({fmt_dt(nxt)})" if nxt else "время не прочитал"
        await notify(cfg, acc, "cooldown", f"ℹ️ Кейс уже открыт, ничего делать не надо.\n⏳ Следующий: {left}", res["shot"])
    else:
        log(name, "не получилось:", res["error"], "(скрин и debug в screenshots/)")
        set_state(name, last=f"⚠️ {now} {res['error']}")
        await notify(cfg, acc, "errors", f"⚠️ {res['error']}", res.get("shot"))
        return None, True
    return nxt, False


async def sleep_or_wake(ev: asyncio.Event, seconds: float):
    try:
        await asyncio.wait_for(ev.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass
    ev.clear()


async def account_loop(cfg, acc, client, lock, headful):
    name = acc["name"]
    ev = WAKE[name]
    while True:
        if acc.get("disabled"):
            set_state(name, next=None, last="⏸ выключен")
            await sleep_or_wake(ev, 30)
            continue
        async with lock:                      # браузер: по одному аккаунту за раз
            nxt, failed = await run_once(cfg, acc, client, headful)
        if failed:
            nxt = datetime.now() + RETRY_AFTER_ERROR
        elif not nxt or nxt < datetime.now():
            nxt = datetime.now() + FALLBACK_WAIT
        nxt += timedelta(seconds=random.randint(30, 300))
        set_state(name, next=nxt)
        log(name, "следующий запуск:", fmt_dt(nxt))
        await sleep_or_wake(ev, max(60, (nxt - datetime.now()).total_seconds()))


# --------------------------------------------- управление через твоего бота
NOTIF_LABELS = {
    "opened": "Кейс открыт (результат)",
    "cooldown": "КД (кейс уже открыт)",
    "errors": "Ошибки",
    "screenshot": "Скриншоты",
    "startup": "Запуск бота",
}


def tg_api(token, method, payload=None, timeout=40):
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                 json.dumps(payload or {}).encode(),
                                 {"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read())


def view(cfg, accounts, kind):
    """Возвращает (текст, inline-клавиатура) для экрана меню."""
    back = [{"text": "« Меню", "callback_data": "m:menu"}]
    if kind == "settings":
        rows = [[{"text": f"{'✅' if cfg['notifications'].get(k, True) else '❌'} {label}",
                  "callback_data": f"n:{k}"}] for k, label in NOTIF_LABELS.items()]
        return ("⚙️ Уведомления\nНажми на пункт, чтобы включить или выключить.", {"inline_keyboard": rows + [back]})
    if kind == "accounts":
        rows = [[{"text": f"{'⏸ выключен' if a.get('disabled') else '✅ работает'} — {a['name']}",
                  "callback_data": f"a:{a['name']}"}] for a in accounts]
        return ("👥 Аккаунты\nНажми на аккаунт, чтобы включить или выключить.",
                {"inline_keyboard": rows + [[{"text": "➕ Добавить аккаунт", "callback_data": "add"}], back]})
    if kind == "status":
        lines = ["📊 Статус"]
        for a in accounts:
            st = STATE.get(a["name"], {})
            nxt = st.get("next")
            left = f"через {fmt_left(nxt)} ({fmt_dt(nxt)})" if nxt else "—"
            lines.append(f"\n👤 {a['name']}{' (выключен)' if a.get('disabled') else ''}\n"
                         f"Последнее: {st.get('last', 'ещё не запускался')}\nСледующий: {left}")
        return ("\n".join(lines), {"inline_keyboard": [[{"text": "▶️ Проверить сейчас", "callback_data": "run"}], back]})
    return ("🤖 Random Games бот\nВыбери действие:", {"inline_keyboard": [
        [{"text": "⚙️ Уведомления", "callback_data": "m:settings"},
         {"text": "👥 Аккаунты", "callback_data": "m:accounts"}],
        [{"text": "📊 Статус", "callback_data": "m:status"},
         {"text": "▶️ Проверить сейчас", "callback_data": "run"}],
        [{"text": "➕ Добавить аккаунт", "callback_data": "add"}]]})


LOGIN: dict = {}   # состояние диалога добавления аккаунта: step/name/phone/client/acc
CANCEL_KB = {"inline_keyboard": [[{"text": "✖️ Отмена", "callback_data": "cancel"}]]}


async def login_cancel():
    c = LOGIN.get("client")
    LOGIN.clear()
    if c:
        try:
            await c.disconnect()
        except Exception:
            pass


async def login_step(api, cfg, accounts, chat, m):
    from telethon import errors
    text, step = m["text"].strip(), LOGIN["step"]

    async def say(t, kb=None):
        p = {"chat_id": chat, "text": t}
        if kb:
            p["reply_markup"] = kb
        await api("sendMessage", p)

    async def wipe():                       # убрать из чата телефон/код/пароль
        try:
            await api("deleteMessage", {"chat_id": chat, "message_id": m["message_id"]})
        except Exception:
            pass

    try:
        if step == "name":
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,20}", text) or any(a["name"] == text for a in accounts):
                await say("Имя: латиница/цифры, до 20 символов и не занятое. Попробуй ещё раз.", CANCEL_KB)
                return
            LOGIN.update(name=text, step="phone")
            await say("Номер телефона аккаунта в международном формате, например +79001234567", CANCEL_KB)
        elif step == "phone":
            await wipe()
            phone = "+" + re.sub(r"\D", "", text)
            acc = {"name": LOGIN["name"], "session": f"sessions/{LOGIN['name']}"}
            client = make_client(acc)
            await client.connect()
            LOGIN.update(client=client, phone=phone, acc=acc)
            await client.send_code_request(phone)
            LOGIN["step"] = "code"
            await say("Код отправлен в Telegram на этот аккаунт.\n⚠️ Введи его ЧЕРЕЗ ДЕФИСЫ, например 1-2-3-4-5: "
                      "если прислать цифрами подряд, Telegram решит, что код утёк, и аннулирует его.", CANCEL_KB)
        elif step == "code":
            await wipe()
            try:
                await LOGIN["client"].sign_in(LOGIN["phone"], re.sub(r"\D", "", text))
            except errors.SessionPasswordNeededError:
                LOGIN["step"] = "password"
                await say("Включена двухфакторная защита. Введи облачный пароль (сообщение сразу удалится).", CANCEL_KB)
                return
            except errors.PhoneCodeInvalidError:
                await say("Неверный код. Введи ещё раз через дефисы.", CANCEL_KB)
                return
            except errors.PhoneCodeExpiredError:
                await login_cancel()
                await say("Код истёк. Начни заново: /menu → Добавить аккаунт.")
                return
            await login_done(api, cfg, chat, say)
        elif step == "password":
            await wipe()
            try:
                await LOGIN["client"].sign_in(password=text)
            except errors.PasswordHashInvalidError:
                await say("Неверный пароль. Введи ещё раз.", CANCEL_KB)
                return
            await login_done(api, cfg, chat, say)
    except Exception as e:
        log("menu", "добавление аккаунта:", repr(e))
        await login_cancel()
        await say(f"⚠️ Не получилось: {e!r}\nНачни заново: /menu → Добавить аккаунт.")


async def login_done(api, cfg, chat, say):
    client, acc = LOGIN["client"], LOGIN["acc"]
    me = await client.get_me()
    cfg["accounts"].append(acc)             # тот же список, что и accounts в main()
    save_config(cfg)
    LOGIN.clear()
    start_account(cfg, acc, client)
    await say(f"✅ Аккаунт «{acc['name']}» ({me.first_name}) добавлен.\n"
              "Первая проверка кейса запущена, результат пришлю сообщением.\n"
              "Не забудь: аккаунт должен быть подписан на канал бота.")


def wake_all(accounts):
    for a in accounts:
        if not a.get("disabled"):
            WAKE[a["name"]].set()


async def handle_update(api, cfg, accounts, chat, u):
    if "callback_query" in u:
        cq = u["callback_query"]
        msg = cq.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != chat:
            return
        data, note, kind = cq.get("data", ""), "", "menu"
        if data == "add":
            await api("answerCallbackQuery", {"callback_query_id": cq["id"], "text": ""})
            if LOGIN.get("step"):
                await api("sendMessage", {"chat_id": chat, "text": "Добавление уже идёт. Закончи его или нажми «Отмена».",
                                          "reply_markup": CANCEL_KB})
            else:
                LOGIN.clear(); LOGIN["step"] = "name"
                await api("sendMessage", {"chat_id": chat, "reply_markup": CANCEL_KB,
                          "text": "➕ Новый аккаунт\nКак его назвать? Латиница/цифры, например second"})
            return
        if data == "cancel":
            await login_cancel()
            await api("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "Отменено"})
            await api("sendMessage", {"chat_id": chat, "text": "Добавление аккаунта отменено."})
            return
        if data.startswith("n:"):
            k = data[2:]
            cfg["notifications"][k] = not cfg["notifications"].get(k, True)
            save_config(cfg); kind = "settings"
        elif data.startswith("a:"):
            for a in accounts:
                if a["name"] == data[2:]:
                    a["disabled"] = not a.get("disabled")
                    if not a["disabled"]:
                        WAKE[a["name"]].set()
            save_config(cfg); kind = "accounts"
        elif data == "run":
            wake_all(accounts); note = "Запускаю проверку, результат пришлю сообщением"; kind = "status"
        elif data.startswith("m:"):
            kind = data[2:]
        text, markup = view(cfg, accounts, kind)
        await api("answerCallbackQuery", {"callback_query_id": cq["id"], "text": note})
        try:
            await api("editMessageText", {"chat_id": chat, "message_id": msg["message_id"],
                                          "text": text, "reply_markup": markup})
        except Exception:
            pass  # «message is not modified» — не страшно
    elif "message" in u:
        m = u["message"]
        if str(m.get("chat", {}).get("id")) != chat or not m.get("text"):
            return
        cmd = m["text"].split()[0].split("@")[0].lower()
        if LOGIN.get("step") and not m["text"].startswith("/"):
            await login_step(api, cfg, accounts, chat, m)
            return
        if cmd == "/cancel":
            await login_cancel()
            await api("sendMessage", {"chat_id": chat, "text": "Ок, отменено."})
            return
        if cmd == "/run":
            wake_all(accounts)
            await api("sendMessage", {"chat_id": chat, "text": "▶️ Запускаю проверку, результат пришлю сообщением"})
            return
        kind = {"/start": "menu", "/help": "menu", "/menu": "menu", "/settings": "settings",
                "/accounts": "accounts", "/status": "status"}.get(cmd)
        if kind:
            text, markup = view(cfg, accounts, kind)
            await api("sendMessage", {"chat_id": chat, "text": text, "reply_markup": markup})


async def control_bot(cfg, accounts):
    token = os.getenv("NOTIFY_BOT_TOKEN", "").strip()
    chat = os.getenv("NOTIFY_CHAT_ID", "").strip()
    if not (token and chat):
        log("menu", "меню в боте выключено: не заданы NOTIFY_BOT_TOKEN / NOTIFY_CHAT_ID")
        return
    api = lambda method, payload=None, timeout=40: asyncio.to_thread(tg_api, token, method, payload, timeout)
    try:
        await api("setMyCommands", {"commands": [
            {"command": "menu", "description": "Меню"},
            {"command": "settings", "description": "Настройки уведомлений"},
            {"command": "accounts", "description": "Аккаунты"},
            {"command": "status", "description": "Статус и КД"},
            {"command": "run", "description": "Проверить сейчас"}]})
    except Exception as e:
        log("menu", "setMyCommands:", repr(e))
    offset = 0
    log("menu", "меню в боте работает: напиши своему боту /menu")
    while True:
        try:
            r = await api("getUpdates", {"offset": offset, "timeout": 25,
                                         "allowed_updates": ["message", "callback_query"]}, 40)
        except Exception as e:
            log("menu", "getUpdates:", repr(e)); await asyncio.sleep(5); continue
        for u in r.get("result", []):
            offset = u["update_id"] + 1
            try:
                await handle_update(api, cfg, accounts, chat, u)
            except Exception as e:
                log("menu", "ошибка обработки:", repr(e))


# ---------------------------------------------------------------- main
async def cmd_add(name: str):
    cfg = load_config()
    if any(a["name"] == name for a in cfg["accounts"]):
        sys.exit(f"Аккаунт «{name}» уже есть в config.json")
    acc = {"name": name, "session": f"sessions/{name}"}
    client = make_client(acc)
    await client.start()
    me = await client.get_me()
    await client.disconnect()
    cfg["accounts"].append(acc)
    save_config(cfg)
    print(f"Добавлен аккаунт «{name}» ({me.first_name}). Запусти: python bot.py")


async def main(once: bool):
    cfg = load_config()
    accounts = cfg["accounts"]
    if not accounts:
        sys.exit("В config.json нет аккаунтов. Добавь: python bot.py --add NAME")
    headful = os.getenv("HEADFUL", "0") == "1"
    clients = {}
    for acc in accounts:                      # вход (при первом запуске спросит телефон/код)
        c = make_client(acc)
        await c.start()
        clients[acc["name"]] = c
    if not once:
        await notify(cfg, accounts[0], "startup",
                     f"🤖 Бот запущен. Аккаунтов: {len(accounts)} ({', '.join(a['name'] for a in accounts)})")
    if once:
        for acc in accounts:
            if not acc.get("disabled"):
                await run_once(cfg, acc, clients[acc["name"]], headful)
        return
    RUN["lock"], RUN["headful"] = asyncio.Lock(), headful
    for a in accounts:
        start_account(cfg, a, clients[a["name"]])
    await control_bot(cfg, accounts)          # работает вечно, если задан бот для уведомлений
    await asyncio.Event().wait()              # иначе просто держим циклы аккаунтов


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="один проход и выход")
    ap.add_argument("--add", metavar="NAME", help="добавить аккаунт")
    ap.add_argument("--list", action="store_true", help="показать аккаунты и настройки")
    a = ap.parse_args()
    for k in ("BOT_USERNAME",):
        if not os.getenv(k, "").strip() and not a.list:
            sys.exit(f"Не заполнено {k}. Файл .env должен лежать здесь: {ENV} (существует: {ENV.exists()})")
    if a.list:
        c = load_config()
        print("Уведомления:", json.dumps(c["notifications"], ensure_ascii=False))
        for x in c["accounts"]:
            print(" -", x["name"], "(отключён)" if x.get("disabled") else "")
    elif a.add:
        asyncio.run(cmd_add(a.add))
    else:
        asyncio.run(main(a.once))
