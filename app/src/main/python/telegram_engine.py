"""Telegram runtime for Nashe Svitlo Monitor.

Telethon is embedded in the Android APK through Chaquopy. The next integration
step connects this runtime to the app's credential/login screens and ports the
user's existing message filters and formatting without changing their logic.
"""

import asyncio
import os
from pathlib import Path
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

HOME = Path(os.environ.get("HOME", "."))
SESSION_DIR = HOME / "telegram_sessions"
SESSION_DIR.mkdir(parents=True, exist_ok=True)


def monitor_error_log():
    """Return the latest monitor traceback for the diagnostics clipboard."""
    error_file = HOME / "monitor_data" / "monitor_error.log"
    try:
        return error_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except Exception as exc:
        return f"Не вдалося прочитати monitor_error.log: {exc}"


def monitor_storage_diagnostics():
    """Read-only diagnostics for timeline storage and backups."""
    import json

    data_dir = HOME / "monitor_data"
    lines = [
        f"HOME: {HOME}",
        f"DATA_DIR: {data_dir}",
        f"DATA_DIR існує: {data_dir.exists()}",
    ]

    files = sorted(
        (item for item in data_dir.iterdir() if item.is_file()),
        key=lambda item: item.name
    ) if data_dir.exists() else []

    lines.append(f"Усього файлів у monitor_data: {len(files)}")
    for path in files[:100]:
        stat = path.stat()
        lines.append(f"ФАЙЛ: {path.name} | {stat.st_size} байт")

    timeline_images = [
        path for path in files
        if path.name.lower().startswith("timeline_")
        and path.suffix.lower() == ".png"
    ]
    lines.append(f"Локальних PNG шкал: {len(timeline_images)}")
    for path in timeline_images:
        lines.append(f"PNG шкали: {path.name} | {path.stat().st_size} байт")

    timeline_file = data_dir / "timeline_messages.json"
    try:
        records = json.loads(timeline_file.read_text(encoding="utf-8"))
        lines.append(f"Записів шкал у timeline_messages.json: {len(records)}")
        for record in records[-15:]:
            lines.append(
                f"Шкала: дата={record.get('date')} | "
                f"text_id={record.get('text_id', record.get('id'))} | "
                f"photo_id={record.get('photo_id')} | "
                f"розклад={record.get('schedule')}"
            )
    except Exception as exc:
        lines.append(f"Помилка читання timeline_messages.json: {exc}")

    for filename in (
        "processed_messages.json",
        "last_original_id.json",
        "last_group_schedule.json",
    ):
        json_path = data_dir / filename
        lines.append(f"\n===== ВМІСТ {filename} =====")
        try:
            value = json.loads(json_path.read_text(encoding="utf-8"))
            lines.append(json.dumps(value, ensure_ascii=False, indent=2))
        except Exception as exc:
            lines.append(f"Не вдалося прочитати: {exc}")

    return "\n".join(lines)


_login_hash = None
LOGIN_HASH_FILE = SESSION_DIR / "login_code_hash.json"

def _save_login_hash(value):
    import json
    LOGIN_HASH_FILE.write_text(json.dumps({"phone_code_hash": value}), encoding="utf-8")

def _load_login_hash():
    import json
    try:
        return json.loads(LOGIN_HASH_FILE.read_text(encoding="utf-8")).get("phone_code_hash")
    except Exception:
        return None


def telethon_version():
    import telethon
    return telethon.__version__


def request_login_code(api_id: int, api_hash: str, phone: str):
    """Send Telegram login code. Returns a small status dictionary."""
    global _login_hash

    async def run():
        global _login_hash
        client = TelegramClient(str(SESSION_DIR / "user_session"), int(api_id), api_hash)
        await client.connect()
        try:
            sent = await client.send_code_request(phone)
            _login_hash = sent.phone_code_hash
            _save_login_hash(_login_hash)
            return {"status": "CODE_SENT", "delivery": getattr(sent, "type", None).__class__.__name__}
        finally:
            await client.disconnect()

    return asyncio.run(run())


def finish_login(api_id: int, api_hash: str, phone: str, code: str = "", password: str = ""):
    """Complete login; returns PASSWORD_REQUIRED when Telegram asks for 2FA."""
    async def run():
        client = TelegramClient(str(SESSION_DIR / "user_session"), int(api_id), api_hash)
        await client.connect()
        try:
            if password:
                await client.sign_in(password=password)
            else:
                login_hash = _login_hash or _load_login_hash()
                if not login_hash:
                    return {"status": "ERROR", "message": "Спочатку запроси код входу"}
                try:
                    await client.sign_in(phone=phone, code=code, phone_code_hash=login_hash)
                except SessionPasswordNeededError:
                    return {"status": "PASSWORD_REQUIRED"}
            LOGIN_HASH_FILE.unlink(missing_ok=True)
            return {"status": "AUTHORIZED", "me": (await client.get_me()).id}
        finally:
            await client.disconnect()

    return asyncio.run(run())


def session_authorized(api_id: int, api_hash: str):
    async def run():
        client = TelegramClient(str(SESSION_DIR / "user_session"), int(api_id), api_hash)
        await client.connect()
        try:
            return bool(await client.is_user_authorized())
        finally:
            await client.disconnect()
    return asyncio.run(run())



def update_internet_status(available: bool):
    """Forward Android network state to the monitor core."""
    from monitor_core import update_internet_status as update
    return update(available)

def start_monitor(api_id: int, api_hash: str, bot_token: str, phone: str,
                  source_chats=None, target: str = "https://t.me/nashe_svitlo",
                  role: int = 0, backup_delay: int = 10, groups=None):
    """Run the full monitor. Invoke from a dedicated Android background thread."""
    from monitor_core import start_monitor as run_monitor
    return run_monitor(api_id, api_hash, bot_token, phone, source_chats,
                       target, role, backup_delay, groups)


def stop_monitor():
    """Request a clean stop of the monitor running in another thread."""
    from monitor_core import stop_monitor as request_stop
    return request_stop()
