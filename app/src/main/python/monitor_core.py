"""Core outage monitor port for Nashe Svitlo Monitor.

Credentials are supplied by the Android app at runtime. All state is kept in
Chaquopy's private HOME directory. No Termux commands or shell access are used.
"""

import asyncio
import hashlib
import json
import os
import re
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from telethon import TelegramClient, events
from telethon.tl.functions.account import GetNotifySettingsRequest
from telethon.tl.types import InputNotifyPeer


def _cleanup_cutoff():
    local_midnight = datetime.now().replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return local_midnight.astimezone(timezone.utc)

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
EXCLUDE_SOURCE_PHRASES = [
    "на частині київщини запроваджено екстрені відключення",
    "на київщині запроваджено екстрені відключення",
    "на частині київщини запроваджено аварійні відключення",
    "на київщині запроваджено аварійні відключення",
    "на частині київщини запроваджено екстрені і аварійні відключення",
    "на київщині запроваджено екстрені і аварійні відключення",
    "на частині київщини запроваджено екстрені та аварійні відключення",
    "на київщині запроваджено екстрені та аварійні відключення",
    "на частині київщини запроваджено аварійні і екстрені відключення",
    "на київщині запроваджено аварійні і екстрені відключення",
    "на частині київщини запроваджено аварійні та екстрені відключення",
    "на київщині запроваджено аварійні та екстрені відключення",
]
WEEKDAYS_UA = ["Понеділок", "Вівторок", "Середа", "Четвер", "П’ятниця", "Субота", "Неділя"]

FILES = {
    "processed": DATA_DIR / "processed_messages.json",
    "last_ids": DATA_DIR / "last_original_id.json",
    "last_source": DATA_DIR / "last_source_text.json",
    "last_schedule": DATA_DIR / "last_group_schedule.json",
    "daily": DATA_DIR / "daily_messages.json",
    "last_pinned": DATA_DIR / "last_pinned_message.json",
    "schedule_pin": DATA_DIR / "last_schedule_pinned_message.json",
    "emergency_pin": DATA_DIR / "last_emergency_pinned_message.json",
    "timelines": DATA_DIR / "timeline_messages.json",
    "emergency": DATA_DIR / "emergency_state.json",
    "emergency_message": DATA_DIR / "emergency_message.json",
    "cleanup": DATA_DIR / "cleanup_state.json",
    "diagnostics_cleanup": DATA_DIR / "diagnostics_cleanup_state.json",
    "empty_greeting": DATA_DIR / "empty_chat_greeting.json",
}

_stop_event = None
_status_callback = None
_active_loop = None
_active_monitor = None
_internet_available = True
_internet_event = None


def update_internet_status(available):
    global _internet_available
    _internet_available = bool(available)
    loop = _active_loop
    event = _internet_event
    if loop is not None and event is not None and not loop.is_closed():
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            pass


def _report_progress():
    try:
        from java import jclass
        jclass("ua.nashesvitlo.monitor.MonitorService").reportProgress()
    except Exception:
        pass


def _health_error(subsystem, active):
    try:
        from java import jclass
        jclass("ua.nashesvitlo.monitor.MonitorService").setHealthError(
            str(subsystem), bool(active)
        )
    except Exception:
        pass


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


_ERROR_LOG = DATA_DIR / "monitor_error.log"
_ERROR_LOG_MAX_BYTES = 3 * 1024 * 1024
_ERROR_LOG_MAX_AGE = timedelta(days=5)


def _write_monitor_error(details, append=False):
    """Write an error record and retain only the last five days / 3 MiB."""
    try:
        now = datetime.now()
        try:
            legacy_mtime = datetime.fromtimestamp(_ERROR_LOG.stat().st_mtime)
        except OSError:
            legacy_mtime = now

        if append:
            record = (
                f"[{now.isoformat(timespec='seconds')}] ПОМИЛКА МОНІТОРИНГУ\\n"
                + str(details)
            )
            with _ERROR_LOG.open("a", encoding="utf-8") as log:
                log.write(record)
        else:
            record = (
                f"[{now.isoformat(timespec='seconds')}] ПОМИЛКА З'ЄДНАННЯ\n"
                + str(details)
            )
            _ERROR_LOG.write_text(record, encoding="utf-8")

        content = _ERROR_LOG.read_text(encoding="utf-8", errors="replace")
        chunks = re.split(
            r"(?m)(?=^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\])",
            content
        )
        retained = []
        for chunk in chunks:
            if not chunk.strip():
                continue
            match = re.match(
                r"\s*\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\]",
                chunk
            )
            try:
                record_time = (
                    datetime.fromisoformat(match.group(1))
                    if match else legacy_mtime
                )
            except ValueError:
                record_time = legacy_mtime
            if now - record_time <= _ERROR_LOG_MAX_AGE:
                retained.append(chunk)

        result = "".join(retained)
        encoded = result.encode("utf-8")
        if len(encoded) > _ERROR_LOG_MAX_BYTES:
            encoded = encoded[-_ERROR_LOG_MAX_BYTES:]
            result = encoded.decode("utf-8", errors="ignore")
        _ERROR_LOG.write_text(result, encoding="utf-8")
    except Exception:
        # Logging must never replace or hide the original monitor exception.
        pass




def _prune_monitor_error_log():
    """Remove diagnostic records older than five days and enforce the size cap."""
    now = datetime.now()
    try:
        legacy_mtime = datetime.fromtimestamp(_ERROR_LOG.stat().st_mtime)
    except OSError:
        legacy_mtime = now

    if not _ERROR_LOG.exists():
        return

    content = _ERROR_LOG.read_text(encoding="utf-8", errors="replace")
    chunks = re.split(
        r"(?m)(?=^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\])",
        content
    )
    retained = []
    for chunk in chunks:
        if not chunk.strip():
            continue
        match = re.match(
            r"\s*\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\]",
            chunk
        )
        try:
            record_time = (
                datetime.fromisoformat(match.group(1))
                if match else legacy_mtime
            )
        except ValueError:
            record_time = legacy_mtime
        if now - record_time <= _ERROR_LOG_MAX_AGE:
            retained.append(chunk)

    result = "".join(retained)
    encoded = result.encode("utf-8")
    if len(encoded) > _ERROR_LOG_MAX_BYTES:
        encoded = encoded[-_ERROR_LOG_MAX_BYTES:]
        result = encoded.decode("utf-8", errors="ignore")
    _ERROR_LOG.write_text(result, encoding="utf-8")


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
    value = " ".join(_norm(text).casefold().split())
    phrases = (
        "діють екстрені відключення",
        "застосовані екстрені відключення",
        "запроваджені екстрені відключення",
        "введені екстрені відключення",
        "застосовано екстрені відключення",
        "запроваджено екстрені відключення",
        "введено екстрені відключення",
        "введено режим екстрених відключень",
        "екстрене вимкнення світла",
        "екстрених та аварійних відключень",
        "діють аварійні відключення",
        "застосовані аварійні відключення",
        "запроваджені аварійні відключення",
        "введені аварійні відключення",
        "застосовано аварійні відключення",
        "запроваджено аварійні відключення",
        "введено аварійні відключення",
        "введено режим аварійних відключень",
        "аварійне вимкнення світла",
        "аварійних та екстрених відключень",
    )
    return (
        any(phrase in value for phrase in phrases)
        or bool(re.search(r"\bграфік\w*\b.*\bне\s+ді\w*\b", value))
    )


def _is_emergency_cancel(text):
    value = _norm(text)
    phrases = (
        "екстрені відключення скасовано",
        "екстрені відключення скасовані",
        "скасовано екстрені відключення",
        "скасовані екстрені відключення",
        "екстрені відключення світла скасовано",
        "екстрені відключення світла скасовані",
        "аварійні відключення скасовано",
        "аварійні відключення скасовані",
        "скасовано аварійні відключення",
        "скасовані аварійні відключення",
        "аварійні відключення світла скасовано",
        "аварійні відключення світла скасовані",
        "екстрені відключення світла у києві скасовані",
        "аварійні відключення світла у києві скасовані",
        "екстрені відключення світла у києві скасовано",
        "аварійні відключення світла у києві скасовано",
        "графіки відключень скасовано",
        "графіки відключень скасовані",
        "діють графіки погодинних відключень",
    )
    return any(phrase in value for phrase in phrases)


def _extract_group_schedule(text, groups):
    result = {}
    current_group = None
    collected = {}

    for line in (text or "").splitlines():
        matched = False

        for group in groups:
            escaped = re.escape(str(group))

            inline = re.compile(
                rf"^\s*>?\s*(?:група|групи)\s*{escaped}(?![\d.])\s*[:：]\s*(.*?)\s*$",
                re.I
            )
            header = re.compile(
                rf"^\s*>?\s*(?:група|групи)\s*{escaped}(?![\d.])\s*[!:：]?\s*$",
                re.I
            )

            match = inline.match(line)
            if match:
                value = match.group(1).strip()
                if _parse_intervals(value):
                    result[str(group)] = value
                current_group = None
                matched = True
                break

            if header.match(line):
                current_group = str(group)
                collected.setdefault(current_group, [])
                matched = True
                break

        if matched:
            continue

        if current_group is not None:
            interval = re.match(
                r"^\s*>?\s*інтервал\s+\d+\s*[-–—:]\s*(.*?)\s*$",
                line,
                re.I
            )
            if interval and _parse_intervals(interval.group(1)):
                collected[current_group].append(interval.group(1).strip())

    for group, intervals in collected.items():
        if intervals:
            result[group] = ", ".join(intervals)

    return result


def _parse_intervals(value):
    pattern = r"(?<!\d)(\d{1,2})(?::([0-5]\d))?\s*[–—-]\s*(\d{1,2})(?::([0-5]\d))?(?!\d)"
    intervals = []
    for match in re.finditer(pattern, value or ""):
        start = int(match.group(1)) * 60 + int(match.group(2) or 0)
        end = int(match.group(3)) * 60 + int(match.group(4) or 0)
        if 0 <= start < end <= 24 * 60:
            intervals.append((start, end))
    return intervals


def _schedule_expiry(record):
    """Return the local datetime when the schedule's final interval ends."""
    try:
        date_value = datetime.strptime(
            str(record["date"]), "%d.%m.%Y"
        ).date()
        intervals = [
            interval
            for value in record.get("schedule", {}).values()
            for interval in _parse_intervals(value)
        ]
        if not intervals:
            return None
        final_end = max(end for _, end in intervals)
        return datetime.combine(
            date_value, datetime.min.time()
        ) + timedelta(minutes=final_end)
    except (KeyError, TypeError, ValueError):
        return None


def _schedule_is_expired(record, now=None):
    current = now or datetime.now()
    expiry = _schedule_expiry(record)
    return expiry is not None and expiry <= current


def _format_clock(minutes):
    hour, minute = divmod(minutes, 60)
    return f"{hour}:{minute:02d}" if minute else str(hour)



def _timeline_color(segment_start, segment_end, date_value, now, emergency_active=False):
    today = now.date()
    if date_value < today:
        return "#20B2AA"
    if date_value > today:
        return "#FF9999"

    current = now.hour * 60 + now.minute

    if segment_end <= current:
        return "#20B2AA"
    if segment_start <= current < segment_end:
        return "#8A2BE2"
    return "#FF9999"

def _render_timeline(date_text, schedule, output_path, emergency_active=False):
    """Створює PNG шкали за допомогою Android Canvas."""
    from java import jclass, jint

    Bitmap = jclass("android.graphics.Bitmap")
    Canvas = jclass("android.graphics.Canvas")
    Paint = jclass("android.graphics.Paint")
    Color = jclass("android.graphics.Color")
    Typeface = jclass("android.graphics.Typeface")
    FileOutputStream = jclass("java.io.FileOutputStream")

    date_value = datetime.strptime(date_text, "%d.%m.%Y").date()
    now = datetime.now()
    rows = []
    max_duration = 1

    for group, value in schedule.items():
        for index, (start, end) in enumerate(_parse_intervals(value), 1):
            rows.append((str(group), index, start, end))
            max_duration = max(max_duration, end - start)

    if not rows:
        raise ValueError("У розкладі немає часових інтервалів")

    px_per_hour = 120
    left = 70
    width = max(720, left + int(max_duration * px_per_hour / 60) + 100)
    height = 70 + len(rows) * 125

    bitmap = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
    canvas = Canvas(bitmap)
    background_paint = Paint()
    background_paint.setColor(jint(Color.WHITE))
    canvas.drawPaint(background_paint)

    title_paint = Paint()
    title_paint.setAntiAlias(True)
    title_paint.setColor(jint(Color.parseColor("#202124")))
    title_paint.setTextSize(30.0)
    title_paint.setTypeface(Typeface.create("sans-serif", Typeface.BOLD))

    label_paint = Paint()
    label_paint.setAntiAlias(True)
    label_paint.setColor(jint(Color.parseColor("#202124")))
    label_paint.setTextSize(16.0)

    ZoneId = jclass("java.time.ZoneId")
    ZonedDateTime = jclass("java.time.ZonedDateTime")
    kyiv_now = ZonedDateTime.now(ZoneId.of("Europe/Kyiv"))
    timestamp = f"ОЗ - {kyiv_now.getHour()}:{kyiv_now.getMinute():02d}"
    timestamp_paint = Paint()
    timestamp_paint.setAntiAlias(True)
    timestamp_paint.setColor(jint(Color.parseColor("#202124")))
    timestamp_paint.setTextSize(20.0)
    timestamp_paint.setTypeface(Typeface.create("sans-serif", Typeface.BOLD))
    timestamp_width = timestamp_paint.measureText(timestamp)
    canvas.drawText(
        timestamp,
        float(width - 25.0 - timestamp_width),
        35.0,
        timestamp_paint
    )

    fill_paint = Paint()
    fill_paint.setAntiAlias(True)

    stroke_paint = Paint()
    stroke_paint.setAntiAlias(True)
    stroke_paint.setColor(jint(Color.BLACK))
    stroke_paint.setStyle(Paint.Style.STROKE)
    stroke_paint.setStrokeWidth(3.0)

    tick_paint = Paint()
    tick_paint.setColor(jint(Color.BLACK))
    tick_paint.setStrokeWidth(2.0)

    for row_index, (group, interval_index, start, end) in enumerate(rows):
        top = 35 + row_index * 125
        canvas.drawText(
            f"Інтервал {interval_index}",
            float(left), float(top), title_paint
        )

        bar_top = float(top + 12)
        bar_bottom = bar_top + 34.0

        boundaries = [start]
        next_boundary = ((start // 30) + 1) * 30
        while next_boundary < end:
            boundaries.append(next_boundary)
            next_boundary += 30
        boundaries.append(end)

        for segment_start, segment_end in zip(boundaries, boundaries[1:]):
            x1 = left + (segment_start - start) * px_per_hour / 60.0
            x2 = left + (segment_end - start) * px_per_hour / 60.0
            color = _timeline_color(segment_start, segment_end, date_value, now, emergency_active)
            fill_paint.setColor(jint(Color.parseColor(color)))
            canvas.drawRect(float(x1), bar_top, float(x2), bar_bottom, fill_paint)
            canvas.drawRect(float(x1), bar_top, float(x2), bar_bottom, stroke_paint)

        label_y = bar_bottom + 30.0
        label_boundaries = [start]
        next_hour = ((start // 60) + 1) * 60
        while next_hour < end:
            label_boundaries.append(next_hour)
            next_hour += 60
        if end != start:
            label_boundaries.append(end)

        for boundary in label_boundaries:
            x = left + (boundary - start) * px_per_hour / 60.0
            canvas.drawLine(float(x), bar_bottom, float(x), bar_bottom + 8.0, tick_paint)
            label = _format_clock(boundary)
            text_width = label_paint.measureText(label)
            label_x = x - text_width / 2.0
            if boundary == start:
                label_x = x
            elif boundary == end:
                label_x = x - text_width
            canvas.drawText(label, float(label_x), float(label_y), label_paint)

    stream = FileOutputStream(str(output_path))
    try:
        if not bitmap.compress(Bitmap.CompressFormat.PNG, 100, stream):
            raise IOError("Не вдалося створити PNG")
        stream.flush()
    finally:
        stream.close()
        bitmap.recycle()

    return str(output_path)


def _schedule_signature(schedule):
    return hashlib.sha256(_norm("|".join(f"{k}:{v}" for k, v in sorted(schedule.items()))).encode("utf-8")).hexdigest()


class Monitor:
    def __init__(self, api_id, api_hash, bot_token, phone, source_chats=None,
                 target=DEFAULT_TARGET, role=0, backup_delay=10, groups=None, status_callback=None):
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
        self.source_handlers = []
        self.target_entity = None
        self.bot_target_entity = None
        self.processed = _load(FILES["processed"], {})
        self.last_ids = _load(FILES["last_ids"], {})
        self.last_source = _load(FILES["last_source"], {})
        self.last_schedule = _load(FILES["last_schedule"], {})
        self.daily_messages = _load(FILES["daily"], {})
        self.timeline_messages = _load(FILES["timelines"], [])
        self.emergency_active = bool(_load(FILES["emergency"], False))
        self.emergency_message = _load(FILES["emergency_message"], {})
        if not isinstance(self.emergency_message, dict):
            self.emergency_message = {}
        self.last_pinned = _load(FILES["last_pinned"], {"id": 0}).get("id", 0)
        self.last_schedule_pin = _load(FILES["schedule_pin"], {"id": 0}).get("id", 0)
        self.emergency_pin = _load(FILES["emergency_pin"], {"id": 0}).get("id", 0)
        self.cleanup_state = _load(FILES["cleanup"], {})
        greeting_state = _load(FILES["empty_greeting"], {"id": 0})
        try:
            self.empty_greeting_id = (
                int(greeting_state.get("id") or 0)
                if isinstance(greeting_state, dict) else 0
            )
        except (TypeError, ValueError):
            self.empty_greeting_id = 0
        self._cleanup_wakeup = asyncio.Event()
        self._pin_wakeup = asyncio.Event()
        self._cleanup_requested = False
        self._network_wakeup = asyncio.Event()
        self._timeline_wakeup = asyncio.Event()
        self._locks = {}
        self._process_locks = {}
        self._history_syncing = False
        self._pin_lock = asyncio.Lock()
        self._daily_cleanup_check_requested = False
        self._timeline_refresh_lock = asyncio.Lock()

    async def _destination_find(self, text):
        wanted = _norm(text)
        # Read destination history with the user's account, not the bot.
        async for message in self.user.iter_messages(self.target_entity, limit=100):
            if message.message and _norm(message.message) == wanted:
                return int(message.id)
        return None

    async def _destination_contains(self, text):
        return await self._destination_find(text) is not None

    async def _remove_empty_chat_greeting(self):
        greeting = "💜Ку-ку! Чекаємо на новини (насправді, ні 😊 )!💜"
        message_id = int(self.empty_greeting_id or 0)

        if not message_id:
            found_id = await self._destination_find(greeting)
            message_id = int(found_id or 0)

        if not message_id:
            return True

        deleted = await self._delete_target_message_ids({message_id})

        if message_id not in deleted:
            found_id = await self._destination_find(greeting)
            if found_id is not None and int(found_id) != message_id:
                message_id = int(found_id)
                deleted = await self._delete_target_message_ids({message_id})

        if message_id in deleted:
            self.empty_greeting_id = 0
            _save(FILES["empty_greeting"], {"id": 0})
            _status("Повідомлення-привітання прибрано перед новою публікацією")
            return True

        _status("Не вдалося прибрати повідомлення-привітання")
        return False

    async def _ensure_empty_chat_greeting(self):
        greeting = "💜Ку-ку! Чекаємо на новини (насправді, ні 😊 )!💜"

        if self.role == 1:
            await asyncio.sleep(self.backup_delay)

        existing_id = await self._destination_find(greeting)

        async for message in self.user.iter_messages(
            self.target_entity
        ):
            if getattr(message, "action", None) is not None:
                continue
            if _norm(getattr(message, "message", "") or "") == _norm(greeting):
                continue
            return

        if existing_id is not None:
            self.empty_greeting_id = int(existing_id)
            _save(FILES["empty_greeting"], {"id": self.empty_greeting_id})
            try:
                await self._pin_message(self.empty_greeting_id)
            except Exception as exc:
                _status(f"Не вдалося закріпити повідомлення очікування: {type(exc).__name__}: {exc}")
            return

        sent = await self.bot.send_message(self.bot_target_entity, greeting)
        self.empty_greeting_id = int(sent.id)
        _save(FILES["empty_greeting"], {"id": self.empty_greeting_id})
        _status(f"Привітання додано до порожнього чату · ID {sent.id}")
        try:
            await self._pin_message(self.empty_greeting_id)
        except Exception as exc:
            _status(f"Не вдалося закріпити повідомлення очікування: {type(exc).__name__}: {exc}")

    async def _destination_latest_text(self):
        async for message in self.user.iter_messages(self.target_entity, limit=10):
            if message.message and message.message.strip():
                return message.message
        return ""

    async def _delete_target_message_ids(self, message_ids):
        """Unpin and delete only the explicitly supplied target messages."""
        deleted_ids = set()

        async def call_with_retry(client, method, message_id):
            action = getattr(client, method)
            entity = (
                self.bot_target_entity
                if client is self.bot
                else self.target_entity
            )
            try:
                if method == "unpin_message":
                    await action(entity, message_id, notify=False)
                else:
                    await action(entity, [message_id])
                return None
            except Exception as exc:
                wait = getattr(exc, "seconds", None)
                if wait is not None:
                    await asyncio.sleep(float(wait) + 1)
                    try:
                        if method == "unpin_message":
                            await action(entity, message_id, notify=False)
                        else:
                            await action(entity, [message_id])
                        return None
                    except Exception as retry_exc:
                        return retry_exc
                return exc

        for value in set(message_ids):
            try:
                message_id = int(value)
            except (TypeError, ValueError):
                continue

            try:
                message = await self.user.get_messages(
                    self.target_entity, ids=message_id
                )
                if message and getattr(message, "pinned", False):
                    error = await call_with_retry(
                        self.bot, "unpin_message", message_id
                    )
                    if error is not None:
                        error = await call_with_retry(
                            self.user, "unpin_message", message_id
                        )
                    if error is not None:
                        _status(
                            f"Не вдалося зняти закріплення {message_id}: "
                            f"{type(error).__name__}: {error}"
                        )

                error = await call_with_retry(
                    self.bot, "delete_messages", message_id
                )
                if error is not None:
                    error = await call_with_retry(
                        self.user, "delete_messages", message_id
                    )

                if error is None:
                    deleted_ids.add(message_id)
                else:
                    _status(
                        f"Не вдалося видалити повідомлення {message_id}: "
                        f"{type(error).__name__}: {error}"
                    )
            except Exception as exc:
                _status(
                    f"Помилка видалення повідомлення {message_id}: "
                    f"{type(exc).__name__}: {exc}"
                )

        return deleted_ids

    async def _send_timeline_photo(self, caption, schedule, date_value, text_message_id=None):
        image_path = DATA_DIR / f"timeline_{date_value.strftime('%Y%m%d')}.png"
        if text_message_id is None:
            greeting_removed = await self._remove_empty_chat_greeting()
            text_sent = await self.bot.send_message(
                self.bot_target_entity, caption
            )
            if not greeting_removed:
                await self._remove_empty_chat_greeting()
            text_message_id = int(text_sent.id)

        _render_timeline(
            date_value.strftime("%d.%m.%Y"),
            schedule,
            image_path,
            self.emergency_active
        )
        photo_sent = await self.bot.send_file(
            self.bot_target_entity,
            str(image_path)
        )
        return int(text_message_id), int(photo_sent.id)

    async def _send_failover(self, source_chat_id, source_message_id, outgoing, historical=False):
        lock_key = f"{source_chat_id}:{source_message_id}"
        lock = self._locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            if self.role == 1 and not historical:
                await asyncio.sleep(self.backup_delay)
            sent_ids = []
            for text in outgoing:
                # Do not block a genuine emergency activation based on
                # the latest message in the destination channel.
                # Check immediately before each send to reduce cross-device races.
                if await self._destination_contains(text):
                    sent_ids.append(None)
                    continue
                greeting_removed = await self._remove_empty_chat_greeting()
                sent = await self.bot.send_message(self.bot_target_entity, text)
                if not greeting_removed:
                    await self._remove_empty_chat_greeting()
                sent_ids.append(sent.id)
            return sent_ids

    async def _send_timeline_failover(self, source_chat_id, source_message_id, caption, schedule, date_value, historical=False):
        lock_key = f"{source_chat_id}:{source_message_id}"
        lock = self._locks.setdefault(lock_key, asyncio.Lock())

        async with lock:
            if self.role == 1 and not historical:
                await asyncio.sleep(self.backup_delay)

            existing_id = await self._destination_find(caption)
            if existing_id is None:
                return await self._send_timeline_photo(
                    caption, schedule, date_value
                )

            next_message = None
            async for message in self.user.iter_messages(
                self.target_entity,
                min_id=existing_id,
                reverse=True,
                limit=10
            ):
                if not getattr(message, "photo", None):
                    continue

                reply = getattr(message, "reply_to", None)
                reply_id = getattr(reply, "reply_to_msg_id", None)

                if reply_id == existing_id or (
                    message.id == existing_id + 1 and reply_id is None
                ):
                    next_message = message
                    break

            image_path = DATA_DIR / f"timeline_{date_value.strftime('%Y%m%d')}.png"

            if next_message is not None:
                _render_timeline(
                    date_value.strftime("%d.%m.%Y"),
                    schedule,
                    image_path,
                    self.emergency_active
                )
                try:
                    await self.bot.edit_message(
                        self.bot_target_entity,
                        int(next_message.id),
                        file=str(image_path)
                    )
                except Exception as exc:
                    if type(exc).__name__ != "MessageNotModifiedError":
                        raise

                return int(existing_id), int(next_message.id)

            _status(
                f"Розклад {existing_id}: фото поруч не знайдено, "
                "надсилаю фото окремим повідомленням після тексту"
            )
            return await self._send_timeline_photo(
                caption, schedule, date_value, existing_id
            )

    async def _replace_schedule_for_date(
        self, day_key, preserve_message_ids=None
    ):
        """Remove previous schedule messages while preserving the new post."""
        preserve_ids = {
            int(value) for value in (preserve_message_ids or set())
            if value is not None
        }
        old_records = [
            item for item in self.timeline_messages
            if str(item.get("date", "")) == str(day_key)
        ]
        if not old_records:
            return set()

        message_ids = set()
        for item in old_records:
            for value in (
                item.get("text_id", item.get("id")),
                item.get("photo_id"),
                *(item.get("pin_service_message_ids") or []),
            ):
                try:
                    if value is not None:
                        message_ids.add(int(value))
                except (TypeError, ValueError):
                    pass

        message_ids.difference_update(preserve_ids)
        deleted_ids = await self._delete_target_message_ids(message_ids)
        orphan_ids = message_ids - deleted_ids

        kept_records = []
        removed_records = 0
        for item in self.timeline_messages:
            record_ids = set()
            for value in (
                item.get("text_id", item.get("id")),
                item.get("photo_id"),
                *(item.get("pin_service_message_ids") or []),
            ):
                try:
                    if value is not None and int(value) > 0:
                        record_ids.add(int(value))
                except (TypeError, ValueError):
                    pass

            remaining_ids = record_ids - preserve_ids
            if (
                str(item.get("date", "")) == str(day_key)
                and record_ids
                and remaining_ids.issubset(deleted_ids | orphan_ids)
            ):
                removed_records += 1
                continue
            kept_records.append(item)

        self.timeline_messages = kept_records
        _save(FILES["timelines"], self.timeline_messages)

        daily_id = self.daily_messages.get(str(day_key))
        if daily_id is not None:
            try:
                if int(daily_id) in deleted_ids:
                    self.daily_messages.pop(str(day_key), None)
                    _save(FILES["daily"], self.daily_messages)
            except (TypeError, ValueError):
                pass

        if int(self.last_schedule_pin or 0) in deleted_ids:
            self.last_schedule_pin = 0
            _save(FILES["schedule_pin"], {"id": 0})

        if int(self.last_pinned or 0) in deleted_ids:
            self.last_pinned = 0
            _save(FILES["last_pinned"], {"id": 0})

        date_file = DATA_DIR / (
            "timeline_" + datetime.strptime(
                str(day_key), "%d.%m.%Y"
            ).strftime("%Y%m%d") + ".png"
        )
        still_referenced = any(
            str(item.get("date", "")) == str(day_key)
            for item in self.timeline_messages
        )
        if not still_referenced and not preserve_ids:
            try:
                date_file.unlink(missing_ok=True)
            except OSError as exc:
                _status(f"Не вдалося видалити PNG {date_file.name}: {exc}")

        _status(
            f"Заміна графіка {day_key}: видалено повідомлень "
            f"{len(deleted_ids)}, записів {removed_records}, "
            f"залишено ID для повторного видалення {len(orphan_ids)}"
        )
        return orphan_ids

    async def _send_source_post(self, message, chat_name, text, emergency=False, historical=False):
        if emergency:
            outgoing = [f"👻КАНАЛ👽 {chat_name}\n\n{text}"]
            sent_ids = await self._send_failover(message.chat_id, message.id, outgoing, historical)
            message_id = sent_ids[0] if sent_ids else None
            if message_id is None:
                message_id = await self._destination_find(outgoing[0])
            return int(message_id) if message_id is not None else None
        else:
            date_value = _date_from_text(text)
            if not date_value:
                _status("Пропуск: у повідомленні не знайдено дату")
                return True
            schedule = _extract_group_schedule(text, self.groups)
            if not schedule:
                _status(f"Пропуск: не знайдено розклад груп: {', '.join(self.groups)}")
                return True
            if not any(_parse_intervals(value) for value in schedule.values()):
                _status("Пропуск: не знайдено часові інтервали")
                return True

            signature = _schedule_signature(schedule)
            # Suppress only an immediately repeated identical schedule.
            day_key = date_value.strftime("%d.%m.%Y")
            if (
                self.last_schedule.get("signature") == signature
                and self.last_schedule.get("date") == day_key
            ):
                _status(f"Пропуск: розклад груп {', '.join(self.groups)} на {day_key} уже надсилався")
                return True

            weekday = WEEKDAYS_UA[date_value.weekday()]
            marker = (
                "ВО"
                if re.search(r"\bоновлений\b", text, re.IGNORECASE)
                else "В"
            )
            short_lines = [
                f"👻КАНАЛ👽 {chat_name} ({marker})",
                "",
                "🇺🇦НАША ГРУПА🔱",
                f"{weekday}, {date_value.strftime('%d.%m.%Y')}",
            ]
            for group, value in schedule.items():
                parts = re.findall(
                    r"\d{1,2}(?::[0-5]\d)?\s*[–—-]\s*\d{1,2}(?::[0-5]\d)?",
                    value
                )
                short_lines.append(f"Група {group}!")
                short_lines.extend(
                    f"Інтервал {index} - {part.strip()}"
                    for index, part in enumerate(parts, 1)
                )
            caption = "\n".join(short_lines)

            text_message_id, photo_message_id = await self._send_timeline_failover(
                message.chat_id, message.id, caption, schedule, date_value, historical
            )
            message_id = text_message_id
            if message_id is None:
                return None

            orphan_message_ids = await self._replace_schedule_for_date(
                day_key,
                {
                    int(value)
                    for value in (text_message_id, photo_message_id)
                    if value is not None
                }
            )

            if message_id is not None:
                day_key = date_value.strftime("%d.%m.%Y")
                self.daily_messages[day_key] = int(message_id)
                _save(FILES["daily"], self.daily_messages)

                record = {
                    "id": int(text_message_id),
                    "text_id": int(text_message_id),
                    "photo_id": int(photo_message_id),
                    "orphan_message_ids": sorted(orphan_message_ids),
                    "date": day_key,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "schedule": schedule,
                }
                self.timeline_messages = [
                    item for item in self.timeline_messages
                    if int(item.get("id", 0)) != int(message_id)
                ]
                self.timeline_messages.append(record)
                _save(FILES["timelines"], self.timeline_messages)
                self._pin_wakeup.set()

                self._cleanup_requested = True
                self._cleanup_wakeup.set()

            self.last_schedule = {
                "signature": signature,
                "date": date_value.strftime("%d.%m.%Y"),
            }
            _save(FILES["last_schedule"], self.last_schedule)

        self.last_source[str(message.chat_id)] = text
        _save(FILES["last_source"], self.last_source)
        return int(message_id) if message_id is not None else None

    async def process_message(self, message, chat_name, historical=False):
        text = message.message or ""
        if not text.strip():
            return True
        key = f"{message.chat_id}:{message.id}"
        lock = self._process_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if self.processed.get(key):
                return True
            normalized = _norm(text)
            if any(_norm(phrase) in normalized for phrase in EXCLUDE_SOURCE_PHRASES):
                _status(f"Повідомлення {message.id} відфільтровано: заборонена фраза джерела")
                self.processed[key] = True
                _save(FILES["processed"], self.processed)
                return True
            has_schedule = bool(
                _date_from_text(text)
                and (
                    parsed_schedule := _extract_group_schedule(
                        text, self.groups
                    )
                )
                and any(
                    _parse_intervals(value)
                    for value in parsed_schedule.values()
                )
            )
            if _is_emergency_cancel(text) and not has_schedule:
                if self.emergency_message.get("type") == "cancel":
                    self.processed[key] = True
                    _save(FILES["processed"], self.processed)
                    _status("Повторне скасування пропущено: скасування вже опубліковане")
                    return True

                previous_emergency_id = int(
                    self.emergency_message.get("id") or 0
                )
                sent_id = await self._send_source_post(message, chat_name, text, emergency=True, historical=historical)
                if sent_id is None:
                    return False
                self.emergency_active = False
                _save(FILES["emergency"], self.emergency_active)

                emergency_pin_id = int(self.emergency_pin or 0)
                previous_pinned_id = int(self.last_pinned or 0)
                schedule_id = self._latest_schedule_message_id()

                if schedule_id:
                    await self._pin_message(schedule_id)

                already_unpinned = (
                    schedule_id
                    and int(schedule_id) != previous_pinned_id
                    and emergency_pin_id == previous_pinned_id
                )

                if (
                    emergency_pin_id
                    and emergency_pin_id != int(schedule_id or 0)
                    and not already_unpinned
                ):
                    try:
                        await self.bot.unpin_message(
                            self.bot_target_entity, emergency_pin_id,
                            notify=False
                        )
                    except Exception as exc:
                        _status(f"Не вдалося зняти аварійне закріплення: {exc}")
                        _health_error("pin", True)

                if not schedule_id and emergency_pin_id:
                    if int(self.last_pinned or 0) == emergency_pin_id:
                        self.last_pinned = 0
                        _save(FILES["last_pinned"], {"id": 0})

                self.emergency_pin = 0
                _save(FILES["emergency_pin"], {"id": 0})

                if previous_emergency_id and previous_emergency_id != int(sent_id):
                    await self._delete_target_message_ids({previous_emergency_id})

                received_date = (
                    message.date.astimezone().strftime("%Y-%m-%d")
                    if message.date else datetime.now().strftime("%Y-%m-%d")
                )
                self.emergency_message = {
                    "id": int(sent_id),
                    "type": "cancel",
                    "date": received_date,
                }
                _save(FILES["emergency_message"], self.emergency_message)
                self._cleanup_wakeup.set()
            elif _is_emergency(text):
                if (
                    self.emergency_message.get("type") == "activation"
                    and self.emergency_message.get("id")
                ):
                    self.processed[key] = True
                    _save(FILES["processed"], self.processed)
                    _status("Повторну аварійну активацію пропущено: активація вже опублікована")
                    return True

                previous_emergency_id = int(
                    self.emergency_message.get("id") or 0
                )
                emergency_id = await self._send_source_post(
                    message, chat_name, text, emergency=True, historical=historical
                )
                if emergency_id is None:
                    return False
                self.emergency_active = True
                _save(FILES["emergency"], self.emergency_active)
                if emergency_id:
                    self.emergency_pin = int(emergency_id)
                    _save(FILES["emergency_pin"], {"id": self.emergency_pin})
                    await self._pin_message(self.emergency_pin)

                if previous_emergency_id and previous_emergency_id != int(emergency_id):
                    await self._delete_target_message_ids({previous_emergency_id})

                received_date = (
                    message.date.astimezone().strftime("%Y-%m-%d")
                    if message.date else datetime.now().strftime("%Y-%m-%d")
                )
                self.emergency_message = {
                    "id": int(emergency_id),
                    "type": "activation",
                    "date": received_date,
                }
                _save(FILES["emergency_message"], self.emergency_message)
                self._cleanup_wakeup.set()
            else:
                normalized = _norm(text)
                if (
                    not has_schedule
                    and any(_norm(phrase) in normalized for phrase in EXCLUDE_PHRASES)
                ):
                    _status(f"Повідомлення {message.id} відфільтровано: виключена фраза")
                    self.processed[key] = True
                    _save(FILES["processed"], self.processed)
                    return True
                if not any(
                    re.search(rf"(?<![\d.]){re.escape(group)}(?![\d.])", text)
                    for group in self.groups
                ):
                    self.processed[key] = True
                    _save(FILES["processed"], self.processed)
                    return True
                sent_id = await self._send_source_post(
                    message, chat_name, text, emergency=False, historical=historical
                )
                if sent_id is None:
                    _status(f"Повідомлення {message.id}: публікацію не завершено")
                    return False
            result_id = (
                sent_id if "sent_id" in locals()
                else emergency_id
            )
            result_type = (
                "скасування" if _is_emergency_cancel(text) and not has_schedule
                else "аварійна активація" if _is_emergency(text)
                else "графік"
            )
            _status(
                f"Повідомлення оброблено: {chat_name}; ID джерела {message.id}; "
                f"тип: {result_type}; ID публікації: {result_id}"
            )
            self.processed[key] = True
            _save(FILES["processed"], self.processed)
            return True

    async def _refresh_entities_and_handlers(self):
        target_entity = await asyncio.wait_for(
            self.user.get_entity(self.target), timeout=15
        )
        bot_target_entity = await asyncio.wait_for(
            self.bot.get_entity(self.target), timeout=15
        )
        source_entities = [
            await asyncio.wait_for(self.user.get_entity(item), timeout=15)
            for item in self.sources
        ]

        new_handlers = []
        try:
            for entity in source_entities:
                async def handler(event, source=entity):
                    if self._history_syncing:
                        return
                    await self.process_message(
                        event.message,
                        getattr(source, "title", None)
                        or getattr(source, "username", None)
                        or str(source.id)
                    )

                event_filter = events.NewMessage(chats=entity)
                new_handlers.append(handler)
                self.user.add_event_handler(handler, event_filter)
        except Exception:
            for handler in new_handlers:
                self.user.remove_event_handler(handler)
            raise

        old_handlers = self.source_handlers

        for handler in old_handlers:
            self.user.remove_event_handler(handler)

        self.source_handlers = new_handlers
        self.target_entity = target_entity
        self.bot_target_entity = bot_target_entity
        self.source_entities = source_entities

        _status(
            f"Канали та обробники оновлено · джерел: {len(self.source_entities)}"
        )

    async def _watch_internet(self):
        while not _stop_event.is_set():
            await _internet_event.wait()
            _internet_event.clear()
            self._network_wakeup.set()

            if not _internet_available:
                self._history_syncing = True
                _health_error("telegram_connection", True)
                _status("Інтернет втрачено. Очікую відновлення мережі...")
            else:
                _status("Інтернет відновлено. Перепідключення до Telegram...")

    async def _wait_for_network_or_stop(self, timeout):
        if self._network_wakeup.is_set():
            self._network_wakeup.clear()
            return

        stop_task = asyncio.create_task(_stop_event.wait())
        network_task = asyncio.create_task(self._network_wakeup.wait())
        try:
            await asyncio.wait(
                (stop_task, network_task),
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in (stop_task, network_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stop_task, network_task, return_exceptions=True)

    async def _poll_sources(self):
        retry_delays = [5, 10, 15, 30]
        retry_index = 0
        was_disconnected = False

        while not _stop_event.is_set():
            try:
                if not _internet_available:
                    self._history_syncing = True
                    await self._wait_for_network_or_stop(3600)
                    continue

                if not self.user.is_connected():
                    was_disconnected = True
                    self._history_syncing = True
                    _status("Інтернет або з'єднання з Telegram відсутнє. Очікую перепідключення...")
                    await asyncio.wait_for(self.user.connect(), timeout=20)
                    if not await asyncio.wait_for(
                        self.user.is_user_authorized(), timeout=15
                    ):
                        raise RuntimeError("Telegram-акаунт не авторизований")

                if not self.bot.is_connected():
                    was_disconnected = True
                    self._history_syncing = True
                    _status("З'єднання Telegram-бота відсутнє. Перепідключення...")
                    await asyncio.wait_for(self.bot.connect(), timeout=20)
                    if not await asyncio.wait_for(
                        self.bot.is_user_authorized(), timeout=15
                    ):
                        await asyncio.wait_for(
                            self.bot.start(bot_token=self.bot_token), timeout=30
                        )


                if was_disconnected:
                    await asyncio.wait_for(self.user.get_me(), timeout=15)
                    await asyncio.wait_for(self.bot.get_me(), timeout=15)
                    await self._refresh_entities_and_handlers()

                history_sync_complete = True
                for entity in self.source_entities:
                    chat_id = str(entity.id)
                    last_id = int(self.last_ids.get(chat_id, 0))
                    chat_name = (
                        getattr(entity, "title", None)
                        or getattr(entity, "username", None)
                        or str(entity.id)
                    )
                    message_iterator = self.user.iter_messages(
                        entity, min_id=last_id, reverse=True
                    ).__aiter__()
                    while True:
                        try:
                            message = await message_iterator.__anext__()
                        except StopAsyncIteration:
                            break

                        ok = await self.process_message(
                            message, chat_name, historical=was_disconnected
                        )
                        if not ok:
                            if was_disconnected:
                                history_sync_complete = False
                            break

                        _report_progress()
                        self.last_ids[chat_id] = int(message.id)
                        _save(FILES["last_ids"], self.last_ids)

                        if _stop_event.is_set():
                            if was_disconnected:
                                history_sync_complete = False
                            break

                    if not _stop_event.is_set():
                        _report_progress()

                    if was_disconnected and not history_sync_complete:
                        break

                if was_disconnected and history_sync_complete:
                    _health_error("telegram_connection", False)
                    _status("З'єднання з Telegram відновлено")
                    self._daily_cleanup_check_requested = True
                    self._cleanup_wakeup.set()
                    self._history_syncing = False
                    self._timeline_wakeup.set()
                    was_disconnected = False

                retry_index = 0
                try:
                    await asyncio.wait_for(_stop_event.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass

            except Exception as exc:
                was_disconnected = True
                self._history_syncing = True
                _health_error("telegram_connection", True)
                details = traceback.format_exc()
                _write_monitor_error(details, append=False)
                retry_delay = retry_delays[min(retry_index, len(retry_delays) - 1)]
                retry_index = min(retry_index + 1, len(retry_delays) - 1)
                _status(
                    f"Інтернет або з'єднання з Telegram недоступне. "
                    f"Помилка: {type(exc).__name__}: {exc!r}. "
                    f"Наступна спроба через {retry_delay} с."
                )
                await self._wait_for_network_or_stop(retry_delay)

    async def _refresh_timeline_images(self):
        async with self._timeline_refresh_lock:
            await self._refresh_timeline_images_locked()

    async def _refresh_timeline_images_locked(self):
        if not _internet_available or not self.bot.is_connected():
            return

        await self.bot.get_me()

        records = list(self.timeline_messages)
        updated = skipped = failed = checked = 0

        for record in records:
            if _stop_event.is_set():
                break

            checked += 1
            text_id = record.get("text_id", record.get("id", "?"))
            photo_value = record.get("photo_id")

            if not photo_value:
                skipped += 1
                _status(f"Шкалу {text_id}: немає photo_id, пропускаю")
                continue

            try:
                photo_id = int(photo_value)
                date_key = datetime.strptime(
                    str(record["date"]), "%d.%m.%Y"
                ).strftime("%Y%m%d")
                image_path = DATA_DIR / f"timeline_{date_key}.png"
                photo_message = await self.bot.get_messages(
                    self.bot_target_entity, ids=photo_id
                )

                if not photo_message or not getattr(photo_message, "photo", None):
                    skipped += 1
                    _status(f"Шкалу {text_id}: фото {photo_id} недоступне в Telegram")
                    continue

                for attempt in range(3):
                    _render_timeline(
                        str(record["date"]), record["schedule"],
                        image_path, self.emergency_active
                    )
                    try:
                        await self.bot.edit_message(
                            self.bot_target_entity, photo_id,
                            file=str(image_path)
                        )
                        updated += 1
                        break
                    except Exception as exc:
                        name = type(exc).__name__
                        if name == "MessageNotModifiedError":
                            skipped += 1
                            _status(f"Шкалу {text_id}: фото {photo_id} вже актуальне")
                            break
                        if name == "MessageIdInvalidError":
                            skipped += 1
                            _status(f"Шкалу {text_id}: фото {photo_id} більше недоступне")
                            break
                        if attempt == 2:
                            raise
                        await asyncio.sleep(5)

            except Exception as exc:
                failed += 1
                _status(f"Помилка шкали {text_id}: {type(exc).__name__}: {exc}")
                continue

        _health_error("photos", failed > 0)
        if failed > 0:
            raise RuntimeError(
                f"Не вдалося оновити фотографій шкал: {failed}"
            )
    async def _sync_timeline_history(self, cutoff=None):
        sync_cutoff = cutoff or _cleanup_cutoff()
        saved_records = {
            int(item.get("text_id", item.get("id", 0))): item
            for item in self.timeline_messages
            if item.get("text_id", item.get("id"))
        }
        messages = []
        async for message in self.user.iter_messages(self.target_entity):
            # Schedule dates may be later than their Telegram arrival dates.
            # Scan the complete target history before deciding what has expired.
            messages.append(message)
        messages.reverse()

        history_message_ids = {int(message.id) for message in messages}
        protected_pin_target_ids = set()
        protected_values = [
            self.emergency_pin,
            self.last_pinned,
            self.last_schedule_pin,
            self.emergency_message.get("id"),
            *self.daily_messages.values(),
        ]
        for value in protected_values:
            try:
                if value is not None and int(value) > 0:
                    protected_pin_target_ids.add(int(value))
            except (TypeError, ValueError):
                pass

        photos_by_reply = {}
        pin_services_by_reply = {}
        for candidate in messages:
            reply = getattr(candidate, "reply_to", None)
            reply_id = getattr(reply, "reply_to_msg_id", None)

            if getattr(candidate, "photo", None) and reply_id is not None:
                photos_by_reply[int(reply_id)] = int(candidate.id)

            action = getattr(candidate, "action", None)
            if (
                action is not None
                and type(action).__name__ == "MessageActionPinMessage"
                and reply_id is not None
            ):
                pin_services_by_reply.setdefault(
                    int(reply_id), []
                ).append(int(candidate.id))

        records = []
        history_text_ids = set()
        for index, message in enumerate(messages):
            if _stop_event.is_set():
                return False
            text = message.message or ""
            if "🇺🇦НАША ГРУПА🔱" not in text:
                continue
            date_value = _date_from_text(text)
            if not date_value:
                continue
            schedule = _extract_group_schedule(text, self.groups)
            if not schedule or not any(
                _parse_intervals(value) for value in schedule.values()
            ):
                continue

            text_id = int(message.id)
            history_text_ids.add(text_id)
            saved = saved_records.get(text_id, {})
            photo_id = photos_by_reply.get(text_id)

            if photo_id is None and saved.get("photo_id"):
                saved_photo_id = int(saved["photo_id"])
                saved_photo = next(
                    (
                        item for item in messages
                        if int(item.id) == saved_photo_id
                    ),
                    None
                )
                if saved_photo is None:
                    saved_photo = await self.user.get_messages(
                        self.target_entity, ids=saved_photo_id
                    )
                if saved_photo and getattr(saved_photo, "photo", None):
                    photo_id = saved_photo_id

            if photo_id is None and index + 1 < len(messages):
                following = messages[index + 1]
                if (
                    getattr(following, "photo", None)
                    and int(following.id) == text_id + 1
                ):
                    reply = getattr(following, "reply_to", None)
                    reply_id = getattr(reply, "reply_to_msg_id", None)
                    if reply_id is None or int(reply_id) == text_id:
                        photo_id = int(following.id)

            if photo_id is None:
                _status(f"Шкалу {text_id}: фото не знайдено, нове фото не надсилаю")

            records.append({
                "id": text_id,
                "text_id": text_id,
                "photo_id": int(photo_id) if photo_id else None,
                "pin_service_message_ids": pin_services_by_reply.get(
                    text_id, []
                ),
                "date": date_value.strftime("%d.%m.%Y"),
                "created_at": (
                    message.date.replace(tzinfo=timezone.utc)
                    if message.date and message.date.tzinfo is None
                    else message.date
                ).isoformat() if message.date else None,
                "schedule": schedule,
            })

        for text_id, saved in saved_records.items():
            restored = next(
                (
                    item for item in records
                    if int(item.get("text_id", item.get("id", 0))) == text_id
                ),
                None
            )
            if restored is not None:
                restored["orphan_message_ids"] = sorted({
                    int(value)
                    for value in (
                        saved.get("orphan_message_ids") or []
                    )
                    if value is not None
                })
                restored["pin_service_message_ids"] = sorted({
                    int(value)
                    for value in (
                        restored.get("pin_service_message_ids") or []
                    ) + (
                        saved.get("pin_service_message_ids") or []
                    )
                    if value is not None
                })
                continue

            created_at = saved.get("created_at")
            if not created_at:
                continue

            try:
                created = datetime.fromisoformat(
                    str(created_at).replace("Z", "+00:00")
                )
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue

            if (
                created >= sync_cutoff
                or saved.get("orphan_message_ids")
                or saved.get("pin_service_message_ids")
            ):
                records.append(saved)

        # Keep only the newest Telegram schedule for each date.
        actual_by_date = {}
        saved_only = []
        for item in records:
            text_id = int(item.get("text_id", item.get("id", 0)))
            day_key = item.get("date")
            if text_id in history_text_ids:
                actual_by_date.setdefault(day_key, []).append(item)
            else:
                saved_only.append(item)

        deduplicated = []
        for day_key, day_records in actual_by_date.items():
            winner = max(
                day_records,
                key=lambda item: int(item.get("text_id", item.get("id", 0)))
            )
            pending_ids = set(
                int(value)
                for value in (winner.get("orphan_message_ids") or [])
                if value is not None
            )

            for older in day_records:
                if older is winner:
                    continue
                for value in (
                    older.get("text_id", older.get("id")),
                    older.get("photo_id"),
                    *(older.get("pin_service_message_ids") or []),
                    *(older.get("orphan_message_ids") or [])
                ):
                    try:
                        if value is not None:
                            pending_ids.add(int(value))
                    except (TypeError, ValueError):
                        pass

            for saved in saved_only:
                if saved.get("date") != day_key:
                    continue
                for value in (
                    saved.get("text_id", saved.get("id")),
                    saved.get("photo_id"),
                    *(saved.get("pin_service_message_ids") or []),
                    *(saved.get("orphan_message_ids") or [])
                ):
                    try:
                        if value is not None:
                            pending_ids.add(int(value))
                    except (TypeError, ValueError):
                        pass

            winner_ids = {
                int(value)
                for value in (
                    winner.get("text_id", winner.get("id")),
                    winner.get("photo_id"),
                    *(winner.get("pin_service_message_ids") or [])
                )
                if value is not None
            }
            winner["orphan_message_ids"] = sorted(
                pending_ids - winner_ids
            )
            deduplicated.append(winner)

            if len(day_records) > 1:
                _status(
                    f"Дублікати графіка {day_key}: залишаю найновіший "
                    f"ID {winner.get('text_id', winner.get('id'))}; "
                    f"на видалення передано "
                    f"{len(winner['orphan_message_ids'])} ID"
                )

        for saved in saved_only:
            if saved.get("date") not in actual_by_date:
                deduplicated.append(saved)

        records = deduplicated

        orphan_pin_service_ids = set()
        for reply_id, service_ids in pin_services_by_reply.items():
            if (
                reply_id not in history_message_ids
                and reply_id not in protected_pin_target_ids
            ):
                orphan_pin_service_ids.update(service_ids)

        if records and orphan_pin_service_ids:
            latest_record = max(
                records,
                key=lambda item: int(
                    item.get("text_id", item.get("id", 0))
                )
            )
            existing_orphans = {
                int(value)
                for value in (latest_record.get("orphan_message_ids") or [])
                if value is not None
            }
            latest_record["orphan_message_ids"] = sorted(
                existing_orphans | orphan_pin_service_ids
            )
            _status(
                f"Знайдено застарілих службових закріплень: "
                f"{len(orphan_pin_service_ids)}; передано на очищення"
            )

        has_schedule_messages = any(
            "🇺🇦НАША ГРУПА🔱" in (message.message or "")
            for message in messages
        )
        if saved_records and not records and (
            not messages or has_schedule_messages
        ):
            _status(
                "Синхронізацію перервано: Telegram не повернув "
                "жодного придатного розкладу; локальні записи збережено"
            )
            return False

        records.sort(
            key=lambda item: int(item.get("text_id", item.get("id", 0)))
        )
        self.timeline_messages = records
        _save(FILES["timelines"], self.timeline_messages)
        return True


    async def _cleanup_old_target_messages(self, cutoff=None):
        """Delete expired schedules and old non-schedule target messages."""
        if cutoff is None:
            cutoff = _cleanup_cutoff()

        now = datetime.now()
        today = now.date()
        scanned = old_found = deleted = skipped_forbidden = 0
        service_deleted = 0
        failed_examples = []
        scanned_examples = []
        deleted_ids = set()

        schedule_ids = set()
        for item in self.timeline_messages:
            for value in (
                item.get("text_id", item.get("id")),
                item.get("photo_id"),
                *(item.get("pin_service_message_ids") or []),
            ):
                try:
                    if value is not None:
                        schedule_ids.add(int(value))
                except (TypeError, ValueError):
                    pass
            for value in item.get("orphan_message_ids", []):
                try:
                    schedule_ids.add(int(value))
                except (TypeError, ValueError):
                    pass

        kept_records = []
        records_changed = False
        for item in self.timeline_messages:
            orphan_ids = set()
            for value in item.get("orphan_message_ids", []):
                try:
                    orphan_ids.add(int(value))
                except (TypeError, ValueError):
                    pass

            if orphan_ids:
                for orphan_id in sorted(orphan_ids):
                    try:
                        orphan_message = await self.user.get_messages(
                            self.target_entity, ids=orphan_id
                        )
                        _status(
                            f"ORPHAN DELETE DIAG: date={item.get('date')} "
                            f"orphan_id={orphan_id} "
                            f"last_pinned={int(self.last_pinned or 0)} "
                            f"exists={orphan_message is not None} "
                            f"pinned={getattr(orphan_message, 'pinned', None)}"
                        )
                    except Exception as exc:
                        _status(
                            f"ORPHAN DELETE DIAG ERROR: "
                            f"orphan_id={orphan_id} "
                            f"{type(exc).__name__}: {exc}"
                        )

                orphan_deleted = await self._delete_target_message_ids(
                    orphan_ids
                )
                deleted_ids.update(orphan_deleted)
                deleted += len(orphan_deleted)
                remaining_orphans = sorted(orphan_ids - orphan_deleted)
                if remaining_orphans != item.get("orphan_message_ids", []):
                    item["orphan_message_ids"] = remaining_orphans
                    records_changed = True

            try:
                schedule_date = datetime.strptime(
                    str(item["date"]), "%d.%m.%Y"
                ).date()
            except (KeyError, TypeError, ValueError):
                kept_records.append(item)
                continue

            expired = schedule_date < today or _schedule_is_expired(item, now)
            if not expired:
                kept_records.append(item)
                continue

            record_ids = set()
            for value in (
                item.get("text_id", item.get("id")),
                item.get("photo_id"),
                *(item.get("pin_service_message_ids") or []),
            ):
                try:
                    if value is not None:
                        record_ids.add(int(value))
                except (TypeError, ValueError):
                    pass

            remaining_orphans = set()
            for value in item.get("orphan_message_ids", []):
                try:
                    remaining_orphans.add(int(value))
                except (TypeError, ValueError):
                    pass

            if not record_ids:
                if remaining_orphans:
                    kept_records.append(item)
                    skipped_forbidden += len(remaining_orphans)
                else:
                    kept_records.append(item)
                continue

            record_deleted = await self._delete_target_message_ids(record_ids)
            deleted_ids.update(record_deleted)
            deleted += len(record_deleted)
            service_ids = set()
            for value in item.get("pin_service_message_ids") or []:
                try:
                    service_ids.add(int(value))
                except (TypeError, ValueError):
                    pass
            service_deleted += len(record_deleted & service_ids)

            failed_record_ids = record_ids - record_deleted
            if failed_record_ids or remaining_orphans:
                kept_records.append(item)
                skipped_forbidden += (
                    len(failed_record_ids) + len(remaining_orphans)
                )
                if len(failed_examples) < 10:
                    failed_examples.append(
                        f"Графік {item.get('date')}: не видалено "
                        f"{sorted(failed_record_ids | remaining_orphans)}"
                    )

        if (
            records_changed
            or len(kept_records) != len(self.timeline_messages)
        ):
            self.timeline_messages = kept_records
            _save(FILES["timelines"], self.timeline_messages)

        emergency_id = 0
        try:
            emergency_id = int(self.emergency_message.get("id") or 0)
        except (TypeError, ValueError):
            pass

        if (
            self.emergency_message.get("type") == "cancel"
            and self.emergency_message.get("date")
        ):
            try:
                cancellation_date = datetime.strptime(
                    str(self.emergency_message["date"]), "%Y-%m-%d"
                ).date()
            except (TypeError, ValueError):
                cancellation_date = today

            if cancellation_date < today and emergency_id:
                cancellation_deleted = await self._delete_target_message_ids(
                    {emergency_id}
                )
                deleted_ids.update(cancellation_deleted)
                deleted += len(cancellation_deleted)
                if emergency_id in cancellation_deleted:
                    self.emergency_message = {}
                    _save(
                        FILES["emergency_message"],
                        self.emergency_message
                    )
                    if int(self.emergency_pin or 0) == emergency_id:
                        self.emergency_pin = 0
                        _save(FILES["emergency_pin"], {"id": 0})
                else:
                    skipped_forbidden += 1
                    if len(failed_examples) < 10:
                        failed_examples.append(
                            f"Скасування {emergency_id}: не видалено"
                        )

        async def safe_call(client, entity, method, message_id):
            action = getattr(client, method)
            try:
                if method == "unpin_message":
                    await action(entity, message_id, notify=False)
                else:
                    await action(entity, [message_id])
                return None
            except Exception as exc:
                wait = getattr(exc, "seconds", None)
                if wait is not None:
                    await asyncio.sleep(float(wait) + 1)
                    try:
                        if method == "unpin_message":
                            await action(entity, message_id, notify=False)
                        else:
                            await action(entity, [message_id])
                        return None
                    except Exception as retry_exc:
                        return retry_exc
                return exc

        protected_emergency_ids = {emergency_id} if emergency_id else set()

        async for message in self.user.iter_messages(
            self.target_entity, reverse=True
        ):
            message_date = message.date
            if message_date is None:
                continue
            if message_date.tzinfo is None:
                message_date = message_date.replace(tzinfo=timezone.utc)
            if message_date >= cutoff:
                continue
            if getattr(message, "action", None) is not None:
                continue

            message_id = int(message.id)
            if message_id in schedule_ids or message_id in protected_emergency_ids:
                continue
            if (
                self.emergency_active
                and message_id == int(self.emergency_pin or 0)
            ):
                continue

            scanned += 1

            if len(scanned_examples) < 20:
                message_date_for_log = getattr(message, "date", None)
                date_text = (
                    message_date_for_log.isoformat()
                    if message_date_for_log is not None
                    else "немає"
                )
                action_for_log = getattr(message, "action", None)
                has_text = bool(getattr(message, "message", None))
                has_photo = bool(getattr(message, "photo", None))
                has_media = bool(getattr(message, "media", None))

                if action_for_log is not None:
                    kind = f"службове:{type(action_for_log).__name__}"
                elif has_photo and has_text:
                    kind = "текст+фото"
                elif has_photo:
                    kind = "фото"
                elif has_media and has_text:
                    kind = "текст+медіа"
                elif has_media:
                    kind = "медіа"
                elif has_text:
                    kind = "текст"
                else:
                    kind = "інше"

                scanned_examples.append(
                    f"id={getattr(message, 'id', '?')}; "
                    f"дата={date_text}; тип={kind}; "
                    f"закріплено={'так' if getattr(message, 'pinned', False) else 'ні'}"
                )

            old_found += 1

            if getattr(message, "pinned", False):
                await safe_call(
                    self.bot, self.bot_target_entity,
                    "unpin_message", message_id
                )
                await safe_call(
                    self.user, self.target_entity,
                    "unpin_message", message_id
                )

            result = await safe_call(
                self.bot, self.bot_target_entity,
                "delete_messages", message_id
            )
            if result is None:
                deleted += 1
                deleted_ids.add(message_id)
                continue

            result = await safe_call(
                self.user, self.target_entity,
                "delete_messages", message_id
            )
            if result is None:
                deleted += 1
                deleted_ids.add(message_id)
                continue

            skipped_forbidden += 1
            if len(failed_examples) < 10:
                failed_examples.append(
                    f"{message_id}: {type(result).__name__}: {result}"
                )

        if deleted_ids:
            for day_key, value in list(self.daily_messages.items()):
                try:
                    if int(value) in deleted_ids:
                        self.daily_messages.pop(day_key, None)
                except (TypeError, ValueError):
                    pass
            _save(FILES["daily"], self.daily_messages)

            if int(self.last_schedule_pin or 0) in deleted_ids:
                self.last_schedule_pin = 0
                _save(FILES["schedule_pin"], {"id": 0})

            if int(self.last_pinned or 0) in deleted_ids:
                self.last_pinned = 0
                _save(FILES["last_pinned"], {"id": 0})

        return {
            "scanned": scanned,
            "old_found": old_found,
            "deleted": deleted,
            "service_deleted": service_deleted,
            "skipped_forbidden": skipped_forbidden,
            "failed_examples": failed_examples,
            "scanned_examples": scanned_examples,
        }

    async def _cleanup_local_files(self, cutoff=None, strict=False):
        """Keep PNG files referenced by remaining timeline records."""
        removed = 0
        freed = 0
        failures = []

        async with self._timeline_refresh_lock:
            referenced_dates = set()
            for item in self.timeline_messages:
                try:
                    date_key = datetime.strptime(
                        str(item["date"]), "%d.%m.%Y"
                    ).strftime("%Y%m%d")
                    referenced_dates.add(date_key)
                except (KeyError, TypeError, ValueError):
                    continue

            for path in DATA_DIR.glob("timeline_*.png"):
                try:
                    date_key = path.stem.removeprefix("timeline_")
                    if date_key in referenced_dates:
                        continue

                    size = path.stat().st_size
                    path.unlink()
                    removed += 1
                    freed += size
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    failures.append(f"{path.name}: {exc}")
                    _health_error("cleanup", True)
                    _status(
                        f"Не вдалося очистити локальний файл "
                        f"{path.name}: {exc}"
                    )

        if strict and failures:
            raise RuntimeError(
                "Не вдалося очистити локальні файли: "
                + "; ".join(failures)
            )
        return removed, freed

    async def _cleanup_target_scheduler(self):
        """Clean at 00:05, after reconnection, and at schedule expiry."""
        _status("Планувальник очищення запущено: 00:05 + відновлення зв’язку + завершення графіків")

        now = datetime.now()
        next_midnight = now.replace(
            hour=0, minute=5, second=0, microsecond=0
        ) + timedelta(days=1)
        daily_pending = False
        expiry_retry_at = None

        while not _stop_event.is_set():
            now = datetime.now()
            if self._daily_cleanup_check_requested:
                self._daily_cleanup_check_requested = False
                daily_pending = (
                    self.cleanup_state.get("daily_date")
                    != now.strftime("%Y-%m-%d")
                )
            if now >= next_midnight:
                daily_pending = (
                    self.cleanup_state.get("daily_date")
                    != now.strftime("%Y-%m-%d")
                )
                next_midnight += timedelta(days=1)

            deadlines = []
            for item in self.timeline_messages:
                expiry = _schedule_expiry(item)
                if expiry is not None:
                    deadlines.append(expiry)

            if (
                self.emergency_message.get("type") == "cancel"
                and self.emergency_message.get("date")
            ):
                try:
                    cancel_date = datetime.strptime(
                        str(self.emergency_message["date"]), "%Y-%m-%d"
                    ).date()
                    deadlines.append(
                        datetime.combine(
                            cancel_date + timedelta(days=1),
                            datetime.min.time()
                        )
                    )
                except (TypeError, ValueError):
                    pass

            orphan_due = any(
                item.get("orphan_message_ids")
                for item in self.timeline_messages
            )
            expired_due = (
                any(deadline <= now for deadline in deadlines)
                or orphan_due
            )
            retry_due = (
                expiry_retry_at is not None and now >= expiry_retry_at
            )
            expiry_pending = expired_due and (
                expiry_retry_at is None or retry_due
            )

            if (
                daily_pending or expiry_pending or self._cleanup_requested
            ):
                self._cleanup_wakeup.clear()
                if (
                    self.bot.is_connected()
                    and self.bot_target_entity is not None
                ):
                    if daily_pending:
                        reason = "за розкладом о 00:05"
                    elif expiry_pending:
                        reason = "після завершення графіка або строку скасування"
                    else:
                        reason = "після надходження нового графіка"

                    requested_cleanup = self._cleanup_requested
                    self._cleanup_requested = False
                    daily_required = daily_pending
                    try:
                        _status(f"Очищення каналу {reason}")
                        cleanup_cutoff = _cleanup_cutoff()
                        history_synced = await self._sync_timeline_history(
                            cleanup_cutoff
                        )
                        if daily_required and history_synced is not True:
                            raise RuntimeError(
                                "Синхронізація історії Telegram не завершилася успішно"
                            )

                        cleanup_result = await self._cleanup_old_target_messages(
                            cleanup_cutoff
                        )
                        local_removed, local_freed = (
                            await self._cleanup_local_files(
                                cleanup_cutoff, strict=daily_required
                            )
                        )

                        remaining_due = any(
                            (
                                (expiry := _schedule_expiry(item)) is not None
                                and expiry <= datetime.now()
                            )
                            or bool(item.get("orphan_message_ids"))
                            for item in self.timeline_messages
                        )
                        if (
                            self.emergency_message.get("type") == "cancel"
                            and self.emergency_message.get("date")
                        ):
                            try:
                                cancel_date = datetime.strptime(
                                    str(self.emergency_message["date"]),
                                    "%Y-%m-%d"
                                ).date()
                                remaining_due = remaining_due or (
                                    cancel_date < datetime.now().date()
                                )
                            except (TypeError, ValueError):
                                pass

                        if daily_required:
                            if (
                                cleanup_result["skipped_forbidden"]
                                or cleanup_result["failed_examples"]
                            ):
                                raise RuntimeError(
                                    "Не всі старі повідомлення вдалося видалити"
                                )
                            if remaining_due:
                                raise RuntimeError(
                                    "Після очищення залишилися прострочені записи або ID"
                                )
                            updated_state = dict(self.cleanup_state)
                            updated_state["daily_date"] = (
                                datetime.now().strftime("%Y-%m-%d")
                            )
                            _save(FILES["cleanup"], updated_state)
                            self.cleanup_state = updated_state
                            daily_pending = False

                        _health_error("cleanup", False)
                        cleanup_has_activity = any((
                            cleanup_result["scanned"],
                            cleanup_result["old_found"],
                            cleanup_result["deleted"],
                            cleanup_result["skipped_forbidden"],
                            len(cleanup_result["failed_examples"]),
                            cleanup_result["service_deleted"],
                            local_removed,
                            local_freed,
                        ))
                        if daily_required or cleanup_has_activity:
                            _status(
                                f"Очищення завершено · перевірено: {cleanup_result['scanned']}; "
                                f"старих знайдено: {cleanup_result['old_found']}; "
                                f"видалено: {cleanup_result['deleted']}; "
                                f"службових повідомлень видалено: {cleanup_result['service_deleted']}; "
                                f"не видалено/пропущено: {cleanup_result['skipped_forbidden']}; "
                                f"локальних файлів: {local_removed}; "
                                f"звільнено: {local_freed} байт"
                            )
                        for example in cleanup_result.get("scanned_examples", []):
                            _status(f"Перевірено Telegram: {example}")

                        for error in cleanup_result["failed_examples"]:
                            _status(f"Не видалено повідомлення: {error}")
                        expiry_retry_at = (
                            datetime.now() + timedelta(minutes=5)
                            if remaining_due else None
                        )

                        if not remaining_due:
                            await self._ensure_empty_chat_greeting()
                            self._pin_wakeup.set()
                    except Exception as exc:
                        if requested_cleanup:
                            self._cleanup_requested = True
                        _health_error("cleanup", True)
                        _status(
                            "Очищення відкладено до відновлення з'єднання: "
                            f"{type(exc).__name__}: {exc}"
                        )
                        try:
                            await asyncio.wait_for(
                                self._cleanup_wakeup.wait(),
                                timeout=300
                            )
                        except asyncio.TimeoutError:
                            pass
                        except asyncio.CancelledError:
                            raise
                else:
                    _status(
                        "Очищення очікує відновлення з'єднання з Telegram"
                    )
                    try:
                        await self._cleanup_wakeup.wait()
                    except asyncio.CancelledError:
                        raise
            else:
                future_deadlines = [
                    deadline for deadline in deadlines if deadline > now
                ]
                wake_at = min(
                    [next_midnight]
                    + future_deadlines
                    + ([expiry_retry_at] if expiry_retry_at else [])
                )
                delay = max(1.0, (wake_at - datetime.now()).total_seconds())
                self._cleanup_wakeup.clear()
                try:
                    await asyncio.wait_for(
                        self._cleanup_wakeup.wait(), timeout=delay
                    )
                except asyncio.TimeoutError:
                    pass

    async def _update_timeline_images(self):
        retry_delays = [30, 60, 120, 180, 240, 300]

        async def wait_for_timeline_signal(timeout):
            stop_task = asyncio.create_task(_stop_event.wait())
            wake_task = asyncio.create_task(self._timeline_wakeup.wait())
            try:
                done, _ = await asyncio.wait(
                    (stop_task, wake_task),
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED
                )
                return wake_task in done and not _stop_event.is_set()
            finally:
                for task in (stop_task, wake_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(
                    stop_task, wake_task, return_exceptions=True
                )
                self._timeline_wakeup.clear()

        async def refresh_with_retry():
            retry_index = 0
            while not _stop_event.is_set():
                if not _internet_available or not self.bot.is_connected():
                    await wait_for_timeline_signal(3600)
                    continue

                try:
                    self._timeline_wakeup.clear()
                    await self._refresh_timeline_images()
                    return
                except Exception as exc:
                    _health_error("photos", True)
                    retry_delay = retry_delays[
                        min(retry_index, len(retry_delays) - 1)
                    ]
                    retry_index = min(
                        retry_index + 1, len(retry_delays) - 1
                    )
                    _status(
                        f"Помилка оновлення фотографій шкал: "
                        f"{type(exc).__name__}: {exc!r}. "
                        f"Наступна спроба через {retry_delay} с."
                    )
                    await wait_for_timeline_signal(retry_delay)

        # Наступний запуск завжди прив'язаний до межі 00 або 30 хвилин.
        next_run = (
            int(datetime.now().timestamp() // 1800) + 1
        ) * 1800

        # Зберігаємо негайне оновлення після запуску моніторингу.
        await refresh_with_retry()

        while not _stop_event.is_set():
            delay = max(
                0.1, next_run - datetime.now().timestamp()
            )
            woke_by_reconnect = await wait_for_timeline_signal(delay)
            if _stop_event.is_set():
                break

            if woke_by_reconnect:
                await refresh_with_retry()
                continue

            now = datetime.now().timestamp()
            if now >= next_run:
                while next_run <= now:
                    next_run += 1800
                await refresh_with_retry()

    def _latest_schedule_message_id(self):
        today = datetime.now().strftime("%d.%m.%Y")
        records = []

        for record in self.timeline_messages:
            try:
                if str(record["date"]) != today:
                    continue
                message_id = int(
                    record.get("text_id") or record.get("id") or 0
                )
                if message_id:
                    records.append(message_id)
            except (KeyError, TypeError, ValueError):
                continue

        daily_message_id = self.daily_messages.get(today)
        if daily_message_id:
            records.append(int(daily_message_id))

        return max(records) if records else None

    async def _pin_message(self, message_id):
        message_id = int(message_id)
        async with self._pin_lock:
            actual_message = await self.user.get_messages(
                self.target_entity, ids=message_id
            )
            if (
                actual_message is not None
                and getattr(actual_message, "pinned", False)
            ):
                self.last_pinned = message_id
                _save(FILES["last_pinned"], {"id": message_id})
                _health_error("pin", False)
                _status(
                    f"Закріплення пропущено: повідомлення {message_id} "
                    f"вже закріплене в Telegram"
                )
                return

            _status(f"Закріплення: починаю закріплення повідомлення {message_id}")
            await self.bot.unpin_message(self.bot_target_entity, notify=False)
            await self.bot.pin_message(
                self.bot_target_entity, message_id, notify=False
            )
            _status(f"Закріплення: Telegram прийняв закріплення повідомлення {message_id}")

            # Remove only the Telegram service record for this exact pin.
            try:
                await asyncio.sleep(1)
                pin_service_ids = []

                async for candidate in self.user.iter_messages(
                    self.target_entity,
                    min_id=message_id,
                    limit=20
                ):
                    action = getattr(candidate, "action", None)
                    reply = getattr(candidate, "reply_to", None)
                    reply_id = getattr(reply, "reply_to_msg_id", None)

                    if (
                        action is not None
                        and type(action).__name__ == "MessageActionPinMessage"
                        and reply_id is not None
                        and int(reply_id) == message_id
                    ):
                        pin_service_ids.append(int(candidate.id))

                if pin_service_ids:
                    deleted = await self._delete_target_message_ids(
                        pin_service_ids
                    )
            except Exception as exc:
                _status(
                    f"Не вдалося прибрати службовий запис закріплення: "
                    f"{type(exc).__name__}: {exc}"
                )

            self.last_pinned = message_id
            _save(FILES["last_pinned"], {"id": message_id})
            _health_error("pin", False)
            _status(f"Закріплення завершено: повідомлення {message_id}; службових записів видалено: {len(pin_service_ids) if 'pin_service_ids' in locals() else 0}")

    async def _pin_daily_message(self):
        retry_delays = [30, 60, 120, 180, 240, 300]
        retry_index = 0

        while not _stop_event.is_set():
            # Сигнал очищується до перевірки стану, щоб не загубити
            # подію, яка надійде під час виконання цього циклу.
            self._pin_wakeup.clear()
            retry_delay = None

            try:
                now = datetime.now()
                candidates = []

                for record in self.timeline_messages:
                    try:
                        schedule_date = datetime.strptime(
                            record.get("date", ""), "%d.%m.%Y"
                        ).date()
                        candidate_id = int(
                            record.get("text_id") or record.get("id") or 0
                        )
                        if candidate_id <= 0:
                            continue

                        if (
                            schedule_date >= now.date()
                            and not _schedule_is_expired(record, now)
                        ):
                            candidates.append((schedule_date, candidate_id))
                    except (TypeError, ValueError):
                        continue

                today_candidates = [
                    item for item in candidates if item[0] == now.date()
                ]
                if today_candidates:
                    selected = max(today_candidates, key=lambda item: item[1])
                elif candidates:
                    selected = min(
                        candidates, key=lambda item: (item[0], -item[1])
                    )
                else:
                    selected = None

                message_id = selected[1] if selected else None

                if message_id and int(self.last_schedule_pin or 0) != message_id:
                    self.last_schedule_pin = int(message_id)
                    _save(FILES["schedule_pin"], {"id": self.last_schedule_pin})

                current_pinned = int(self.last_pinned or 0)

                if (
                    not self.emergency_active
                    and message_id
                    and int(message_id) != current_pinned
                ):
                    actual_message = await self.user.get_messages(
                        self.target_entity, ids=int(message_id)
                    )

                    if (
                        actual_message is not None
                        and getattr(actual_message, "pinned", False)
                    ):
                        _status(
                            f"Повідомлення {message_id} вже закріплене в Telegram"
                        )
                        self.last_pinned = int(message_id)
                        _save(FILES["last_pinned"], {"id": int(message_id)})
                    else:
                        greeting = (
                            "💜Ку-ку! Чекаємо на новини "
                            "(насправді, ні 😊 )!💜"
                        )
                        greeting_id = await self._destination_find(greeting)

                        if greeting_id is not None:
                            self.empty_greeting_id = int(greeting_id)
                            if not await self._remove_empty_chat_greeting():
                                raise RuntimeError(
                                    "Не вдалося прибрати привітання перед закріпленням графіка"
                                )
                        elif self.empty_greeting_id:
                            self.empty_greeting_id = 0
                            _save(FILES["empty_greeting"], {"id": 0})

                        await self._pin_message(message_id)

                    retry_index = 0

            except Exception as exc:
                _health_error("pin", True)
                retry_delay = retry_delays[
                    min(retry_index, len(retry_delays) - 1)
                ]
                retry_index = min(
                    retry_index + 1, len(retry_delays) - 1
                )
                _status(
                    f"Помилка закріплення: "
                    f"{type(exc).__name__}: {exc!r}. "
                    f"Повторна спроба через {retry_delay} с."
                )

            # У штатному режимі — лише очікування події або зупинки.
            # Тайм-аут є тільки повторною спробою після помилки.
            stop_task = asyncio.create_task(_stop_event.wait())
            pin_task = asyncio.create_task(self._pin_wakeup.wait())
            try:
                await asyncio.wait(
                    [stop_task, pin_task],
                    timeout=retry_delay,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for task in (stop_task, pin_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(
                    stop_task, pin_task, return_exceptions=True
                )

    async def _restore_emergency_state(self):
        latest_event = None

        for entity in self.source_entities:
            async for message in self.user.iter_messages(entity, limit=500):
                text = getattr(message, "message", "") or ""
                has_schedule = bool(
                    _date_from_text(text)
                    and (
                        parsed_schedule := _extract_group_schedule(
                            text, self.groups
                        )
                    )
                    and any(
                        _parse_intervals(value)
                        for value in parsed_schedule.values()
                    )
                )
                if _is_emergency_cancel(text) and not has_schedule:
                    state = False
                elif _is_emergency(text):
                    state = True
                else:
                    continue

                event_time = message.date.timestamp()
                if latest_event is None or event_time > latest_event[0]:
                    latest_event = (event_time, state, message.id)
                break

        if latest_event is None:
            _status(
                f"Екстрений стан без змін: "
                f"{'АКТИВНИЙ' if self.emergency_active else 'НЕАКТИВНИЙ'}"
            )
            return

        self.emergency_active = latest_event[1]
        _save(FILES["emergency"], self.emergency_active)

        expected_type = "activation" if self.emergency_active else "cancel"
        saved_type = self.emergency_message.get("type")
        saved_id = self.emergency_message.get("id")

        if saved_type == expected_type and saved_id:
            _status(
                f"Екстрений стан відновлено: "
                f"{'АКТИВНИЙ' if self.emergency_active else 'НЕАКТИВНИЙ'}; "
                f"ID повідомлення {saved_id}"
            )
            return

        restored_message = None
        async for target_message in self.user.iter_messages(
            self.target_entity, limit=500
        ):
            target_text = getattr(target_message, "message", "") or ""
            if not target_text.startswith("👻КАНАЛ👽"):
                continue

            if _is_emergency_cancel(target_text):
                target_type = "cancel"
            elif _is_emergency(target_text):
                target_type = "activation"
            else:
                continue

            if target_type == expected_type:
                restored_message = target_message
                break

        if restored_message is not None:
            received_date = (
                restored_message.date.astimezone().strftime("%Y-%m-%d")
                if restored_message.date
                else datetime.now().strftime("%Y-%m-%d")
            )
            self.emergency_message = {
                "id": int(restored_message.id),
                "type": expected_type,
                "date": received_date,
            }
            _save(FILES["emergency_message"], self.emergency_message)
            if expected_type == "activation":
                self.emergency_pin = int(restored_message.id)
                _save(FILES["emergency_pin"], {"id": self.emergency_pin})
        else:
            self.emergency_message = {}
            _save(FILES["emergency_message"], self.emergency_message)

        _status(
            f"Екстрений стан відновлено: "
            f"{'АКТИВНИЙ' if self.emergency_active else 'НЕАКТИВНИЙ'}; "
            f"повідомлення джерела {latest_event[2]}; "
            f"ID повідомлення каналу: "
            f"{self.emergency_message.get('id', 'не знайдено')}"
        )

    async def _connect_initial_clients(self):
        retry_delays = [5, 10, 15, 30]
        retry_index = 0

        while not _stop_event.is_set():
            try:
                if not self.user.is_connected():
                    await asyncio.wait_for(self.user.connect(), timeout=20)

                if not await self.user.is_user_authorized():
                    raise RuntimeError(
                        "Telegram-акаунт не авторизований. "
                        "Спочатку заверши вхід у застосунку."
                    )

                if not self.bot.is_connected():
                    await asyncio.wait_for(
                        self.bot.start(bot_token=self.bot_token),
                        timeout=30
                    )
                elif not await self.bot.is_user_authorized():
                    await asyncio.wait_for(
                        self.bot.start(bot_token=self.bot_token),
                        timeout=30
                    )

                return

            except RuntimeError as exc:
                if "не авторизований" in str(exc):
                    raise
                error = exc
            except Exception as exc:
                error = exc

            try:
                await self.user.disconnect()
            except Exception:
                pass
            try:
                await self.bot.disconnect()
            except Exception:
                pass

            delay = retry_delays[min(retry_index, len(retry_delays) - 1)]
            retry_index = min(retry_index + 1, len(retry_delays) - 1)
            _status(
                f"Не вдалося підключитися до Telegram: "
                f"{type(error).__name__}: {error!r}. "
                f"Наступна спроба через {delay} с."
            )

            try:
                await asyncio.wait_for(_stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _initialize_monitor(self):
        await self._connect_initial_clients()
        if _stop_event.is_set():
            return

        self.bot_id = int((await self.bot.get_me()).id)
        await self._refresh_entities_and_handlers()

        await self._restore_emergency_state()
        if self.emergency_active and self.emergency_pin:
            await self._pin_message(self.emergency_pin)


        for entity in self.source_entities:
            chat_id = str(entity.id)
            if chat_id not in self.last_ids:
                recent = await self.user.get_messages(entity, limit=20)
                self.last_ids[chat_id] = min(
                    (int(message.id) for message in recent), default=1
                ) - 1
        _save(FILES["last_ids"], self.last_ids)

        _status(f"Telegram підключено · джерел: {len(self.source_entities)}")

    async def _monthly_diagnostics_cleanup_scheduler(self):
        """Clear diagnostic journals monthly, once internet is available."""
        while not _stop_event.is_set():
            now = datetime.now()
            month_key = now.strftime("%Y-%m")
            due = now.replace(
                day=1, hour=0, minute=10, second=0, microsecond=0
            )
            state = _load(FILES["diagnostics_cleanup"], {})
            last_month = (
                state.get("last_completed_month")
                if isinstance(state, dict) else None
            )
            today_key = now.strftime("%Y-%m-%d")
            last_day = (
                state.get("last_error_log_cleanup_date")
                if isinstance(state, dict) else None
            )
            daily_due = now.replace(
                hour=0, minute=10, second=0, microsecond=0
            )

            if now >= daily_due and last_day != today_key:
                try:
                    _prune_monitor_error_log()
                    latest_state = _load(FILES["diagnostics_cleanup"], {})
                    if not isinstance(latest_state, dict):
                        latest_state = {}
                    latest_state["last_error_log_cleanup_date"] = today_key
                    _save(FILES["diagnostics_cleanup"], latest_state)
                except Exception as exc:
                    try:
                        from java import jclass
                        jclass("android.util.Log").w(
                            "NasheMonitor",
                            "Не вдалося щодня очистити журнал помилок: "
                            + str(exc)
                        )
                    except Exception:
                        pass

            if now >= due and last_month != month_key and _internet_available:
                try:
                    from java import jclass
                    jclass(
                        "ua.nashesvitlo.monitor.MonitorService"
                    ).clearDiagnosticLog()
                    _ERROR_LOG.write_text("", encoding="utf-8")
                    latest_state = _load(FILES["diagnostics_cleanup"], {})
                    if not isinstance(latest_state, dict):
                        latest_state = {}
                    latest_state["last_completed_month"] = month_key
                    _save(FILES["diagnostics_cleanup"], latest_state)
                except Exception as exc:
                    try:
                        from java import jclass
                        jclass("android.util.Log").w(
                            "NasheMonitor",
                            "Не вдалося очистити діагностику: "
                            + str(exc)
                        )
                    except Exception:
                        pass

            try:
                await asyncio.wait_for(_stop_event.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise

    async def run(self):
        global _stop_event, _active_loop, _active_monitor, _internet_event
        _stop_event = asyncio.Event()
        _internet_event = asyncio.Event()
        _active_loop = asyncio.get_running_loop()
        _active_monitor = self
        watcher_task = asyncio.create_task(
            self._watch_internet(), name="watch_internet"
        )
        diagnostics_task = asyncio.create_task(
            self._monthly_diagnostics_cleanup_scheduler(),
            name="monthly_diagnostics_cleanup"
        )
        if not _internet_available:
            _internet_event.set()
        self.cleanup_startup_cutoff = _cleanup_cutoff()
        poll_task = None
        pin_task = None
        timeline_task = None
        cleanup_task = None

        retry_delays = [5, 10, 15, 30]
        retry_index = 0

        try:
            while not _stop_event.is_set():
                if not _internet_available:
                    await self._wait_for_network_or_stop(3600)
                    continue
                try:
                    await self._initialize_monitor()
                    break
                except RuntimeError as exc:
                    if "не авторизований" in str(exc):
                        raise
                    error = exc
                except Exception as exc:
                    error = exc

                if _stop_event.is_set():
                    break

                try:
                    await self.user.disconnect()
                except Exception:
                    pass
                try:
                    await self.bot.disconnect()
                except Exception:
                    pass

                delay = retry_delays[min(retry_index, len(retry_delays) - 1)]
                retry_index = min(retry_index + 1, len(retry_delays) - 1)
                _status(
                    f"Помилка початкової підготовки: "
                    f"{type(error).__name__}: {error!r}. "
                    f"Повторна ініціалізація через {delay} с."
                )

                await self._wait_for_network_or_stop(delay)

            if _stop_event.is_set():
                return

            poll_task = asyncio.create_task(
                self._poll_sources(), name="poll_sources"
            )
            pin_task = asyncio.create_task(
                self._pin_daily_message(), name="pin_daily_message"
            )
            timeline_task = asyncio.create_task(
                self._update_timeline_images(), name="update_timeline_images"
            )
            cleanup_task = asyncio.create_task(
                self._cleanup_target_scheduler(), name="cleanup_target_scheduler"
            )
            tasks = (
                poll_task, pin_task, timeline_task, cleanup_task,
                watcher_task, diagnostics_task
            )
            _status("Моніторинг працює")

            while not _stop_event.is_set():
                done, _ = await asyncio.wait(
                    tasks,
                    timeout=1,
                    return_when=asyncio.FIRST_COMPLETED
                )

                if not done:
                    continue

                if _stop_event.is_set():
                    break

                for task in done:
                    try:
                        task.result()
                    except asyncio.CancelledError:
                        details = (
                            f"\n[{datetime.now().isoformat(timespec='seconds')}] "
                            f"СКАСОВАНО ФОНОВУ ЗАДАЧУ: {task.get_name()}\n"
                            f"Coroutine: {task.get_coro()!r}\n"
                            f"{traceback.format_exc()}\n"
                        )
                        _write_monitor_error(details, append=True)

                        if _stop_event.is_set():
                            break

                        replacement_task = None

                        if task is poll_task:
                            _status(
                                "Задачу опитування скасовано. "
                                "Відновлюю з'єднання та опитування..."
                            )
                            try:
                                await self.user.disconnect()
                            except Exception:
                                pass
                            try:
                                await self.bot.disconnect()
                            except Exception:
                                pass

                            replacement_task = asyncio.create_task(
                                self._poll_sources(), name="poll_sources"
                            )
                            poll_task = replacement_task

                        elif task is pin_task:
                            replacement_task = asyncio.create_task(
                                self._pin_daily_message(),
                                name="pin_daily_message"
                            )
                            pin_task = replacement_task

                        elif task is timeline_task:
                            replacement_task = asyncio.create_task(
                                self._update_timeline_images(),
                                name="update_timeline_images"
                            )
                            timeline_task = replacement_task

                        elif task is cleanup_task:
                            replacement_task = asyncio.create_task(
                                self._cleanup_target_scheduler(),
                                name="cleanup_target_scheduler"
                            )
                            cleanup_task = replacement_task

                        elif task is watcher_task:
                            replacement_task = asyncio.create_task(
                                self._watch_internet(),
                                name="watch_internet"
                            )
                            watcher_task = replacement_task

                        elif task is diagnostics_task:
                            replacement_task = asyncio.create_task(
                                self._monthly_diagnostics_cleanup_scheduler(),
                                name="monthly_diagnostics_cleanup"
                            )
                            diagnostics_task = replacement_task

                        if replacement_task is None:
                            raise RuntimeError(
                                "Не вдалося визначити скасовану фонову задачу: "
                                f"{task.get_name()}"
                            )

                        tasks = tuple(
                            replacement_task if item is task else item
                            for item in tasks
                        )
                        _status(
                            f"Фонову задачу {task.get_name()} відновлено"
                        )
                        continue
                    except Exception:
                        details = (
                            f"\n[{datetime.now().isoformat(timespec='seconds')}] "
                            f"ПОМИЛКА ФОНОВОЇ ЗАДАЧІ: {task.get_name()}\n"
                            f"Coroutine: {task.get_coro()!r}\n"
                            f"{traceback.format_exc()}\n"
                        )
                        _write_monitor_error(details, append=True)
                        raise
                    raise RuntimeError(
                        f"Фонова задача {task.get_name()} "
                        f"завершилася несподівано"
                    )

        except asyncio.CancelledError:
            details = (
                f"\n[{datetime.now().isoformat(timespec='seconds')}] "
                f"НЕОЧІКУВАНЕ ЗОВНІШНЄ СКАСУВАННЯ run()\n"
                f"Coroutine: {asyncio.current_task().get_coro()!r}\n"
                f"{traceback.format_exc()}\n"
            )
            _write_monitor_error(details, append=True)
            raise

        finally:
            if _stop_event is not None:
                _stop_event.set()

            tasks = [
                task for task in (
                    poll_task, pin_task, timeline_task, cleanup_task,
                    watcher_task, diagnostics_task
                )
                if task is not None
            ]
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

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
            _internet_event = None

    async def stop(self):
        if _stop_event:
            _stop_event.set()
        await self.user.disconnect()
        await self.bot.disconnect()


def start_monitor(api_id, api_hash, bot_token, phone, source_chats=None,
                  target=DEFAULT_TARGET, role=0, backup_delay=10, groups=None, status_callback=None):
    """Blocking entry point; call from a dedicated background thread."""
    monitor = Monitor(api_id, api_hash, bot_token, phone, source_chats,
                     target, role, backup_delay, groups, status_callback)
    asyncio.run(monitor.run())


def telethon_version():
    import telethon
    return telethon.__version__


def stop_monitor():
    """Request shutdown through the monitor's event loop.

    The stop event ends the main loop. The run() finally block then
    disconnects both Telegram clients.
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

    try:
        loop.call_soon_threadsafe(request)
        return True
    except RuntimeError:
        return False
