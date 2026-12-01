"""Core outage monitor port for Nashe Svitlo Monitor.

Credentials are supplied by the Android app at runtime. All state is kept in
Chaquopy's private HOME directory. No Termux commands or shell access are used.
"""

import asyncio
import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path

from telethon import TelegramClient, events

HOME = Path(os.environ.get("HOME", "."))
DATA_DIR = HOME / "monitor_data"
SESSION_DIR = HOME / "telegram_sessions"
DATA_DIR.mkdir(parents=True, exist_ok=True)
SESSION_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_SOURCES = ["@esvitlo_kyiv_ua", "https://t.me/my_test_1234567890"]
DEFAULT_TARGET = "https://t.me/nashe_svitlo"
DEFAULT_GROUPS = ["51"]
EXCLUDE_PHRASES = [
    "має світло",
    "немає світла",
    "підгрупа залишається відключеною",
]
WEEKDAYS_UA = ["Понеділок", "Вівторок", "Середа", "Четвер", "П’ятниця", "Субота", "Неділя"]

FILES = {
    "processed": DATA_DIR / "processed_messages.json",
    "last_ids": DATA_DIR / "last_original_id.json",
    "last_source": DATA_DIR / "last_source_text.json",
    "last_schedule": DATA_DIR / "last_group_schedule.json",
    "daily": DATA_DIR / "daily_messages.json",
    "last_pinned": DATA_DIR / "last_pinned_message.json",
}

_stop_event = None
_status_callback = None
_active_loop = None
_active_monitor = None


def _status(message):
    message = str(message)
    try:
        from java import jclass
        jclass("android.util.Log").i("NasheMonitorPy", message)
        jclass("ua.nashesvitlo.monitor.MonitorService").updateStatus(message)
    except Exception as e:
        try:
            jclass("android.util.Log").e("NasheMonitorPy", "Не вдалося оновити сповіщення: " + str(e))
        except Exception:
            pass
    if _status_callback:
        try:
            _status_callback(message)
        except Exception:
            pass


def _load(path, default):
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return default


def _save(path, value):
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def _norm(text):
    text = (text or "").replace("\u00a0", " ").replace("ё", "е").replace("Ё", "Е")
    return re.sub(r"\s+", " ", text).strip().casefold()


def _date_from_text(text):
    match = re.search(r"(?<!\d)(\d{2})\.(\d{2})\.(\d{4})(?!\d)", text or "")
    if not match:
        return None
    try:
        return datetime.strptime(match.group(0), "%d.%m.%Y").date()
    except ValueError:
        return None


def _is_emergency(text):
    value = _norm(text)
    # Emergency/accident notices bypass the normal group/date filters.
    markers = (
        "екстрен",
        "аварійн",
        "аварійному відключ",
        "аварійне відключ",
        "аварія",
        "термінов",
        "пошкоджен",
        "відключення через авар",
    )
    return any(marker in value for marker in markers)


def _extract_group_schedule(text, groups):
    result = {}
    for group in groups:
        # Accepts e.g. "Група 51: 14:00–18:00" and "51 група ...".
        patterns = [
            rf"(?:група|групи)\s*{re.escape(group)}(?![\d.])\s*[:：\-]?\s*([^\n\r]+)",
            rf"(?<![\d.]){re.escape(group)}(?![\d.])\s*(?:група|групи)\s*[:：\-]?\s*([^\n\r]+)",
        ]
        for pattern in patterns:
            match = re.search(pattern, text or "", flags=re.IGNORECASE)
            if match:
                value = match.group(1).strip(" \t:：-–—")
                # Stop at another group heading if several groups share a line.
                value = re.split(r"\s+(?=(?:група|групи)\s*\d+)", value, maxsplit=1, flags=re.IGNORECASE)[0]
                if value:
                    result[group] = value
                    break
    return result


def _schedule_signature(schedule):
    return hashlib.sha256(_norm("|".join(f"{k}:{v}" for k, v in sorted(schedule.items()))).encode("utf-8")).hexdigest()


class Monitor:
    def __init__(self, api_id, api_hash, bot_token, phone, source_chats=None,
                 target=DEFAULT_TARGET, role=0, backup_delay=5, groups=None, status_callback=None):
        global _status_callback
        self.api_id = int(api_id)
        self.api_hash = str(api_hash)
        self.bot_token = str(bot_token)
        self.phone = str(phone)
        self.sources = source_chats or DEFAULT_SOURCES
        self.target = target or DEFAULT_TARGET
        self.groups = [str(g).strip() for g in (groups or DEFAULT_GROUPS) if str(g).strip()]
        self.role = int(role)
        self.backup_delay = max(1, min(int(backup_delay), 3600))
        _status_callback = status_callback
        self.user = TelegramClient(str(SESSION_DIR / "user_session"), self.api_id, self.api_hash)
        self.bot = TelegramClient(str(SESSION_DIR / "bot_session"), self.api_id, self.api_hash)
        self.source_entities = []
        self.target_entity = None
        self.bot_target_entity = None
        self.processed = _load(FILES["processed"], {})
        self.last_ids = _load(FILES["last_ids"], {})
        self.last_source = _load(FILES["last_source"], {})
        self.last_schedule = _load(FILES["last_schedule"], {})
        self.daily_messages = _load(FILES["daily"], {})
        self.last_pinned = _load(FILES["last_pinned"], {"id": 0}).get("id", 0)
        self._locks = {}
        self._process_locks = {}

    async def _destination_contains(self, text):
        wanted = _norm(text)
        # Read destination history with the user's account, not the bot.
        async for message in self.user.iter_messages(self.target_entity, limit=100):
            if message.message and _norm(message.message) == wanted:
                return True
        return False

    async def _send_failover(self, source_chat_id, source_message_id, outgoing):
        lock_key = f"{source_chat_id}:{source_message_id}"
        lock = self._locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            if self.role == 1:
                await asyncio.sleep(self.backup_delay)
            sent_ids = []
            for text in outgoing:
                # Check immediately before each send to reduce cross-device races.
                if await self._destination_contains(text):
                    sent_ids.append(None)
                    continue
                sent = await self.bot.send_message(self.bot_target_entity, text)
                sent_ids.append(sent.id)
            return sent_ids

    async def _send_source_post(self, message, chat_name, text, emergency=False):
        outgoing = []
        if not emergency:
            date_value = _date_from_text(text)
            if not date_value:
                _status("Пропуск: у повідомленні не знайдено дату")
                return
            schedule = _extract_group_schedule(text, self.groups)
            if not schedule:
                _status(f"Пропуск: не знайдено розклад груп: {', '.join(self.groups)}")
                return
            signature = _schedule_signature(schedule)
            # Suppress only an immediately repeated identical schedule. If a
            # different schedule appeared in between, the old one may pass again.
            if self.last_schedule.get("signature") == signature:
                _status(f"Пропуск: розклад груп {', '.join(self.groups)} повторює попередній")
                return
            weekday = WEEKDAYS_UA[date_value.weekday()]
            short_lines = ["🇺🇦НАША ГРУПА🔱", f"{weekday}, {date_value.strftime('%d.%m.%Y')}"]
            short_lines.extend(f"Група {group}: {', '.join(part.strip() for part in re.split(r'[,;\n]+', value) if part.strip())}" for group, value in schedule.items())
            outgoing.append("\n".join(short_lines))
        else:
            outgoing = [f"👻КАНАЛ👽 {chat_name}\n\n{text}"]

        sent_ids = await self._send_failover(message.chat_id, message.id, outgoing)
        if not emergency:
            self.last_schedule = {"signature": signature, "date": date_value.strftime("%d.%m.%Y")}
            _save(FILES["last_schedule"], self.last_schedule)
        self.last_source[str(message.chat_id)] = text
        _save(FILES["last_source"], self.last_source)
        if not emergency and len(outgoing) > 1 and len(sent_ids) > 1 and sent_ids[1] is not None:
            # Only the device that actually published the short message owns its pin update.
            day_key = date_value.strftime("%d.%m.%Y")
            self.daily_messages[day_key] = int(sent_ids[1])
            _save(FILES["daily"], self.daily_messages)

    async def process_message(self, message, chat_name):
        text = message.message or ""
        if not text.strip():
            return
        key = f"{message.chat_id}:{message.id}"
        lock = self._process_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if self.processed.get(key):
                return
            if _is_emergency(text):
                await self._send_source_post(message, chat_name, text, emergency=True)
            else:
                normalized = _norm(text)
                if any(_norm(phrase) in normalized for phrase in EXCLUDE_PHRASES):
                    self.processed[key] = True
                    _save(FILES["processed"], self.processed)
                    return
                if not any(re.search(rf"(?<![\d.]){re.escape(group)}(?![\d.])", text) for group in self.groups):
                    self.processed[key] = True
                    _save(FILES["processed"], self.processed)
                    return
                await self._send_source_post(message, chat_name, text, emergency=False)
            # Mark only after successful processing. Failed sends remain retryable.
            self.processed[key] = True
            _save(FILES["processed"], self.processed)

    async def _poll_sources(self):
        while not _stop_event.is_set():
            try:
                for entity in self.source_entities:
                    chat_id = str(entity.id)
                    last_id = int(self.last_ids.get(chat_id, 0))
                    newest = None
                    async for message in self.user.iter_messages(entity, limit=30, min_id=last_id):
                        if newest is None or message.id > newest:
                            newest = message.id
                        await self.process_message(message, getattr(entity, "title", None) or getattr(entity, "username", None) or str(entity.id))
                    if newest:
                        self.last_ids[chat_id] = max(last_id, newest)
                        _save(FILES["last_ids"], self.last_ids)
            except Exception as exc:
                _status(f"Помилка опитування: {exc}")
            await asyncio.sleep(30)

    async def _pin_daily_message(self):
        while not _stop_event.is_set():
            try:
                today = datetime.now().strftime("%d.%m.%Y")
                message_id = self.daily_messages.get(today)
                if message_id and int(message_id) != int(self.last_pinned or 0):
                    await self.bot.pin_message(self.bot_target_entity, int(message_id), notify=False)
                    previous = int(self.last_pinned or 0)
                    self.last_pinned = int(message_id)
                    _save(FILES["last_pinned"], {"id": self.last_pinned})
                    if previous and previous != self.last_pinned:
                        try:
                            await self.bot.unpin_message(self.bot_target_entity, previous)
                        except Exception:
                            pass
            except Exception as exc:
                _status(f"Помилка закріплення: {exc}")
            await asyncio.sleep(20)

    async def run(self):
        global _stop_event, _active_loop, _active_monitor
        _stop_event = asyncio.Event()
        _active_loop = asyncio.get_running_loop()
        _active_monitor = self
        poll_task = None
        pin_task = None
        try:
            _status('Діагностика: підключаю Telegram-акаунт')
            await self.user.connect()
            _status('Діагностика: Telegram-акаунт підключено')
            if not await self.user.is_user_authorized():
                raise RuntimeError("Telegram-акаунт не авторизований. Спочатку заверши вхід у застосунку.")
            _status('Діагностика: запускаю Telegram-бота')
            await self.bot.start(bot_token=self.bot_token)
            _status('Діагностика: Telegram-бот запущено')
            _status('Діагностика: шукаю цільовий канал')
            self.target_entity = await self.user.get_entity(self.target)
            self.bot_target_entity = await self.bot.get_entity(self.target)
            _status('Діагностика: цільовий канал знайдено')
            _status('Діагностика: шукаю канали-джерела')
            self.source_entities = [await self.user.get_entity(item) for item in self.sources]
            _status(f'Діагностика: знайдено джерел: {len(self.source_entities)}')
            _status(f"Telegram підключено · джерел: {len(self.source_entities)}")

            # Register live handlers and poll missed messages every 30 seconds.
            for entity in self.source_entities:
                async def handler(event, source=entity):
                    await self.process_message(event.message,
                        getattr(source, "title", None) or getattr(source, "username", None) or str(source.id))
                self.user.add_event_handler(handler, events.NewMessage(chats=entity))

            # On a fresh installation, start from the current latest source IDs;
            # do not replay old channel history on first launch.
            for entity in self.source_entities:
                chat_id = str(entity.id)
                if chat_id not in self.last_ids:
                    latest = await self.user.get_messages(entity, limit=1)
                    self.last_ids[chat_id] = latest[0].id if latest else 0
            _save(FILES["last_ids"], self.last_ids)

            poll_task = asyncio.create_task(self._poll_sources())
            pin_task = asyncio.create_task(self._pin_daily_message())
            _status("Моніторинг працює")
            await self.user.run_until_disconnected()
        finally:
            if _stop_event is not None:
                _stop_event.set()
            tasks = [task for task in (poll_task, pin_task) if task is not None]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            # Setup may fail at any point, so disconnect both clients defensively.
            try:
                await self.user.disconnect()
            except Exception:
                pass
            try:
                await self.bot.disconnect()
            except Exception:
                pass
            _active_loop = None
            _active_monitor = None
            _stop_event = None

    async def stop(self):
        if _stop_event:
            _stop_event.set()
        await self.user.disconnect()
        await self.bot.disconnect()


def start_monitor(api_id, api_hash, bot_token, phone, source_chats=None,
                  target=DEFAULT_TARGET, role=0, backup_delay=5, groups=None, status_callback=None):
    """Blocking entry point; call from a dedicated background thread."""
    monitor = Monitor(api_id, api_hash, bot_token, phone, source_chats,
                     target, role, backup_delay, groups, status_callback)
    asyncio.run(monitor.run())


def telethon_version():
    import telethon
    return telethon.__version__


def stop_monitor():
    """Request shutdown safely from the Android service thread.

    Do not disconnect both clients from a second coroutine: the monitor's
    run() finally block owns cleanup and disconnects each client exactly once.
    Disconnecting the user client is enough to release run_until_disconnected.
    """
    global _active_loop, _active_monitor, _stop_event
    loop = _active_loop
    monitor = _active_monitor
    event = _stop_event
    if loop is None or monitor is None or loop.is_closed():
        return False

    def request():
        if event is not None:
            event.set()
        asyncio.create_task(monitor.user.disconnect())

    try:
        loop.call_soon_threadsafe(request)
        return True
    except RuntimeError:
        return False
