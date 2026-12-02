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
    "schedule_pin": DATA_DIR / "last_schedule_pinned_message.json",
    "emergency_pin": DATA_DIR / "last_emergency_pinned_message.json",
    "timelines": DATA_DIR / "timeline_messages.json",
    "emergency": DATA_DIR / "emergency_state.json",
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
    return any(phrase in value for phrase in phrases)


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
        "графіки відключень скасовано",
        "графіки відключень скасовані",
    )
    return any(phrase in value for phrase in phrases)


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



def _parse_intervals(value):
    pattern = r"(?<!\d)(\d{1,2})(?::([0-5]\d))?\s*[–—-]\s*(\d{1,2})(?::([0-5]\d))?(?!\d)"
    intervals = []
    for match in re.finditer(pattern, value or ""):
        start = int(match.group(1)) * 60 + int(match.group(2) or 0)
        end = int(match.group(3)) * 60 + int(match.group(4) or 0)
        if 0 <= start < end <= 24 * 60:
            intervals.append((start, end))
    return intervals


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
    current_half_hour = (current // 30) * 30

    if segment_end <= current_half_hour:
        return "#20B2AA"
    if segment_start <= current < segment_end:
        return "#FF9999" if emergency_active else "#8A2BE2"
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
        self.target_entity = None
        self.bot_target_entity = None
        self.processed = _load(FILES["processed"], {})
        self.last_ids = _load(FILES["last_ids"], {})
        self.last_source = _load(FILES["last_source"], {})
        self.last_schedule = _load(FILES["last_schedule"], {})
        self.daily_messages = _load(FILES["daily"], {})
        self.timeline_messages = _load(FILES["timelines"], [])
        self.emergency_active = bool(_load(FILES["emergency"], False))
        self.last_pinned = _load(FILES["last_pinned"], {"id": 0}).get("id", 0)
        self.last_schedule_pin = _load(FILES["schedule_pin"], {"id": 0}).get("id", 0)
        self.emergency_pin = _load(FILES["emergency_pin"], {"id": 0}).get("id", 0)
        self._locks = {}
        self._process_locks = {}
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

    async def _send_timeline_photo(self, caption, schedule, date_value, text_message_id=None):
        image_path = DATA_DIR / f"timeline_{date_value.strftime('%Y%m%d')}.png"
        _render_timeline(date_value.strftime("%d.%m.%Y"), schedule, image_path, self.emergency_active)

        if text_message_id is None:
            text_sent = await self.bot.send_message(
                self.bot_target_entity, caption
            )
            text_message_id = int(text_sent.id)

        photo_sent = await self.bot.send_file(
            self.bot_target_entity,
            str(image_path),
        )
        return int(text_message_id), int(photo_sent.id)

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

    async def _send_timeline_failover(self, source_chat_id, source_message_id, caption, schedule, date_value):
        lock_key = f"{source_chat_id}:{source_message_id}"
        lock = self._locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            if self.role == 1:
                await asyncio.sleep(self.backup_delay)

            existing_id = await self._destination_find(caption)
            if existing_id is not None:
                async for photo in self.bot.iter_messages(
                    self.bot_target_entity, min_id=existing_id, limit=10
                ):
                    if photo.id == existing_id + 1 and photo.photo:
                        return existing_id, int(photo.id)

                return await self._send_timeline_photo(
                    caption, schedule, date_value, existing_id
                )

            return await self._send_timeline_photo(
                caption, schedule, date_value
            )

    async def _send_source_post(self, message, chat_name, text, emergency=False):
        if emergency:
            outgoing = [f"👻КАНАЛ👽 {chat_name}\n\n{text}"]
            sent_ids = await self._send_failover(message.chat_id, message.id, outgoing)
            message_id = sent_ids[0] if sent_ids else None
            if message_id is None:
                message_id = await self._destination_find(outgoing[0])
            return int(message_id) if message_id is not None else None
        else:
            date_value = _date_from_text(text)
            if not date_value:
                _status("Пропуск: у повідомленні не знайдено дату")
                return
            schedule = _extract_group_schedule(text, self.groups)
            if not schedule:
                _status(f"Пропуск: не знайдено розклад груп: {', '.join(self.groups)}")
                return
            if not any(_parse_intervals(value) for value in schedule.values()):
                _status("Пропуск: не знайдено часові інтервали")
                return

            signature = _schedule_signature(schedule)
            # Suppress only an immediately repeated identical schedule.
            if self.last_schedule.get("signature") == signature:
                _status(f"Пропуск: розклад груп {', '.join(self.groups)} повторює попередній")
                return

            weekday = WEEKDAYS_UA[date_value.weekday()]
            short_lines = [
                "🇺🇦НАША ГРУПА🔱",
                f"{weekday}, {date_value.strftime('%d.%m.%Y')}",
            ]
            for group, value in schedule.items():
                parts = [
                    part.strip()
                    for part in re.split(r"[,;\n]+", value)
                    if part.strip()
                ]
                short_lines.append(f"Група {group}:")
                short_lines.extend(
                    f"- {part}{',' if index < len(parts) - 1 else '.'}"
                    for index, part in enumerate(parts)
                )
            caption = "\n".join(short_lines)

            text_message_id, photo_message_id = await self._send_timeline_failover(
                message.chat_id, message.id, caption, schedule, date_value
            )
            message_id = text_message_id

            if message_id is not None:
                self.last_schedule_pin = int(message_id)
                _save(FILES["schedule_pin"], {"id": self.last_schedule_pin})
                day_key = date_value.strftime("%d.%m.%Y")
                self.daily_messages[day_key] = int(message_id)
                _save(FILES["daily"], self.daily_messages)

                record = {
                    "id": int(text_message_id),
                    "text_id": int(text_message_id),
                    "photo_id": int(photo_message_id),
                    "date": day_key,
                    "schedule": schedule,
                }
                self.timeline_messages = [
                    item for item in self.timeline_messages
                    if int(item.get("id", 0)) != int(message_id)
                ]
                self.timeline_messages.append(record)
                _save(FILES["timelines"], self.timeline_messages)

            self.last_schedule = {
                "signature": signature,
                "date": date_value.strftime("%d.%m.%Y"),
            }
            _save(FILES["last_schedule"], self.last_schedule)

        self.last_source[str(message.chat_id)] = text
        _save(FILES["last_source"], self.last_source)

    async def process_message(self, message, chat_name):
        text = message.message or ""
        if not text.strip():
            return
        key = f"{message.chat_id}:{message.id}"
        lock = self._process_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if self.processed.get(key):
                return
            if _is_emergency_cancel(text):
                await self._send_source_post(message, chat_name, text, emergency=True)
                self.emergency_active = False
                _save(FILES["emergency"], self.emergency_active)
                schedule_id = self._latest_schedule_message_id()
                if schedule_id:
                    await self._pin_message(schedule_id)
                self.emergency_pin = 0
                _save(FILES["emergency_pin"], {"id": 0})
                await self._refresh_timeline_images()
            elif _is_emergency(text):
                emergency_id = await self._send_source_post(
                    message, chat_name, text, emergency=True
                )
                self.emergency_active = True
                _save(FILES["emergency"], self.emergency_active)
                if emergency_id:
                    self.emergency_pin = int(emergency_id)
                    _save(FILES["emergency_pin"], {"id": self.emergency_pin})
                    await self._pin_message(self.emergency_pin)
                await self._refresh_timeline_images()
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
                details = traceback.format_exc()
                (DATA_DIR / "monitor_error.log").write_text(
                    details, encoding="utf-8"
                )
                _status(
                    f"Помилка опитування ({type(exc).__name__}): {exc!r}\n"
                    f"{details[-3000:]}"
                )
        await asyncio.sleep(30)


    async def _refresh_timeline_images(self):
        if self._timeline_refresh_lock.locked():
            _status("Оновлення шкал пропущено: попередній цикл ще працює")
            return
        async with self._timeline_refresh_lock:
            await self._refresh_timeline_images_locked()

    async def _refresh_timeline_images_locked(self):
        for record in list(self.timeline_messages):
            if _stop_event.is_set():
                break
            if not record.get("photo_id"):
                continue

            old_photo_id = int(record["photo_id"])
            text_message_id = int(record.get("text_id", record["id"]))
            date_text = str(record["date"])
            schedule = record["schedule"]
            image_path = DATA_DIR / f"timeline_{old_photo_id}.png"

            while not _stop_event.is_set():
                try:
                    _render_timeline(
                        date_text, schedule, image_path, self.emergency_active
                    )
                    await self.bot.edit_message(
                        self.bot_target_entity,
                        old_photo_id,
                        file=str(image_path),
                    )
                    _status(
                        f"Шкалу {text_message_id}: оновлено фото {old_photo_id}"
                    )
                    break
                except Exception as exc:
                    if type(exc).__name__ != "MessageIdInvalidError":
                        _status(
                            f"Помилка оновлення шкали {text_message_id}: "
                            f"{type(exc).__name__}: {exc}. Повтор через 10 секунд"
                        )
                        await asyncio.sleep(10)
                        continue

                    _status(
                        f"Шкалу {text_message_id}: старе фото недійсне, "
                        "створюю заміну"
                    )

                    new_photo_id = None
                    while not _stop_event.is_set() and new_photo_id is None:
                        try:
                            photo_sent = await self.bot.send_file(
                                self.bot_target_entity,
                                str(image_path),
                            )
                            new_photo_id = int(photo_sent.id)
                            _status(
                                f"Нове фото шкали надіслано: {new_photo_id}. "
                                f"Видаляю старе фото {old_photo_id}"
                            )
                        except Exception as send_exc:
                            _status(
                                f"Не вдалося надіслати нове фото: "
                                f"{type(send_exc).__name__}: {send_exc}. "
                                "Повтор через 10 секунд"
                            )
                            await asyncio.sleep(10)

                    deleted = False
                    while not _stop_event.is_set() and not deleted:
                        try:
                            await self.bot.delete_messages(
                                self.bot_target_entity,
                                old_photo_id,
                            )
                            old_message = await self.bot.get_messages(
                                self.bot_target_entity,
                                ids=old_photo_id,
                            )
                            if not old_message or not getattr(
                                old_message, "photo", None
                            ):
                                deleted = True
                                break

                            _status(
                                f"Старе фото {old_photo_id} ще є в каналі. "
                                "Повторне видалення через 10 секунд"
                            )
                        except Exception as delete_exc:
                            _status(
                                f"Не вдалося видалити старе фото {old_photo_id}: "
                                f"{type(delete_exc).__name__}: {delete_exc}. "
                                "Повтор через 10 секунд"
                            )
                        await asyncio.sleep(10)

                    if deleted:
                        record["photo_id"] = new_photo_id
                        _save(FILES["timelines"], self.timeline_messages)
                        _status(
                            f"Шкалу {text_message_id}: старе фото "
                            f"{old_photo_id} видалено, нове фото "
                            f"{new_photo_id} збережено"
                        )
                    break

    async def _update_timeline_images(self):
        while not _stop_event.is_set():
            now = datetime.now().timestamp()
            delay = (-now) % 1800
            if delay:
                await asyncio.sleep(delay)
            if _stop_event.is_set():
                break
            await self._refresh_timeline_images()

    def _latest_schedule_message_id(self):
        records = []
        if self.last_schedule_pin:
            records.append((datetime.min, int(self.last_schedule_pin)))
        for record in self.timeline_messages:
            try:
                date_value = datetime.strptime(str(record["date"]), "%d.%m.%Y")
                message_id = int(record.get("text_id", record["id"]))
                records.append((date_value, message_id))
            except (KeyError, TypeError, ValueError):
                continue
        today = datetime.now().strftime("%d.%m.%Y")
        if self.daily_messages.get(today):
            records.append((datetime.now(), int(self.daily_messages[today])))
        return max(records, key=lambda item: item[1])[1] if records else None

    async def _pin_message(self, message_id):
        message_id = int(message_id)
        if message_id == int(self.last_pinned or 0):
            return
        await self.bot.pin_message(
            self.bot_target_entity, message_id, notify=False
        )
        previous = int(self.last_pinned or 0)
        self.last_pinned = message_id
        _save(FILES["last_pinned"], {"id": message_id})
        if previous and previous != message_id:
            try:
                await self.bot.unpin_message(self.bot_target_entity, previous)
            except Exception:
                pass

    async def _pin_daily_message(self):
        while not _stop_event.is_set():
            try:
                today = datetime.now().strftime("%d.%m.%Y")
                message_id = self.daily_messages.get(today)
                if (
                    not self.emergency_active
                    and message_id
                    and int(message_id) != int(self.last_pinned or 0)
                ):
                    await self._pin_message(message_id)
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
        timeline_task = None
        try:
            _status('Діагностика: підключаю Telegram-акаунт')
            await self.user.connect()
            _status('Діагностика: Telegram-акаунт підключено')
            if not await self.user.is_user_authorized():
                raise RuntimeError("Telegram-акаунт не авторизований. Спочатку заверши вхід у застосунку.")
            _status('Діагностика: запускаю Telegram-бота')
            await self.bot.start(bot_token=self.bot_token)
            self.bot_id = int((await self.bot.get_me()).id)
            _status(f'Діагностика: Telegram-бот запущено · ID: {self.bot_id}')
            _status('Діагностика: шукаю цільовий канал')
            self.target_entity = await self.user.get_entity(self.target)
            self.bot_target_entity = await self.bot.get_entity(self.target)
            if self.emergency_active and self.emergency_pin:
                await self._pin_message(self.emergency_pin)
            _status('Діагностика: цільовий канал знайдено')
            _status('Діагностика: перевіряю збережені фото шкал')
            for record in list(self.timeline_messages)[-30:]:
                try:
                    text_id = int(record.get("text_id", record.get("id", 0)))
                    photo_id = int(record.get("photo_id", 0))
                    text_msg = await self.bot.get_messages(
                        self.bot_target_entity, ids=text_id
                    ) if text_id else None
                    photo_msg = await self.bot.get_messages(
                        self.bot_target_entity, ids=photo_id
                    ) if photo_id else None
                    text_ok = bool(text_msg and text_msg.message)
                    photo_ok = bool(photo_msg and getattr(photo_msg, "photo", None))
                    sender = getattr(photo_msg, "sender_id", None) if photo_msg else None
                    _status(
                        f"Перевірка шкали: текст {text_id} "
                        f"{'OK' if text_ok else 'НЕ ЗНАЙДЕНО'}; "
                        f"фото {photo_id} "
                        f"{'OK' if photo_ok else 'НЕ ЗНАЙДЕНО'}; автор={sender}"
                    )
                except Exception as exc:
                    _status(
                        f"Перевірка шкали {record.get('id')}: "
                        f"{type(exc).__name__}: {exc}"
                    )
            _status('Діагностика: перевірку фото завершено')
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
            timeline_task = asyncio.create_task(self._update_timeline_images())
            _status("Моніторинг працює")
            await self.user.run_until_disconnected()
        finally:
            if _stop_event is not None:
                _stop_event.set()
            tasks = [task for task in (poll_task, pin_task, timeline_task) if task is not None]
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
                  target=DEFAULT_TARGET, role=0, backup_delay=10, groups=None, status_callback=None):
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
