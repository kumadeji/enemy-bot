import discord
import os
import sys
import time
import signal
import atexit
import socket
import random

# На Windows, если stdout/stderr перенаправлены в файл (а не в реальную консоль),
# Python выбирает кодировку по системной ANSI-кодовой странице (часто cp1251),
# которая физически не может отобразить эмодзи (✅, ❌, 🔴 и т.д.) — это вызывает
# необработанный UnicodeEncodeError и падение процесса ещё ДО подключения к Discord.
# Принудительно переключаем оба потока на UTF-8 в самом начале, до первого print().
if sys.platform == 'win32':
    try:
        # line_buffering=True — построчный сброс буфера вместо блочного
        # (~8 КБ). Без этого при перенаправлении вывода в файл (>> в .bat)
        # print() может физически не долетать до диска долгое время —
        # особенно критично при os._exit(), который не флашит буферы вообще.
        sys.stdout.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
        sys.stderr.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
    except Exception:
        pass


import logging
from logging.handlers import RotatingFileHandler
import threading as _threading_early
from collections import deque as _deque_early

# ============== ПЕРЕСЫЛКА ЛОГОВ БОТА В СПЕЦИАЛЬНУЮ ВЕТКУ DISCORD ==============
# Все print()-сообщения бота (✅/❌/⚠️ и т.д.) и системные логи discord.py
# (подключения/переподключения к gateway, rate limit, необработанные ошибки
# во view/modal) дублируются в специальную ветку — LOG_THREAD_ID. Публикация
# идёт пачками раз в 15 секунд, чтобы не спамить и не упираться в rate limit.

LOG_FORWARD_LEVEL = logging.INFO  # при желании поднять до logging.WARNING, если шумно
# Ветка логов определяется по сохранённому якорному сообщению.

# ============== FILE LOGGING ==============

_LOG_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "logs"
)

os.makedirs(_LOG_DIR, exist_ok=True)

_LOG_FILE = os.path.join(_LOG_DIR, "enemy-bot.log")

_LOG_FORMATTER = logging.Formatter(
    "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    "%Y-%m-%d %H:%M:%S"
)

# Файловый handler для обычного logging / discord.py.
_file_handler = RotatingFileHandler(
    _LOG_FILE,
    maxBytes=10 * 1024 * 1024,
    backupCount=7,
    encoding="utf-8"
)

_file_handler.setLevel(logging.INFO)
_file_handler.setFormatter(_LOG_FORMATTER)
_file_handler.name = "enemy_bot_file"

_root_logger = logging.getLogger()
_root_logger.setLevel(logging.INFO)

if not any(
    getattr(handler, "name", None) == "enemy_bot_file"
    for handler in _root_logger.handlers
):
    _root_logger.addHandler(_file_handler)


# Отдельный logger для перехваченных print().
# propagate=False нужен, чтобы print не записывался в файл дважды.
_print_logger = logging.getLogger("enemy_bot.print")
_print_logger.setLevel(logging.INFO)
_print_logger.propagate = False

if not any(
    handler is _file_handler
    for handler in _print_logger.handlers
):
    _print_logger.addHandler(_file_handler)

_original_print = print  # сохраняем оригинальный print ДО подмены

# ============== SYSTEMD WATCHDOG ==============

# INVOCATION_ID устанавливается systemd для ЛЮБОГО управляемого юнита
# (не только с Type=notify) — надёжный признак "процесс запущен systemd".
RUNNING_UNDER_SYSTEMD = bool(os.environ.get('INVOCATION_ID'))

_systemd_watchdog_task = None

_discord_connection_watchdog_task = None
_discord_disconnected_at = None

DISCORD_CONNECTION_CHECK_INTERVAL = 30
DISCORD_CONNECTION_TIMEOUT = 5 * 60


def _systemd_notify(message: str) -> bool:
    """
    Отправляет уведомление systemd через NOTIFY_SOCKET.
    Ничего не делает, если бот запущен не под systemd.
    """
    notify_socket = os.environ.get("NOTIFY_SOCKET")

    if not notify_socket:
        return False

    address = notify_socket

    # systemd использует @ для abstract UNIX socket.
    if address.startswith("@"):
        address = "\0" + address[1:]

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(message.encode("utf-8"), address)
        return True
    except OSError:
        return False


async def _systemd_watchdog_loop():
    """
    Heartbeat для systemd.

    WATCHDOG_USEC приходит от systemd автоматически.
    Отправляем heartbeat примерно раз в половину WatchdogSec.
    Если event loop зависнет, этот coroutine тоже перестанет выполняться,
    heartbeat прекратится, и systemd перезапустит сервис.
    """
    watchdog_usec_raw = os.environ.get("WATCHDOG_USEC", "0")

    try:
        watchdog_usec = int(watchdog_usec_raw)
    except ValueError:
        watchdog_usec = 0

    if watchdog_usec <= 0:
        return

    interval = max(5.0, watchdog_usec / 2_000_000.0)

    _systemd_notify(
        "READY=1\n"
        "STATUS=Enemy bot is fully initialized and watchdog is active."
    )

    while True:
        await asyncio.sleep(interval)

        _systemd_notify(
            "WATCHDOG=1\n"
            "STATUS=Enemy bot event loop is alive."
        )

async def _discord_connection_watchdog_loop():
    """
    Следит именно за длительной потерей Discord Gateway.

    Кратковременный DNS/сетевой сбой не вызывает restart:
    discord.py получает возможность самостоятельно восстановить соединение.

    Если после полного запуска бота соединение отсутствует непрерывно
    5 минут, процесс завершается через SIGTERM, после чего systemd
    выполняет Restart=on-failure.
    """
    logger = logging.getLogger("enemy_bot.discord_watchdog")

    while True:
        await asyncio.sleep(DISCORD_CONNECTION_CHECK_INTERVAL)

        if client.is_closed():
            return

        if not _bot_fully_initialized:
            continue

        if _discord_disconnected_at is None:
            continue

        disconnected_for = time.monotonic() - _discord_disconnected_at

        if disconnected_for < DISCORD_CONNECTION_TIMEOUT:
            continue

        logger.error(
            "Discord Gateway отсутствует уже %.0f секунд. "
            "Перезапускаю процесс через systemd.",
            disconnected_for
        )

        _systemd_notify(
            "STATUS=Discord Gateway unavailable for 5 minutes; restarting."
        )

        os.kill(os.getpid(), signal.SIGTERM)
        return

_log_forward_buffer = _deque_early(maxlen=2000)
_log_forward_lock = _threading_early.Lock()


def _enqueue_log_line(line: str):
    with _log_forward_lock:
        _log_forward_buffer.append(line)


def print(*args, **kwargs):
    """Подменённый print(): обычный вывод + Discord log buffer + file log."""
    sep = kwargs.get('sep', ' ')

    try:
        line = sep.join(str(a) for a in args)
    except Exception:
        line = "<failed to format print arguments>"

    try:
        _enqueue_log_line(line)
    except Exception:
        pass

    try:
        _print_logger.info(line)
    except Exception:
        pass

    _original_print(*args, **kwargs)


_FLUSHING_LOG_BUFFER = False  # анти-реентрантный флаг: не форвардить логи, порождённые самой отправкой логов


# Строки, которые повторяются при КАЖДОМ запуске/переподключении и не несут
# полезной информации для мониторинга — подавляем их на уровне фильтра логов.
_NOISY_LOG_SUBSTRINGS = (
    'pynacl is not installed',          # голосовая связь боту не нужна вообще
    'davey is not installed',           # то же самое (альтернативная voice-библиотека)
    'logging in using static token',    # ожидаемый штатный шаг при каждом старте
    'has connected to gateway',         # дублирует наш собственный лог о готовности бота
    'has successfully resumed session', # очередной мусор
)

class _NoSelfLoopLogFilter(logging.Filter):
    """Защита форвардера от зацикливания на самом себе + подавление
    технического шума."""
    def filter(self, record: logging.LogRecord) -> bool:
        message_lower = record.getMessage().lower()

        # APScheduler пишет INFO о каждом запуске и завершении job.
        # Это штатная работа, в Discord-логах такой спам не нужен.
        # WARNING/ERROR/CRITICAL при этом остаются видимыми.
        if record.name.startswith("apscheduler") and record.levelno < logging.WARNING:
            return False

        if any(noisy in message_lower for noisy in _NOISY_LOG_SUBSTRINGS):
            return False

        if record.name == 'discord.http' and 'rate limited' in message_lower:
            return False

        if _FLUSHING_LOG_BUFFER and record.name.startswith('discord') and record.levelno < logging.WARNING:
            return False

        return True

class _DiscordLogHandler(logging.Handler):
    """Перехватывает системные логи discord.py и apscheduler (подключения,
    rate limit, необработанные ошибки во view/modal, падения фоновых задач),
    которые НЕ идут через наш print()."""
    def emit(self, record):
        try:
            # Трейсбеки штатных попыток переподключения сворачиваем в одну строку
            # (в файловом логе они остаются полностью). Остальные ошибки
            # discord.client, в том числе исключения в обработчиках событий,
            # идут с полным трейсбеком.
            if record.exc_info and record.name == 'discord.client' and 'Attempting a reconnect' in record.getMessage():
                short = copy.copy(record)
                short.msg = f"{record.getMessage()} — {record.exc_info[0].__name__}: {record.exc_info[1]}"
                short.args = ()
                short.exc_info = None
                short.exc_text = None
                _enqueue_log_line(self.format(short))
            else:
                _enqueue_log_line(self.format(record))
        except Exception:
            pass


def _setup_discord_log_forwarding():
    handler = _DiscordLogHandler()
    handler.setLevel(LOG_FORWARD_LEVEL)
    handler.addFilter(_NoSelfLoopLogFilter())
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    _msk_tz = _tz(_td(hours=3))  # Москва: UTC+3 без перехода на летнее время
    _fmt = logging.Formatter(
        '[%(asctime)s] [%(levelname)-8s] %(name)s: %(message)s', datefmt='%Y-%m-%d %H:%M:%S'
    )
    _fmt.converter = lambda ts: _dt.fromtimestamp(ts, _msk_tz).timetuple()
    handler.setFormatter(_fmt)
    # 'discord' — подключения, rate limit, ошибки во View/Modal.
    # 'apscheduler' — ВАЖНО: без этой строки падения фоновых задач
    # (check_event_reminders, check_event_completion, post_weekly_events и т.д.)
    # были НЕВИДИМЫ в Discord-логах — они уходят в отдельный логгер,
    # на который handler раньше не был подписан.
    logging.getLogger('discord').addHandler(handler)
    logging.getLogger('apscheduler').addHandler(handler)


_setup_discord_log_forwarding()


_log_forward_thread_cache = None


def _requeue_unsent_log_text(full_text: str, sent_chars: int):
    """Возвращает неотправленный хвост текста обратно в буфер логов.
    Раньше это работало ТОЛЬКО для случая 'ветка ещё не создана' — при
    любой другой ошибке (rate limit, сеть, удалённая ветка) неотправленные
    строки терялись безвозвратно. Теперь — при ЛЮБОЙ ошибке."""
    unsent = full_text[sent_chars:]
    if not unsent:
        return
    with _log_forward_lock:
        _log_forward_buffer.appendleft(unsent)


async def flush_log_buffer_to_discord():
    """Отправляет накопленные логи небольшими последовательными пачками.

    Защищено async-lock от одновременного вызова scheduler/on_ready.
    За один запуск отправляется не более трёх сообщений; остаток возвращается
    в начало буфера и будет обработан следующим запуском. Это не позволяет
    большому буферу удерживать задачу дольше интервала APScheduler.
    """
    global _log_forward_thread_cache, _FLUSHING_LOG_BUFFER

    async with _log_forward_async_lock:
        with _log_forward_lock:
            if not _log_forward_buffer:
                return
            lines = list(_log_forward_buffer)
            _log_forward_buffer.clear()

        if not lines:
            return

        _FLUSHING_LOG_BUFFER = True
        full_text = "\n".join(lines)
        chunk_size = 1900  # запас до лимита Discord в 2000 символов
        max_chunks_per_flush = 3
        sent_chars = 0

        try:
            if _log_forward_thread_cache is None:
                thread_id = await get_logging_thread_id()
                if not thread_id:
                    with _log_forward_lock:
                        for line in reversed(lines):
                            _log_forward_buffer.appendleft(line)
                    return
                _log_forward_thread_cache = await client.fetch_channel(thread_id)

            thread = _log_forward_thread_cache
            for chunk_index, i in enumerate(range(0, len(full_text), chunk_size)):
                if chunk_index >= max_chunks_per_flush:
                    break
                chunk = full_text[i:i + chunk_size]
                await thread.send(f"```\n{chunk}\n```")
                sent_chars = i + len(chunk)
                if sent_chars < len(full_text):
                    await asyncio.sleep(0.5)

            # Остаток не теряем: он будет отправлен следующим циклом.
            if sent_chars < len(full_text):
                _requeue_unsent_log_text(full_text, sent_chars)

        except (discord.NotFound, discord.Forbidden) as e:
            # Ветка удалена/недоступна — сбрасываем кэш, чтобы она была найдена заново.
            _log_forward_thread_cache = None
            _original_print(f"⚠️ Ветка логирования недоступна ({e}), кэш сброшен — будет переискана.")
            _requeue_unsent_log_text(full_text, sent_chars)
        except Exception as e:
            _original_print(f"⚠️ Не удалось отправить логи в Discord-ветку: {e}")
            _requeue_unsent_log_text(full_text, sent_chars)
        finally:
            _FLUSHING_LOG_BUFFER = False


import gspread
import re
import json
import uuid
import copy
import threading
import subprocess
import hashlib
from datetime import datetime, timedelta
from collections import deque
import pytz
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import asyncio
# Не допускаем одновременную отправку логов из scheduler и on_ready.
_log_forward_async_lock = asyncio.Lock()
from concurrent.futures import ThreadPoolExecutor
import firebase_admin
from firebase_admin import credentials as firebase_credentials, firestore
from google.api_core import exceptions as google_exceptions
from google.cloud.firestore_v1.base_query import FieldFilter


def _disable_windows_quick_edit_mode():
    """На Windows клик мышью в окне консоли включает режим 'выделения текста'
    (QuickEdit Mode), который на уровне ОС ставит на паузу ЛЮБОЙ вызов
    чтения/записи консоли (ReadConsole/WriteConsole) — а это блокирует
    ВЕСЬ процесс целиком, включая event loop бота и все потоки executor'а,
    пока пользователь не нажмёт Esc/Enter. Именно это вызывает многочасовые
    'зависания' бота (heartbeat blocked -> разрыв gateway-сессии Discord).
    Отключаем QuickEdit Mode программно, чтобы клики по консоли были безопасны."""
    if os.name != 'nt':
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        STD_INPUT_HANDLE = -10
        ENABLE_QUICK_EDIT_MODE = 0x0040
        ENABLE_EXTENDED_FLAGS = 0x0080

        h_stdin = kernel32.GetStdHandle(STD_INPUT_HANDLE)
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(h_stdin, ctypes.byref(mode)):
            return
        new_mode = (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS
        kernel32.SetConsoleMode(h_stdin, new_mode)
        print("🖱️ Windows QuickEdit Mode отключён (защита от зависания при клике в консоль)")
    except Exception as e:
        print(f"⚠️ Не удалось отключить QuickEdit Mode: {e}")


_disable_windows_quick_edit_mode()

# Глобальный executor для синхронных операций (gspread использует requests)
EXECUTOR = ThreadPoolExecutor(max_workers=5)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ============== МОДУЛЬНОСТЬ ХРАНИЛИЩА ДАННЫХ (Firebase / локальный JSON) ==============
# Переключатель режима хранения СОБСТВЕННЫХ данных бота (мероприятия, отпуска,
# явка, еженедельные мероприятия, временные голосовые комнаты, метки планировщика).
#
#   'firebase' (по умолчанию) — читаем и пишем в Firebase. При КАЖДОЙ записи
#                                параллельно обновляется зеркальная резервная
#                                копия в локальных JSON-файлах — на случай,
#                                если Firebase станет недоступен и придётся
#                                аварийно переключиться на них.
#   'json'                    — работаем ИСКЛЮЧИТЕЛЬНО с локальными JSON-файлами,
#                                подключение к Firebase для этих данных вообще
#                                не устанавливается.
#
# ВАЖНО: переключатель касается только данных, которые генерирует сам бот.
# Список бойцов клана (rosterPublic), очередь на командование (queue/state),
# учёт отыгрышей (profiles/gameStats) и публикация новых анкет/уведомлений/
# changeLog — это данные САЙТА клана, которые физически существуют только
# в Firebase; при DATA_BACKEND='json' эти функции автоматически и безопасно
# отключаются (без падений бота), так как эквивалента в JSON для них нет.
#
# Переключить можно прямо здесь (задать 'json') либо переменной окружения:
#   set DATA_BACKEND=json      (Windows)
#   export DATA_BACKEND=json  (Linux)
DATA_BACKEND = os.environ.get('DATA_BACKEND', 'firebase').strip().lower()
if DATA_BACKEND not in ('firebase', 'json'):
    print(f"⚠️ Некорректное значение DATA_BACKEND='{DATA_BACKEND}', использую 'firebase' по умолчанию.")
    DATA_BACKEND = 'firebase'
USE_FIREBASE_BACKEND = (DATA_BACKEND == 'firebase')
print(f"🗄️ Режим хранения данных бота: {DATA_BACKEND.upper()}")

# ============== ЗАЩИТА ОТ ДВОЙНОГО ЗАПУСКА ==============

LOCK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.bot.lock')

_lock_file_handle = None  # держим открытым на весь срок жизни процесса


def _release_instance_lock():
    """Освобождает lock-файл. Вынесена на уровень модуля (не вложена в
    acquire_single_instance_lock), чтобы её можно было вызвать вручную —
    например, при принудительном перезапуске через админ-панель."""
    global _lock_file_handle
    try:
        if _lock_file_handle and not _lock_file_handle.closed:
            if os.name == 'nt':
                import msvcrt
                try:
                    _lock_file_handle.seek(0)
                    msvcrt.locking(_lock_file_handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl
                fcntl.flock(_lock_file_handle.fileno(), fcntl.LOCK_UN)
            _lock_file_handle.close()
        if os.path.exists(LOCK_FILE):
            os.remove(LOCK_FILE)
    except Exception as e:
        print(f"Ошибка при удалении lock-файла: {e}")


def acquire_single_instance_lock():
    """OS-level эксклюзивная блокировка файла."""
    global _lock_file_handle
    _lock_file_handle = open(LOCK_FILE, 'a+')
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(_lock_file_handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(_lock_file_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(f"❌ Бот уже запущен (файл блокировки '{LOCK_FILE}' занят другим процессом). Останавливаю этот процесс.")
        sys.exit(1)

    _lock_file_handle.seek(0)
    _lock_file_handle.truncate()
    _lock_file_handle.write(str(os.getpid()))
    _lock_file_handle.flush()

    atexit.register(_release_instance_lock)

    def _signal_handler(signum, frame):
        print(f"Получен сигнал {signum}, завершаю работу...")
        _release_instance_lock()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)


acquire_single_instance_lock()


# ============== УТИЛИТА ДЛЯ ЗАМЕНЫ ПРОБЕЛОВ ПОСЛЕ ЭМОДЗИ ==============

_ES_REPLACEMENTS = {
	'ℹ️': 'ℹ️ㅤ',
	'⏭️': '⏭️ㅤ',
	'⏰': '⏰ㅤ',
	'⏳': '⏳ㅤ',
	'⏸': '⏸ㅤ',
	'⏹': '⏹ㅤ',
	'♻️': '♻️ㅤ',
	'⚙️': '⚙️ㅤ',
	'✅': '✅ㅤ',
	'✏️': '✏️ㅤ',
	'❌': '❌ㅤ',
	'➕': '➕ㅤ',
	'➡️': '➡️ㅤ',
	'⭐': '⭐ㅤ',
	'🌙': '🌙ㅤ',
	'🎖️': '🎖️ㅤ',
	'🎮': '🎮ㅤ',
	'🎯': '🎯ㅤ',
	'🏆': '🏆ㅤ',
	'🏕️': '🏕️ㅤ',
	'🏖️': '🏖️ㅤ',
	'👉': '👉ㅤ',
	'👋': '👋ㅤ',
	'👤': '👤ㅤ',
	'👥': '👥ㅤ',
	'💡': '💡ㅤ',
	'💬': '💬ㅤ',
	'📅': '📅ㅤ',
	'📊': '📊ㅤ',
	'📌': '📌ㅤ',
	'📍': '📍ㅤ',
	'📖': '📖ㅤ',
	'📝': '📝ㅤ',
	'📞': '📞ㅤ',
	'📣': '📣ㅤ',
	'📤': '📤ㅤ',
	'📦': '📦ㅤ',
	'📨': '📨ㅤ',
	'📭': '📭ㅤ',
	'🔁': '🔁ㅤ',
	'🔄': '🔄ㅤ',
	'🔒': '🔒ㅤ',
	'🔧': '🔧ㅤ',
	'🔴': '🔴ㅤ',
	'🔵': '🔵ㅤ',
	'🖱️': '🖱️ㅤ',
	'🗑️': '🗑️ㅤ',
	'🚀': '🚀ㅤ',
	'🚩': '🚩ㅤ',
	'🚪': '🚪ㅤ',
	'🚫': '🚫ㅤ',
	'🛟': '🛟ㅤ',
	'🛠️': '🛠️ㅤ',
	'🟡': '🟡ㅤ',
	'🧌': '🧌ㅤ',
	'🧟': '🧟ㅤ',
	'🧩': '🧩ㅤ',
	'🧪': '🧪ㅤ',
	'🧹': '🧹ㅤ',
	'🪖': '🪖ㅤ',
    '⏮️': '⏮️ㅤ',
    '▶': '▶ㅤ',
    '⚠️': '⚠️ㅤ',
    '⚡': '⚡ㅤ',
    '⛔': '⛔ㅤ',
    '❓': '❓ㅤ',
    '⬅️': '⬅️ㅤ',
    '🍻': '🍻ㅤ',
    '🎉': '🎉ㅤ',
    '🏁': '🏁ㅤ',
    '💥': '💥ㅤ',
    '📅': '📅ㅤ',
    '📋': '📋ㅤ',
    '📢': '📢ㅤ',
    '📣': '📣ㅤ',
    '🔍': '🔍ㅤ',
    '🔔': '🔔ㅤ',
    '🕹️': '🕹️ㅤ',
    '🖼️': '🖼️ㅤ',
    '🗄️': '🗄ㅤ',
    '🛠️': '🛠️ㅤ',
}
# Один скомпилированный regex вместо последовательных str.replace()
# на каждый вызов es(); длинные emoji-последовательности сортируются первыми.
_ES_PATTERN = re.compile('|'.join(re.escape(k) for k in sorted(_ES_REPLACEMENTS, key=len, reverse=True)))

def es(text):
    """Заменяет обычный пробел после эмодзи на символ ㅤ (U+3164)"""
    if not isinstance(text, str):
        return text
    return _ES_PATTERN.sub(lambda m: _ES_REPLACEMENTS[m.group(0)], text)


# ============== НАСТРОЙКИ ==============

THREAD_ID = 1530860224724996237
PREFIX = '!s '

ADMIN_USER_IDS = [
    316641571284058113,
    766919669838905364,
    115475534544109573,
    895734676864507955
]

GOOGLE_CREDENTIALS_FILE = os.path.join(BASE_DIR, 'credentials.json')
SPREADSHEET_URL = 'https://docs.google.com/spreadsheets/d/1QGc-SRkWnFCaSx56_46UJPRK0XOe33KPou7yJznbQBM'

MSK = pytz.timezone('Europe/Moscow')

NICKNAME_COLUMN = 'Discord клана (с клантегом)'
JOIN_DATE_COLUMN = 'Дата вступления в клан'
SHEET_NAME = 'Основная таблица'

COLUMNS_TO_CHECK = [
    'Discord клана (с клантегом)', 'Discord ECHO (с клантегом)',
    'Discord AS VDV (с клантегом)', 'Discord Triad Tactics (с клантегом)',
    'Discord Tactical Shift (с клантегом)',
    'Steam (с клантегом)', 'Steam (в друзьях у BURBON?)',
    'Сайт клана (без клантега)', 'Сайт ECHO (без клантега)',
    'Сайт AS VDV (без клантега)', 'Сайт Triad Tactics (без клантега)'
]

EXPECTED_INTRO_MAX_LEN = 700

# ============== МОДУЛЬНОЕ УПРАВЛЕНИЕ ПРОВЕРКОЙ ЧЛЕНСТВА ==============

# Автоматический запуск проверки регистраций каждую субботу в 12:00 МСК.
# False отключает только плановый запуск; ручные проверки остаются доступны.
AUTOMATIC_SPREADSHEET_CHECK_ENABLED = False

# Учитывать ли отпуска при ЛЮБОМ запуске проверки регистраций
# (автоматическом, через кнопку админ-панели или команду !check).
# True  — бойцы, находящиеся в отпуске, исключаются из проверки.
# False — отпускной статус не проверяется, проверяются все бойцы из таблицы.
SPREADSHEET_CHECK_VACATION_FILTER_ENABLED = False

# ============== НОВЫЕ НАСТРОЙКИ ==============

EVENTS_CHANNEL_ID = 1311705378140196926
VACATION_CHANNEL_ID = 1284905224099598407
ADMIN_CHANNEL_ID = 1536632416511332362
OFFICE_PANEL_CHANNEL_ID = 1553932674622693528
ANKETA_CHANNEL_ID = 1366767440939454504
MEMBER_LEAVE_LOG_CHANNEL_ID = 734494109590487043

# Новые публичные уведомления и дни рождения. Это отдельные каналы,
# не зависящие от существующих каналов объявлений/админ-панели.
CLAN_ENTRY_ANNOUNCEMENT_CHANNEL_ID = 1284893354978709639
BIRTHDAY_ADMIN_CHANNEL_ID = 1470352063824265279

# ============== ЕДИНЫЙ РЕЕСТР РОЛЕЙ (стандартизация) ==============
# Роли с фиксированным ID собраны здесь в одном месте — это единственный
# источник правды. Роли без фиксированного ID (создаются ботом динамически,
# например "Отпуск", либо их ID нам неизвестен, например "Боец ArmA")
# по-прежнему ищутся по имени, но теперь через ОДНУ общую функцию
# get_role_by_name() вместо трёх разных копий этого кода по всему файлу.

ROLE_IDS = {
    'kombat_arma': 1252277370711441429,
    'zam_kombat_arma': 1470351490005729383,
    'kombat_squad': 1230600119053848787,
    'zam_kombat_squad': 1503144759084974150,
    'otpusk': 1536500577553481768,
    'lichniy_sostav_arma': 1496435854531366913,
    'ofitserskiy_sostav_arma': 1449782732480577696,
    'boec_arma': 1548661548585848882,           # "Боец ArmA" (общая для личного и офицерского состава)
    'klan_arma': 1284456321005129778,           # было 'boets_arma' — переименовано, ID тот же ("Клан ArmA")
    'klan_enemy': 1549047492555833425,          # БЫЛ 1048133924645240903 (устарел) — актуализирован ("КЛАН ENEMY")
    'gost_arma': 1250828979284213812,           # "Гость ArmA" — авто для состава "Отбор" + самостоятельный выбор (п.3)
    'otbor_arma': 1548661103406358588,          # "Отбор ArmA" — состав "Отбор"
    'prinyaty_novobranets_arma': 1548661262894895104,  # "Принятый новобранец ArmA"
    'novobranets_arma': 1548661447788339271,           # "Новобранец ArmA"
    'project_tactical_shift': 1571912021266665503,     # "Проект Tactical Shift в ArmA"
    'project_echo': 1571912196106223686,               # "Проект ECHO в ArmA"
    'project_as_vdv': 1571912244013301881,             # "Проект AS VDV в ArmA"
    'project_triad_tactics': 1571912290452902008,      # "Проект Triad Tactics в ArmA"
    'outings_arma': 1575563761903730758,                # "Вылазки ArmA"
    'voice_dayz': 908462339089641522,                  # Доступ к голосовым комнатам DayZ
    'voice_wow': 1557399397753557033,                   # Доступ к голосовым комнатам WoW
    'voice_squad': 908461959794532404,                  # Доступ к голосовым комнатам SQUAD
}
    # Роли специализаций (миномётчик/БТВ/пилот/КО и т.д.) удалены из реестра —
    # соответствующие роли в Discord больше не существуют.

# Соответствие картинки мероприятия проектной роли. Эти роли выбираются
# самими бойцами и НЕ входят в постоянный набор ARMA_MANAGED_ROLE_KEYS.
PROJECT_ROLE_KEYS_BY_IMAGE = {
    'ts': 'project_tactical_shift',
    'echo': 'project_echo',
    'asvdv': 'project_as_vdv',
    'tt': 'project_triad_tactics',
}
PROJECT_ROLE_LABELS = {
    'project_tactical_shift': 'Проект Tactical Shift в ArmA',
    'project_echo': 'Проект ECHO в ArmA',
    'project_as_vdv': 'Проект AS VDV в ArmA',
    'project_triad_tactics': 'Проект Triad Tactics в ArmA',
}
PROJECT_ROLE_KEYS = tuple(PROJECT_ROLE_LABELS.keys())
PROJECT_ROLE_OPTIONS = [(ROLE_IDS[key], PROJECT_ROLE_LABELS[key]) for key in PROJECT_ROLE_KEYS]

# Роли, которые автоматически выдаются при переходе из «Отбор» в «Личный состав».
# После выдачи игрок управляет ими самостоятельно через панель канцелярии.
CLAN_ENTRY_OPTIONAL_ROLE_KEYS = (*PROJECT_ROLE_KEYS, 'outings_arma')

# Самостоятельная роль для участия в клановых вылазках на публичных серверах.
# Не включаем её в ARMA_MANAGED_ROLE_KEYS / обычную синхронизацию состава.
OUTINGS_ARMA_ROLE_ID = ROLE_IDS['outings_arma']
OUTINGS_ARMA_ROLE_NAME = "Вылазки ArmA"

# Роли, снимаемые при достижении 3 предупреждений + 3 выговоров (сценарий,
# где взыскание выносит САМ БОТ, см. process_inactivity_discipline_for_event).
# Этот набор снимается при дисциплинарном исключении; проектные роли также
# снимаются при переходе в 'Отставка', но не входят в обычную синхронизацию
# активных ролей, так как их выбирают сами бойцы.
EXPULSION_ROLE_KEYS = [
    'lichniy_sostav_arma', 'ofitserskiy_sostav_arma', 'kombat_arma', 'zam_kombat_arma',
    'boec_arma', 'klan_arma', 'klan_enemy',
    *PROJECT_ROLE_KEYS,
    'outings_arma',
]


# ============== АВТОМАТИЧЕСКИЕ ЗАМЕЧАНИЯ/ВЫГОВОРЫ ЗА НЕАКТИВНОСТЬ ==============

DISCIPLINE_CUTOFF = MSK.localize(datetime(2026, 9, 7, 0, 0, 0))
MAX_ACTIVE_WARNINGS = 3
MAX_ACTIVE_REPRIMANDS = 3
WARNING_DURATION = timedelta(days=30)
REPRIMAND_DURATION = timedelta(days=90)
# Кнопка "Подтвердить неоднократное нарушение" (см. check_spreadsheet) —
# появляется только если боец был отмечен с проблемами регистрации минимум
# 2 раза ДО текущей проверки (т.е. текущая — уже 3-я и далее), и состоит
# в клане не менее этого количества дней (столбец 'Дата вступления в клан').
MIN_PRIOR_FLAGS_FOR_IGNORING_BUTTON = 2
MIN_DAYS_IN_CLAN_FOR_IGNORING_BUTTON = 30

def get_role_mention_by_id(guild, role_key: str):
    """Mention роли по ключу из ROLE_IDS, либо None, если роли нет на сервере
    (защита от 'битых' упоминаний, если ID устарел или роль удалили)."""
    role_id = ROLE_IDS.get(role_key)
    if not role_id or not guild:
        return None
    role = guild.get_role(role_id)
    return role.mention if role else None


def get_role_by_name(guild, name: str):
    """Единая точка поиска ролей БЕЗ фиксированного ID (по имени)."""
    return discord.utils.get(guild.roles, name=name)


def get_event_project_role_key(event: dict | None):
    """Возвращает ключ проектной роли для типа мероприятия либо None."""
    if not event:
        return None
    configured_key = get_event_type_config(event).get('project_role_key')
    return configured_key or PROJECT_ROLE_KEYS_BY_IMAGE.get(event.get('image_key'))


OUTINGS_EVENT_IMAGE_KEYS = {'vylazka'}


def get_event_required_role(event: dict | None):
    """Возвращает (role_id, название) для мероприятий с ограничением по роли.
    Проектные картинки требуют соответствующую проектную роль, а «Клановая
    вылазка» (vylazka) — роль «Вылазки ArmA». Для остальных мероприятий роли
    для допуска не требуются."""
    if not event:
        return None

    project_role_key = get_event_project_role_key(event)
    if project_role_key:
        return (
            ROLE_IDS.get(project_role_key),
            PROJECT_ROLE_LABELS.get(project_role_key, project_role_key),
        )

    if event.get('image_key') in OUTINGS_EVENT_IMAGE_KEYS:
        return OUTINGS_ARMA_ROLE_ID, OUTINGS_ARMA_ROLE_NAME

    return None


def member_has_event_required_role(member, event: dict) -> bool:
    """Проверяет обязательную роль для конкретного типа мероприятия.
    Если мероприятие не привязано к проекту или вылазкам, ограничений нет."""
    requirement = get_event_required_role(event)
    if requirement is None:
        return True
    role_id, _role_name = requirement
    return bool(member and role_id and any(role.id == role_id for role in member.roles))


def get_event_role_requirement_message(event: dict) -> str | None:
    """Пояснение игроку, какой роли не хватает для отметки на мероприятии."""
    requirement = get_event_required_role(event)
    if requirement is None:
        return None
    _role_id, role_name = requirement

    if event.get('image_key') in OUTINGS_EVENT_IMAGE_KEYS:
        return es(
            f"⛔ Для участия в клановых вылазках нужна роль «{role_name}». "
            f"Нажмите «Переключить участие в вылазках» в панели канцелярии: "
            f"<#{OFFICE_PANEL_CHANNEL_ID}>."
        )

    return es(
        f"⛔ Вы не указали, что хотите играть на проекте «{role_name}». "
        f"Чтобы отмечаться на мероприятиях этого проекта, выберите соответствующую роль "
        f"в канале <#{OFFICE_PANEL_CHANNEL_ID}>."
    )


def get_leadership_mentions(guild, *role_keys: str) -> str:
    """Собирает через пробел mentions нескольких ролей из ROLE_IDS,
    пропуская те, которых не оказалось на сервере."""
    mentions = [m for m in (get_role_mention_by_id(guild, key) for key in role_keys) if m]
    return " ".join(mentions)


def get_anketa_leadership_mentions(guild, games_interested: list) -> str:
    """Кого тегать под новой анкетой в зависимости от игр, которыми
    интересуется кандидат:
    Arma Reforger -> Комбат ArmA + Зам. комбата ArmA
    Squad         -> Комбат SQUAD + Зам. комбата SQUAD
    Обе игры      -> все четыре роли
    Ни одна из известных -> по умолчанию руководство ArmA."""
    games_lower = {(g or '').strip().lower() for g in (games_interested or [])}
    keys = []
    if 'arma reforger' in games_lower:
        keys.extend(['kombat_arma', 'zam_kombat_arma'])
    if 'squad' in games_lower:
        keys.extend(['kombat_squad', 'zam_kombat_squad'])
    if not keys:
        keys = ['kombat_arma', 'zam_kombat_arma']
    return get_leadership_mentions(guild, *keys)

# ============== ВЫЧИСЛЕНИЕ РОЛЕЙ ПО СОСТАВУ/ДОЛЖНОСТИ (ArmA) ==============
# Единая точка правды: по composition/position из Firebase (profiles.gameRoles.
# "Arma Reforger") + количеству активных взысканий определяет, какие роли
# состава/должности должны быть у бойца в Discord. Используется и live-watcher'ом
# (sync_arma_member_state), и (потенциально) любым другим кодом, которому
# понадобится тот же расчёт.

ARMA_MANAGED_ROLE_KEYS = {
    'kombat_arma', 'zam_kombat_arma', 'ofitserskiy_sostav_arma',
    'boec_arma', 'lichniy_sostav_arma',
    'klan_arma', 'klan_enemy',
    'otbor_arma', 'prinyaty_novobranets_arma', 'novobranets_arma',
}
ARMA_GUEST_ROLE_KEY = 'gost_arma'


def _map_ofitserskiy_sostav_position(position: str) -> str:
    """Сопоставляет должность 'Офицерского состава' с ключом роли. Матчинг по
    ключевым словам, а не по точной строке — формулировки на сайте могут
    отличаться ('Зам. командира батальона' vs 'Заместитель командира
    батальона'), и точное сравнение было бы ненадёжным."""
    p = (position or '').lower()
    if 'зам' in p:
        return 'zam_kombat_arma'
    if 'комбат' in p or 'командир батальона' in p:
        return 'kombat_arma'
    return 'boec_arma'

def _map_otbor_position(position: str) -> str:
    """Сопоставляет должность состава 'Отбор' с ключом роли."""
    p = (position or '').lower()
    if 'принят' in p:
        return 'prinyaty_novobranets_arma'
    return 'novobranets_arma'

# Иерархия должностей "Офицерского состава" от низшей к высшей — используется
# для определения "повышение" это или "понижение" при смене должности
# внутри одного и того же состава (см. compute_membership_change_dm).
_OFITSERSKIY_SOSTAV_POSITION_RANK = {
    'boec_arma': 0,
    'zam_kombat_arma': 1,
    'kombat_arma': 2,
}

def compute_arma_role_keys(composition: str, position: str, active_warnings: int, active_reprimands: int):
    """Возвращает:
      None                         — состав неизвестен/ещё не заполнен на
                                      сайте: роли НЕ трогаем вообще (иначе
                                      пустой desired-набор привёл бы к
                                      ошибочному снятию ВСЕХ ролей состава
                                      у бойца, чей профиль просто не дозаполнен).
      (managed_keys, guest_action) — managed_keys: set ключей ROLE_IDS,
                                      которые должны быть у бойца ПРЯМО СЕЙЧАС
                                      (остальные управляемые ключи будут сняты);
                                      guest_action: 'add' — принудительно выдать
                                      'Гость ArmA' (состав 'Отбор'), 'remove' —
                                      принудительно снять его (Отставка/3+3
                                      взыскания), None — эта функция роль
                                      'Гость ArmA' не трогает (самостоятельный
                                      выбору бойца — актуально ТОЛЬКО когда
                                      сама функция вернула None целиком, т.е.
                                      состав ещё не заполнен/неизвестен)."""
    if active_warnings >= MAX_ACTIVE_WARNINGS and active_reprimands >= MAX_ACTIVE_REPRIMANDS:
        return set(), 'remove'
    if composition == 'Отставка':
        return set(), 'remove'
    if composition == 'Отбор':
        pos_key = _map_otbor_position(position)
        return {'otbor_arma', pos_key}, 'add'
    if composition == 'Личный состав':
        return {'lichniy_sostav_arma', 'boec_arma', 'klan_arma', 'klan_enemy'}, 'remove'
    if composition == 'Офицерский состав':
        pos_key = _map_ofitserskiy_sostav_position(position)
        return {'ofitserskiy_sostav_arma', pos_key, 'klan_arma', 'klan_enemy'}, 'remove'
    return None

def compute_desired_nickname(composition: str, callsign: str):
    """Желаемый никнейм в зависимости от состава:
      Офицерский состав / Личный состав -> "[En-Y]Позывной" (с клантегом)
      Отбор / Отставка      -> "Позывной" (БЕЗ клантега — при переходе
                                из Офицерского состава/Личного состава в Отставку тег
                                убирается автоматически)
      неизвестный/пустой composition -> None (никнейм не трогаем вообще)
    Возвращает None и в случае пустого callsign — менять никнейм не на что."""
    if not callsign:
        return None
    if composition in ACTIVE_CLAN_COMPOSITIONS:  # {"Офицерский состав", "Личный состав"}
        return f"{CLAN_TAG}{callsign}"
    if composition in ("Отбор", "Отставка"):
        return callsign
    return None

VOICE_CHANNEL_ID = 1284893513921728582
VOICE_PUBLIC_CHANNEL_ID = 1284896715551408159

VOICE_ROOM_CATEGORY_ARMY = 1284893244878098464
VOICE_ROOM_CATEGORY_PUBLIC = 1116656512677445693
VOICE_ROOM_CATEGORY_DAYZ = 908305448552251392
VOICE_ROOM_CATEGORY_WOW = 1572603025695047791
VOICE_ROOM_CATEGORY_SQUAD = 908009506657697842

# Справочник категорий используется только для обнаружения уже настроенных
# вручную каналов-триггеров. Политика доступа из кода здесь не задаётся.
VOICE_TRIGGER_CONFIGS = [
    {'key': 'army',   'category_id': VOICE_ROOM_CATEGORY_ARMY,   'name': "🔵 Создать ГК ArmA"},
    {'key': 'public', 'category_id': VOICE_ROOM_CATEGORY_PUBLIC, 'name': "🍻 Создать публичную ГК"},
    {'key': 'dayz',   'category_id': VOICE_ROOM_CATEGORY_DAYZ,   'name': "🧟 Создать ГК DayZ"},
    {'key': 'wow',    'category_id': VOICE_ROOM_CATEGORY_WOW,    'name': "🧌 Создать ГК WoW"},
    {'key': 'squad',  'category_id': VOICE_ROOM_CATEGORY_SQUAD,  'name': "🪖 Создать ГК SQUAD"},
]
VOICE_TRIGGER_CHANNEL_IDS = {}   # id триггер-канала -> key из VOICE_TRIGGER_CONFIGS

# Каждый элемент: (текст с эмодзи, ссылка, номер ряда). Ряды 0 и 1 содержат
# по 2 кнопки, ряд 2 — одну, ряд 3 зарезервирован под кнопку создания
# мероприятия (добавляется отдельно в OfficeMenuView, см. ниже).
OFFICE_SITE_LINKS = [
    ("🍻 Состав клана", "https://mis-enemy.ru/roster", 0),
    ("📝 Устав и манифест клана", "https://mis-enemy.ru/charter", 0),
    ("🎯 Клановая статистика", "https://mis-enemy.ru/hq/arma/stats", 1),
    ("👥 Очередь на командира отделения", "https://mis-enemy.ru/queue", 1),
    ("📭 Моё личное дело", "https://mis-enemy.ru/profile", 2),
]

EVENTS_FILE = os.path.join(BASE_DIR, 'events_data.json')
VACATIONS_FILE = os.path.join(BASE_DIR, 'vacations.json')
VACATION_ARCHIVE_FILE = os.path.join(BASE_DIR, 'vacations_archive.json')
ATTENDANCE_FILE = os.path.join(BASE_DIR, 'attendance_data.json')
WEEKLY_EVENTS_FILE = os.path.join(BASE_DIR, 'weekly_events.json')
LAST_SCHEDULED_CHECK_FILE = os.path.join(BASE_DIR, 'last_scheduled_check.json')
VOICE_ROOMS_FILE = os.path.join(BASE_DIR, 'voice_rooms.json')
CHECK_MESSAGES_FILE = os.path.join(BASE_DIR, 'check_messages.json')
ADMIN_ANCHORS_FILE = os.path.join(BASE_DIR, 'admin_anchors.json')
ANKETA_MESSAGES_FILE = os.path.join(BASE_DIR, 'anketa_messages.json')
DISCORD_LINK_CACHE_FILE = os.path.join(BASE_DIR, 'discord_link_cache.json')
PLAYER_DM_STATE_FILE = os.path.join(BASE_DIR, 'player_dm_state.json')
TECH_WARNING_STATE_FILE = os.path.join(BASE_DIR, 'technical_warning_state.json')
# Ограничения рассылки. Время — московское (MSK).
TECH_WARNING_SEND_WINDOW_START_HOUR = 18  # 18:00 включительно
TECH_WARNING_SEND_WINDOW_END_HOUR = 22    # 22:00 исключительно
TECH_WARNING_DAILY_LIMIT_MIN = 21
TECH_WARNING_DAILY_LIMIT_MAX = 25
TECH_WARNING_PAUSE_MIN_MINUTES = 5
TECH_WARNING_PAUSE_MAX_MINUTES = 15
# Консервативная пауза, сохраняемая ДО HTTP-запроса на случай падения процесса.
TECH_WARNING_RECOVERY_PAUSE_MINUTES = 15
CHECK_HISTORY_FILE = os.path.join(BASE_DIR, 'check_history.json')
PENDING_DISCIPLINE_FILE = os.path.join(BASE_DIR, 'pending_discipline.json')

# ============== FIREBASE ==============

FIREBASE_CREDENTIALS_FILE = os.path.join(BASE_DIR, 'credentials_firebase.json')
FIREBASE_PROJECT_ID = 'enemy-firebase'
FIREBASE_ROSTER_COLLECTION = 'rosterPublic'

# Клантег, которым дополняется "голый" позывной (callsign) из Firebase,
# чтобы получить строку, сравнимую с discord display_name (напр. "[En-Y]Killa").
# Если у вас в клане используется другой тег — поменяйте здесь.
CLAN_TAG = "[En-Y]"

# Игра, по которой бот определяет принадлежность к клану (composition).
# Сейчас бот поддерживает только направление Arma Reforger.
CLAN_ROSTER_GAME = "Arma Reforger"

# Только эти composition считаются ДЕЙСТВУЮЩИМИ игроками клана.
# Остальные (например, "Отбор", "Кандидат" и т.п.) физически не состоят
# в клане и не должны иметь никаких прав бойца клана в боте.
ACTIVE_CLAN_COMPOSITIONS = {"Офицерский состав", "Личный состав"}

# Все "JSON-файлы" бота на самом деле хранятся как документы в Firestore,
# в коллекции botData. Ключ словаря — старое имя файла (для обратной совместимости
# со всем остальным кодом бота, который вызывает load_json('events_data.json', ...)
# и не подозревает о Firebase), значение — имя документа в Firestore.
FIREBASE_DATA_MAP = {
    EVENTS_FILE: 'events',
    VACATIONS_FILE: 'vacations',
    VACATION_ARCHIVE_FILE: 'vacations_archive',
    ATTENDANCE_FILE: 'attendance',
    WEEKLY_EVENTS_FILE: 'weeklyEvents',
    VOICE_ROOMS_FILE: 'voiceRooms',
    LAST_SCHEDULED_CHECK_FILE: 'lastScheduledCheck',
    CHECK_MESSAGES_FILE: 'checkMessages',
    ADMIN_ANCHORS_FILE: 'adminAnchors',
    ANKETA_MESSAGES_FILE: 'anketaMessages',
    DISCORD_LINK_CACHE_FILE: 'discordLinkCache',
    PLAYER_DM_STATE_FILE: 'playerDmState',
    TECH_WARNING_STATE_FILE: 'technicalWarningState',
    CHECK_HISTORY_FILE: 'checkHistory',
    PENDING_DISCIPLINE_FILE: 'pendingDiscipline',
}


# ============== ЕЖЕНЕДЕЛЬНЫЕ МЕРОПРИЯТИЯ: СПРАВОЧНИКИ ==============

WEEKDAY_NAMES = {
    'mon': 'Понедельник', 'tue': 'Вторник', 'wed': 'Среда',
    'thu': 'Четверг', 'fri': 'Пятница', 'sat': 'Суббота', 'sun': 'Воскресенье'
}
WEEKDAY_INDEX = {'mon': 0, 'tue': 1, 'wed': 2, 'thu': 3, 'fri': 4, 'sat': 5, 'sun': 6}

DEFAULT_WEEKLY_EVENTS = {
    "weekly_asvdv_rtvt": {
        "name": "Плановые RTvT на AS VDV",
        "description": "Бойцы, в субботу пройдут плановые ротационные матчи Realistic TvT на сервере AS VDV. Матчи длинные - каждый по 60-90 минут. Ждём вас!",
        "day_of_week": "sat",
        "start_time": "16:30",
        "end_time": "19:30",
        "image_key": "asvdv",
        "num_games": 2,
        "mandatory": True
    },
    "weekly_tt_tvt": {
        "name": "Плановые TvT на Triad Tactics",
        "description": "Бойцы, в воскресенье пройдут плановые ротационные матчи TvT на сервере Triad Tactics. Матчи длинные - каждый по 60-90 минут. Ждём вас!",
        "day_of_week": "sun",
        "start_time": "17:45",
        "end_time": "22:15",
        "image_key": "tt",
        "num_games": 3,
        "mandatory": True
    }
}


def ensure_weekly_events_file():
    """Инициализирует дефолтные еженедельные шаблоны ТОЛЬКО при самом первом
    запуске бота — раньше пустой словарь (например, если админ намеренно
    удалил ВСЕ шаблоны через панель управления) был неотличим от 'файл ещё
    не создавался', из-за чего дефолтные шаблоны воскресали заново при
    каждом рестарте/понедельнике."""
    existing = load_json(WEEKLY_EVENTS_FILE, {})
    if existing.get('_seeded'):
        return
    if not existing or (len(existing) == 1 and '_seeded' in existing):
        seeded = dict(DEFAULT_WEEKLY_EVENTS)
        seeded['_seeded'] = True
        save_json(WEEKLY_EVENTS_FILE, seeded)

MAX_GAMES = 10
MAX_SELECT_OPTIONS = 25

IMAGES_DIR = os.path.join(BASE_DIR, 'images')

EVENT_IMAGES = {
    # Старые ключи оставлены без изменений: уже опубликованные мероприятия
    # продолжают использовать прежние вложения и не требуют миграции.
    'echo': {'file': 'echo-rounded.png', 'title': 'Матчи на ECHO (старый формат)'},
    'asvdv': {'file': 'asvdv-rounded.png', 'title': 'Матчи на AS VDV (старый формат)'},
    'tt': {'file': 'tt-rounded.png', 'title': 'Матчи на Triad Tactics (старый формат)'},
    'ts': {'file': 'ts-rounded.png', 'title': 'Тренировка на Tactical Shift (старый формат)'},
    # Новые независимые картинки. Файлы можно добавить в папку images позже;
    # отсутствие файла не мешает создать/показать мероприятие без изображения.
    'tt_rot': {'file': 'tt-rotational-rounded.png', 'title': 'Ротационные матчи Triad Tactics'},
    'tt_nonrot': {'file': 'tt-nonrotational-rounded.png', 'title': 'Неротационные матчи Triad Tactics'},
    'echo_rot': {'file': 'echo-rotational-rounded.png', 'title': 'Ротационные матчи ECHO'},
    'echo_nonrot': {'file': 'echo-nonrotational-rounded.png', 'title': 'Неротационные матчи ECHO'},
    'asvdv_rot': {'file': 'asvdv-rotational-rounded.png', 'title': 'Ротационные матчи AS VDV'},
    'asvdv_nonrot': {'file': 'asvdv-nonrotational-rounded.png', 'title': 'Неротационные матчи AS VDV'},
    'ts_nonrot': {'file': 'ts-nonrotational-rounded.png', 'title': 'Неротационная тренировка Tactical Shift'},
    'ultrvxahs_rot': {'file': 'ultrvxahs-rotational-rounded.png', 'title': 'Ротационные матчи ULTRV×AHS'},
    'auroranova_rot': {'file': 'auroranova-rotational-rounded.png', 'title': 'Ротационные матчи Aurora Nova'},
    'mezhklan': {'file': 'mezhklan-rounded.png', 'title': 'Межклановое мероприятие'},
    'vnutriklan': {'file': 'vnutriklan-rounded.png', 'title': 'Внутриклановое мероприятие'},
    'vylazka': {'file': 'vylazka-rounded.png', 'title': 'Клановая вылазка'},
    'mangust': {'file': 'mangust-rounded.png', 'title': 'Операция «Мангуст»'},
}

# Тип мероприятия — отдельная сущность, не зависящая от имени файла картинки.
# Это важно для обратной совместимости: старые записи сохраняют прежний image_key,
# а новые типы получают свои ключи и собственную логику.
EVENT_TYPE_CONFIG = {
    'tt_rot': {
        'label': 'Ротационные матчи Triad Tactics', 'image_key': 'tt_rot',
        'family': 'tt', 'rotational': True, 'list_rule': 'tt',
        'expected_commander': True, 'attendance': True,
        'project_role_key': 'project_triad_tactics', 'player_allowed': False,
    },
    'tt_nonrot': {
        'label': 'Неротационные матчи Triad Tactics', 'image_key': 'tt_nonrot',
        'family': 'tt', 'rotational': False, 'list_rule': None,
        'expected_commander': False, 'attendance': True,
        'project_role_key': 'project_triad_tactics', 'player_allowed': False,
    },
    'echo_rot': {
        'label': 'Ротационные матчи ECHO', 'image_key': 'echo_rot',
        'family': 'echo', 'rotational': True, 'list_rule': 'echo',
        'expected_commander': True, 'attendance': True,
        'project_role_key': 'project_echo', 'player_allowed': False,
    },
    'echo_nonrot': {
        'label': 'Неротационные матчи ECHO', 'image_key': 'echo_nonrot',
        'family': 'echo', 'rotational': False, 'list_rule': None,
        'expected_commander': False, 'attendance': True,
        'project_role_key': 'project_echo', 'player_allowed': False,
    },
    'asvdv_rot': {
        'label': 'Ротационные матчи PSG VDV', 'image_key': 'asvdv_rot',
        'family': 'asvdv', 'rotational': True, 'list_rule': 'asvdv',
        'expected_commander': True, 'attendance': True,
        'project_role_key': 'project_as_vdv', 'player_allowed': False,
    },
    'asvdv_nonrot': {
        'label': 'Неротационные матчи PSG VDV', 'image_key': 'asvdv_nonrot',
        'family': 'asvdv', 'rotational': False, 'list_rule': None,
        'expected_commander': False, 'attendance': True,
        'project_role_key': 'project_as_vdv', 'player_allowed': False,
    },
    'ts_nonrot': {
        'label': 'Неротационная тренировка Tactical Shift', 'image_key': 'ts_nonrot',
        'family': 'ts', 'rotational': False, 'list_rule': None,
        'expected_commander': False, 'attendance': True,
        'project_role_key': 'project_tactical_shift', 'player_allowed': True,
        'always_optional': True,
    },
    'ultrvxahs_rot': {
        'label': 'Ротационные матчи Ultrv x AHS', 'image_key': 'ultrvxahs_rot',
        'family': 'ultrvxahs', 'rotational': True, 'list_rule': 'echo',
        'expected_commander': True, 'attendance': True,
        'project_role_key': None, 'player_allowed': False,
    },
    'auroranova_rot': {
        'label': 'Ротационные матчи Aurora Nova', 'image_key': 'auroranova_rot',
        'family': 'auroranova', 'rotational': True, 'list_rule': 'echo',
        'expected_commander': True, 'attendance': True,
        'project_role_key': None, 'player_allowed': False,
    },
    'mezhklan': {
        'label': 'Межклановое мероприятие', 'image_key': 'mezhklan',
        'family': 'mezhklan', 'rotational': False, 'list_rule': None,
        'expected_commander': False, 'attendance': False,
        'project_role_key': None, 'player_allowed': True,
    },
    'vnutriklan': {
        'label': 'Внутриклановое мероприятие', 'image_key': 'vnutriklan',
        'family': 'vnutriklan', 'rotational': False, 'list_rule': None,
        'expected_commander': False, 'attendance': False,
        'project_role_key': None, 'player_allowed': True,
    },
    'vylazka': {
        'label': 'Клановая вылазка', 'image_key': 'vylazka',
        'family': 'vylazka', 'rotational': False, 'list_rule': None,
        'expected_commander': False, 'attendance': True,
        'project_role_key': None, 'player_allowed': True,
    },
    'mangust': {
        'label': 'Операция «Мангуст»', 'image_key': 'mangust',
        'family': 'mangust', 'rotational': False, 'list_rule': None,
        'expected_commander': False, 'attendance': False,
        'project_role_key': None, 'player_allowed': True,
    },
}

# Старый тип general не является доступным типом мероприятия. Отдельная
# внутренняя запись нужна только для чтения старых событий с image_key='none'.
LEGACY_EVENT_TYPE_CONFIG = {
    'general': {
        'label': 'Старый формат мероприятия', 'image_key': 'none',
        'family': 'legacy', 'rotational': False, 'list_rule': None,
        'expected_commander': False, 'attendance': False,
        'project_role_key': None, 'player_allowed': False,
    },
}

# Старые event-документы не переписываем: при чтении переводим их прежний
# image_key в новый логический тип только в памяти.
LEGACY_EVENT_TYPE_BY_IMAGE = {
    'none': 'general', 'echo': 'echo_rot', 'asvdv': 'asvdv_rot',
    'tt': 'tt_rot', 'ts': 'ts_nonrot',
    'mezhklan': 'mezhklan', 'vnutriklan': 'vnutriklan',
    'vylazka': 'vylazka', 'mangust': 'mangust',
}


def get_event_type_key(event: dict | str | None) -> str:
    if isinstance(event, str):
        if event in EVENT_TYPE_CONFIG:
            return event
        return LEGACY_EVENT_TYPE_BY_IMAGE.get(event, 'general')
    event = event or {}
    stored_type = event.get('event_type')
    if stored_type in EVENT_TYPE_CONFIG:
        return stored_type
    image_key = event.get('image_key', 'none')
    if image_key in EVENT_TYPE_CONFIG:
        return image_key
    return LEGACY_EVENT_TYPE_BY_IMAGE.get(image_key, 'general')


def get_event_type_config(event: dict | str | None) -> dict:
    event_type = get_event_type_key(event)
    return EVENT_TYPE_CONFIG.get(event_type) or LEGACY_EVENT_TYPE_CONFIG[event_type]


def get_event_type_image_key(event_type: str) -> str:
    config = EVENT_TYPE_CONFIG.get(event_type) or LEGACY_EVENT_TYPE_CONFIG.get(event_type)
    if not config:
        raise ValueError(f'Неизвестный тип мероприятия: {event_type}')
    return config['image_key']


def event_is_rotational(event: dict) -> bool:
    return bool(get_event_type_config(event).get('rotational'))


def event_has_expected_commander(event: dict) -> bool:
    return bool(get_event_type_config(event).get('expected_commander'))


def event_has_attendance(event: dict) -> bool:
    return bool(get_event_type_config(event).get('attendance'))


def get_event_list_rule_key(event: dict) -> str | None:
    config = get_event_type_config(event)
    rule_key = config.get('list_rule')
    if rule_key:
        return rule_key
    # Совместимость с мероприятиями, сохранёнными до появления event_type.
    image_key = event.get('image_key')
    return image_key if image_key in LIST_SUBMISSION_RULES else None


def get_event_type_label(event: dict) -> str:
    return get_event_type_config(event)['label']

# Допуск к мероприятию по роли и доступность отчёта о явке задаются
# отдельными настройками ниже: это не меняет права создания мероприятий игроками.

# Типы мероприятий, для которых доступна кнопка «Явка».
# Клановые вылазки тоже используют мастер явки: он нужен в том числе для
# проверки «отметился Приду, но не пришёл».
ATTENDANCE_ELIGIBLE_IMAGE_KEYS = {
    'echo', 'asvdv', 'tt', 'ts', 'tt_rot', 'tt_nonrot', 'echo_rot', 'echo_nonrot',
    'asvdv_rot', 'asvdv_nonrot', 'ts_nonrot', 'ultrvxahs_rot', 'auroranova_rot',
    *OUTINGS_EVENT_IMAGE_KEYS
}
# При создании игроками официальные проектные матчи и спецпроекты недоступны.
COMMAND_ONLY_EVENT_IMAGE_KEYS = {
    'echo', 'asvdv', 'tt', 'tt_rot', 'tt_nonrot', 'echo_rot', 'echo_nonrot',
    'asvdv_rot', 'asvdv_nonrot', 'ultrvxahs_rot', 'auroranova_rot'
}
ALWAYS_OPTIONAL_MARKS_IMAGE_KEYS = {'ts', 'ts_nonrot'}
# Учитывать ли отметки «Не приду» на мероприятиях с необязательными отметками.
# False — список «Не придут» не показывается и новые отказы не сохраняются;
# если игрок перед этим нажал «Приду», кнопка «Не приду» снимает его с этого списка.
TRACK_DECLINED_MARKS_FOR_OPTIONAL_EVENTS = False
# Типы, для которых показывается "Ожидаемый командир отделения" и двигается очередь на командование
EXPECTED_COMMANDER_IMAGE_KEYS = {
    'echo', 'asvdv', 'tt', 'tt_rot', 'echo_rot', 'asvdv_rot',
    'ultrvxahs_rot', 'auroranova_rot'
}
# Подача списков/скрытие отметок используется только для ротационных типов.
EXPERIMENT_HIDE_MARKS_IMAGE_KEYS = set(EXPECTED_COMMANDER_IMAGE_KEYS)

# ============== ЭКСПЕРИМЕНТ: ВРЕМЕННОЕ СКРЫТИЕ СПИСКОВ ОТМЕТОК ==============
# МОДУЛЬНОСТЬ: единственный переключатель ниже управляет ВСЕМИ мероприятиями,
# которые уже были помечены как участвующие в эксперименте (см.
# _compute_marks_hidden_eligibility) — чтобы вернуть старое поведение
# (списки снова видимы для всех таких мероприятий), достаточно поставить
# EXPERIMENT_HIDE_MARKS_ENABLED = False и один раз нажать кнопку
# "Обновление оформления сообщений бота" (она перерисует embed'ы заново
# с учётом нового значения переключателя). Само "членство" конкретного
# мероприятия в эксперименте (marks_hidden_experiment) фиксируется НАВСЕГДА
# в момент его создания и не меняется переключателем — это лишь исторический
# факт "это мероприятие подпадало под условия эксперимента на момент
# создания", а переключатель решает, действует ли это сейчас.
EXPERIMENT_HIDE_MARKS_ENABLED = True
EXPERIMENT_HIDE_MARKS_CUTOFF = MSK.localize(datetime(2026, 9, 29, 0, 0, 0))


def _compute_marks_hidden_eligibility(image_key: str, start_time: datetime, event_type: str = None) -> bool:
    """Для новых событий эксперимент применяется ко всем ротационным типам;
    для старых документов прежнее поведение сохраняется по image_key."""
    rotational = (
        bool(EVENT_TYPE_CONFIG.get(event_type, {}).get('rotational'))
        if event_type else image_key in EXPERIMENT_HIDE_MARKS_IMAGE_KEYS
    )
    return rotational and start_time >= EXPERIMENT_HIDE_MARKS_CUTOFF


def is_marks_hidden_for_event(event: dict) -> bool:
    """Эффективное решение 'скрыты ли списки отметок ПРЯМО СЕЙЧАС'. Раскрытие
    (marks_revealed=True) происходит ОДИН РАЗ и НАВСЕГДА — по первому из:
      1) публикация объявления о модах (кнопка 'Моды');
      2) автоматическое напоминание за 15 минут ('зайдите в голосовой канал');
      3) fallback — начало мероприятия (если 1/2 не сработали), а также
         завершение/отмена (страховка на все случаи).
    См. reveal_event_marks(). Проверка статуса ниже — ДОПОЛНИТЕЛЬНАЯ подстраховка
    (на случай, если explicit-вызов reveal_event_marks почему-то не сработал)."""
    if event.get('marks_revealed'):
        return False
    if event.get('status', 'active') != 'active':
        return False
    if not EXPERIMENT_HIDE_MARKS_ENABLED:
        return False
    return bool(event.get('marks_hidden_experiment'))


def get_image_info(image_key: str):
    if image_key == 'none' or image_key not in EVENT_IMAGES:
        return None, None
    filename = EVENT_IMAGES[image_key]['file']
    path = os.path.join(IMAGES_DIR, filename)
    if os.path.exists(path):
        return filename, path
    return None, None


def pluralize_games(num: int) -> str:
    if num <= 0:
        return "матчей"
    last_digit = num % 10
    last_two_digits = num % 100
    if 11 <= last_two_digits <= 14:
        return "матчей"
    if last_digit == 1:
        return "матч"
    elif last_digit in [2, 3, 4]:
        return "матча"
    else:
        return "матчей"


def pluralize_days(num: int) -> str:
    if num <= 0:
        return "дней"
    last_digit = num % 10
    last_two_digits = num % 100
    if 11 <= last_two_digits <= 14:
        return "дней"
    if last_digit == 1:
        return "день"
    elif last_digit in [2, 3, 4]:
        return "дня"
    else:
        return "дней"


def format_vacation_period(start_iso: str, end_iso: str) -> str:
    """Форматирует период отпуска в виде меток времени Discord.
    
    Первая строка: Даты: <t:START:d> - <t:END:d> (N день/дня/дней)
    Вторая строка (только когда актуален):
    - До начала: "Начнется:" + <t:START:R>
    - Во время: "Закончится:" + <t:END:R>
    - После окончания: исчезает
    """
    start = datetime.fromisoformat(start_iso)
    end = datetime.fromisoformat(end_iso)
    current_time = datetime.now(MSK)
    
    if start.tzinfo is None:
        start = MSK.localize(start)
    if end.tzinfo is None:
        end = MSK.localize(end)
    
    start_ts = int(start.timestamp())
    end_ts = int(end.timestamp())
    
    duration = (end.date() - start.date()).days
    days_word = pluralize_days(duration)
    
    result = f"Даты: <t:{start_ts}:d> - <t:{end_ts}:d> ({duration} {days_word})"
    
    if current_time < start:
        result += f"\nНачнется: <t:{start_ts}:R>"
    elif current_time <= end:
        result += f"\nЗакончится: <t:{end_ts}:R>"
    
    return result


CLAN_MEMBERS_CACHE = []
CLAN_MEMBERS_CACHE_TIME = None
CLAN_MEMBERS_CACHE_TTL = 3600
CLAN_MEMBER_CREATED_AT_CACHE = {}
_roster_refresh_lock = asyncio.Lock()


def get_member_created_at(nickname: str):
    return CLAN_MEMBER_CREATED_AT_CACHE.get(nickname)


def invalidate_clan_members_cache():
    global CLAN_MEMBERS_CACHE_TIME
    CLAN_MEMBERS_CACHE_TIME = None


def _parse_firestore_dt(value):
    """Приводит значение Firestore Timestamp к datetime с tzinfo, либо None."""
    if isinstance(value, datetime):
        return value if value.tzinfo else pytz.UTC.localize(value)
    return None

_ROSTER_UNAVAILABLE_WARNED = False


VOICE_ROOMS = {}
# Блокировки по member.id для защиты от двойного создания временных комнат
VOICE_ROOM_CREATION_LOCKS = {}


VACATION_RULES = es("""

Боец, если ты будешь отсутствовать более 7 дней, оформи отпуск, чтобы не быть исключённым из клана за отсутствие отметок на мероприятиях с обязательной записью!

**📌 Основные правила:**
* Отпуск оформляется на срок от **7 дней до 1 месяца с обязательным указанием причины**
* Отпуск **можно продлить**, создав новый со следующего дня после окончания предыдущего
* Отпуск **можно досрочно закрыть** в любое время
* После оформления отпуск должен быть **утверждён комбатом или заместителем**
* Во время отпуска тебе **не нужно отмечаться в расписании на матчи**
* Боец в отпуске **лишается возможности участия в матчах** до закрытия отпуска

**✏️ Причины:**
* Командировки и мероприятия по работе
* Семейные мероприятия
* Проблемы со здоровьем
* Длительные учебные мероприятия (например, сессия)
* Отдых от игры, игровое выгорание
* Длительное моральное, физическое утомление

Боец, указывай честную и конкретную причину! Это помогает командованию планировать состав на матчи.
Учти, что если ты будешь постоянно оформлять отпуски для отдыха от игры и никогда не участвовать в мероприятиях клана, это может стать поводом для понижения в клане – вплоть до исключения, но с возможностью восстановления.
""")

# ============== ИНИЦИАЛИЗАЦИЯ ==============

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.presences = True  # Требуется для on_presence_update и Member.status
intents.voice_states = True

client = discord.Client(
    intents=intents,
    allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True, replied_user=False)
)


# ============== ОТДЕЛЬНЫЙ МОДУЛЬ WORLD OF WARCRAFT ==============
# Обработчики WoW вызываются из существующих on_member_join/on_member_update
# ниже. Это совместимо с реализациями discord.Client без add_listener().
from wow_module import WorldOfWarcraftModule, WOW_ACCESS_ROLE_ID

wow_module = WorldOfWarcraftModule(client, BASE_DIR)

scheduler = AsyncIOScheduler(timezone=MSK, job_defaults={
    'coalesce': True,           # если задача пропустила несколько срабатываний подряд — выполнить только последнее
    'max_instances': 1,         # запрет на параллельное выполнение двух экземпляров одной и той же задачи
    'misfire_grace_time': 300,  # 5 минут "запаса" перед тем, как считать срабатывание пропущенным
})


check_lock = asyncio.Lock()
_events_write_lock = asyncio.Lock()
_attendance_write_lock = asyncio.Lock()
_vacations_write_lock = asyncio.Lock()
_anketa_write_lock = asyncio.Lock()
_check_write_lock = asyncio.Lock()
_pending_discipline_lock = asyncio.Lock()


class MessageDeduplicator:
    def __init__(self, maxlen=500):
        self._order = deque(maxlen=maxlen)
        self._seen = set()

    def is_processed(self, message_id: int) -> bool:
        """ТОЛЬКО проверяет, не мутируя состояние — в отличие от
        mark_processed(), которая сразу добавляет id в структуру.
        Нужна там, где решение "обрабатывать или нет" должно приниматься
        ДО попытки обработки, а фактическая пометка "обработано" —
        только ПОСЛЕ подтверждённого успеха (см. handle_new_changelog_watch/
        handle_new_notification_watch): если пометить id заранее, а сама
        обработка (например, публикация в Discord) упадёт — повторная
        доставка того же документа от Firestore (при реконнекте листенера
        в рамках одного и того же запуска процесса) будет молча
        проигнорирована, и событие потеряется до следующего рестарта бота."""
        return message_id in self._seen

    def mark_processed(self, message_id: int) -> bool:
        if message_id in self._seen:
            return True
        if len(self._order) == self._order.maxlen:
            oldest = self._order[0]
            self._seen.discard(oldest)
        self._order.append(message_id)
        self._seen.add(message_id)
        return False


dedup = MessageDeduplicator(maxlen=500)

try:
    gc = gspread.service_account(filename=GOOGLE_CREDENTIALS_FILE)
except Exception as e:
    print(f"Ошибка при инициализации Google Sheets: {e}")
    gc = None

if USE_FIREBASE_BACKEND:
    try:
        if not firebase_admin._apps:
            _fb_cred = firebase_credentials.Certificate(FIREBASE_CREDENTIALS_FILE)
            firebase_admin.initialize_app(_fb_cred, {'projectId': FIREBASE_PROJECT_ID})
        fs_db = firestore.client()
        print("✅ Firebase Admin SDK инициализирован")
    except Exception as e:
        print(f"❌ Ошибка при инициализации Firebase: {e}")
        fs_db = None
else:
    fs_db = None
    print("ℹ️ DATA_BACKEND='json' — подключение к Firebase пропущено (работаем только с локальными JSON-файлами).")


# ============== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ==============

def extract_nickname(raw_text):
    raw_text = raw_text.strip()
    if len(raw_text) <= 35:
        return raw_text
    match_paren = re.search(r'\(["\']?(.*?)["\']?\)', raw_text)
    if match_paren:
        extracted = match_paren.group(1).strip()
        if len(extracted) <= 35:
            return extracted
    match_bracket = re.search(r'(\[.*?\])', raw_text)
    if match_bracket:
        extracted = match_bracket.group(1).strip()
        if len(extracted) <= 35:
            return extracted
    return None


def get_color_category(bg):
    if not bg:
        return None
    r = bg.get('red', 0)
    g = bg.get('green', 0)
    b = bg.get('blue', 0)
    if 0.85 < r < 0.98 and 0.50 < g < 0.70 and 0.50 < b < 0.70:
        if r > g and r > b:
            return 'red'
    if 0.90 < r <= 1.0 and 0.80 < g < 0.95 and 0.50 < b < 0.70:
        if r > g and g > b:
            return 'yellow'
    return None

def _open_worksheet_sync(url, sheet_name):
    """Синхронно (для executor): открывает таблицу и лист одним вызовом.
    Раньше spreadsheet.worksheet(...) вызывался напрямую в event loop —
    это блокирующий сетевой запрос к Google, способный подвесить heartbeat
    гейтвея Discord на время ответа API."""
    spreadsheet = gc.open_by_url(url)
    return spreadsheet.worksheet(sheet_name)


def get_sheet_data_with_colors_sync(sheet, range_name):
    """Синхронная версия для выполнения в executor. Выбрасывает исключения при ошибках."""
    base_url = 'https://sheets.googleapis.com/v4/spreadsheets'
    full_url = f'{base_url}/{sheet.spreadsheet.id}'
    range_str = f"'{sheet.title}'!{range_name}"
    params = {
        'ranges': range_str,
        'includeGridData': 'true',
        'fields': 'sheets.data.rowData.values(effectiveFormat/backgroundColor,userEnteredValue)'
    }
    res = sheet.client.request('get', full_url, params=params)
    data = res.json()
    rows_data = data['sheets'][0]['data'][0].get('rowData', [])
    result = []
    for row in rows_data:
        row_result = []
        for cell in row.get('values', []):
            val_obj = cell.get('userEnteredValue', {})
            val = str(val_obj.get('stringValue', val_obj.get('numberValue', val_obj.get('boolValue', ''))))
            bg = cell.get('effectiveFormat', {}).get('backgroundColor', None)
            row_result.append({'value': val, 'bg': bg})
        result.append(row_result)
    return result


async def get_sheet_data_with_colors(sheet, range_name):
    """Асинхронная обёртка с retry для Google API."""
    max_retries = 3
    last_error = None
    for attempt in range(max_retries):
        try:
            return await asyncio.get_event_loop().run_in_executor(
                EXECUTOR, get_sheet_data_with_colors_sync, sheet, range_name
            )
        except Exception as e:
            last_error = e
            error_str = str(e)
            if ('503' in error_str or '500' in error_str or '429' in error_str) and attempt < max_retries - 1:
                wait_time = 2 * (attempt + 1)
                print(f"⚠️ Google API ошибка (попытка {attempt + 1}/{max_retries}), повтор через {wait_time} сек...")
                await asyncio.sleep(wait_time)
                continue
            break
    print(f"❌ Ошибка при получении данных с цветами из API: {last_error}")
    return []

def _firebase_load_roster_sync():
    """Синхронное чтение состава клана из коллекции 'profiles' (Admin SDK
    обходит правила безопасности — читать всю коллекцию для бота безопасно,
    хотя клиентским приложениям сайта это запрещено правилами Firestore).
    Возвращает (members, created_at_map) — members содержит ТОЛЬКО игроков
    с composition 'Офицерский состав'/'Личный состав', created_at_map — дату регистрации
    ВСЕХ найденных профилей (нужна для фильтрации 'Не отметились' у старых
    мероприятий, см. get_active_members).

    .select(...) запрашивает у Firestore ТОЛЬКО нужные поля документа,
    а не весь профиль целиком (там есть десятки полей — статистика,
    контакты, история взысканий и т.д.) — это заметно снижает объём
    передаваемых данных и время десериализации при stream() всей коллекции
    (вызывается каждый час + при инвалидации кэша после исключения бойца)."""
    docs = fs_db.collection('profiles').select(['callsign', 'createdAt', 'gameRoles']).stream()
    members = []
    created_at_map = {}
    skipped = 0
    for doc in docs:
        data = doc.to_dict() or {}
        callsign = (data.get('callsign') or '').strip()
        if not callsign:
            continue
        nickname = f"{CLAN_TAG}{callsign}"
        created_at_dt = _parse_firestore_dt(data.get('createdAt'))
        if created_at_dt:
            created_at_map[nickname] = created_at_dt
        composition = ((data.get('gameRoles') or {}).get(CLAN_ROSTER_GAME) or {}).get('composition', '')
        if composition not in ACTIVE_CLAN_COMPOSITIONS:
            skipped += 1
            continue
        members.append(nickname)
    if skipped:
        print(f"ℹ️ Пропущено {skipped} профилей из-за неподходящего состава (не 'Офицерский состав'/'Личный состав')")
    return members, created_at_map

async def load_clan_members_from_firebase():
    """Список бойцов клана из Firebase (rosterPublic) — используется для явки,
    гейта на участие в мероприятиях и списка 'активных бойцов'.
    НЕ используется для check_spreadsheet() — та проверка ошибок регистрации
    по-прежнему читает исходную Google-таблицу напрямую, без изменений.

    ВАЖНО: TTL сравнивается через time.monotonic(), а не datetime.now() —
    системные часы могут быть скорректированы (NTP-синхронизация, особенно
    после долгого простоя Windows-машины), и при откате часов НАЗАД кэш
    мог бы "залипнуть" на очень долгое время, а при скачке ВПЕРЁД — разом
    протухнуть. monotonic() всегда монотонно возрастает независимо от
    системного времени."""
    global CLAN_MEMBERS_CACHE, CLAN_MEMBERS_CACHE_TIME
    current_time = time.monotonic()
    if CLAN_MEMBERS_CACHE and CLAN_MEMBERS_CACHE_TIME and (current_time - CLAN_MEMBERS_CACHE_TIME) < CLAN_MEMBERS_CACHE_TTL:
        return CLAN_MEMBERS_CACHE
    global _ROSTER_UNAVAILABLE_WARNED
    if not fs_db:
        if not _ROSTER_UNAVAILABLE_WARNED:
            print("⚠️ Firebase недоступен — список бойцов клана из Firebase получить нельзя "
                  "(нормально в режиме DATA_BACKEND='json'). Дальнейшие такие сообщения подавлены.")
            _ROSTER_UNAVAILABLE_WARNED = True
        return CLAN_MEMBERS_CACHE

    async with _roster_refresh_lock:
        # Повторная проверка ПОД локом: пока мы ждали лок, другая корутина
        # могла уже обновить кэш — тогда полный stream() коллекции profiles
        # выполнять повторно не нужно (single-flight на roster: раньше
        # несколько параллельных вызовов при истечении часового TTL могли
        # одновременно запустить полный stream, заняв весь пул потоков).
        if CLAN_MEMBERS_CACHE and CLAN_MEMBERS_CACHE_TIME and (time.monotonic() - CLAN_MEMBERS_CACHE_TIME) < CLAN_MEMBERS_CACHE_TTL:
            return CLAN_MEMBERS_CACHE
        try:
            loop = asyncio.get_running_loop()
            members, created_at_map = await loop.run_in_executor(EXECUTOR, _firebase_load_roster_sync)
            CLAN_MEMBERS_CACHE = members
            CLAN_MEMBERS_CACHE_TIME = time.monotonic()
            global CLAN_MEMBER_CREATED_AT_CACHE
            CLAN_MEMBER_CREATED_AT_CACHE = created_at_map
            print(f"✅ Загружено {len(members)} участников клана из Firebase")
            return members
        except Exception as e:
            print(f"❌ Ошибка загрузки списка клана из Firebase: {e}")
            return CLAN_MEMBERS_CACHE

QUEUE_CACHE = {'current': None, 'time': 0}
QUEUE_CACHE_TTL = 300

UID_CALLSIGN_CACHE = {}
UID_CALLSIGN_CACHE_TIME = {}
UID_CALLSIGN_CACHE_TTL = 3600
UID_CALLSIGN_NEGATIVE_TTL = 60  # для None-результатов — короткий TTL, чтобы не "хоронить" свежие профили на час

def _firebase_read_queue_sync():
    doc = fs_db.collection('queue').document('state').get()
    if not doc.exists:
        return []
    return (doc.to_dict() or {}).get('current', []) or []


def _firebase_read_profile_callsign_sync(uid):
    doc = fs_db.collection('profiles').document(uid).get()
    if not doc.exists:
        return None
    return ((doc.to_dict() or {}).get('callsign') or '').strip() or None

def _firebase_read_email_verified_by_nickname_sync(nickname: str):
    """Ищет профиль по позывному (без клантега) и возвращает emailVerified
    (bool). Возвращает None, если профиль не найден вообще (в этом случае
    считать проблему почты не нужно — скорее всего это игрок без аккаунта
    на сайте, что уже отдельно покрывается проверкой таблицы)."""
    callsign = nickname
    if callsign.startswith(CLAN_TAG):
        callsign = callsign[len(CLAN_TAG):]
    docs = fs_db.collection('profiles').where(filter=FieldFilter('callsign', '==', callsign)).limit(1).stream()
    for doc in docs:
        data = doc.to_dict() or {}
        return bool(data.get('emailVerified', False))
    return None


EMAIL_VERIFIED_CACHE = {}
EMAIL_VERIFIED_CACHE_TIME = {}
EMAIL_VERIFIED_CACHE_TTL = 1800  # 30 минут — проверка бойцов идёт раз в неделю, кэш не критичен


async def get_email_verified_status(nickname: str):
    """None — профиль на сайте не найден (проверка почты не применяется).
    True/False — статус подтверждения почты."""
    now = datetime.now().timestamp()
    cached_time = EMAIL_VERIFIED_CACHE_TIME.get(nickname, 0)
    if nickname in EMAIL_VERIFIED_CACHE and (now - cached_time) < EMAIL_VERIFIED_CACHE_TTL:
        return EMAIL_VERIFIED_CACHE[nickname]
    if not fs_db:
        return EMAIL_VERIFIED_CACHE.get(nickname)
    try:
        loop = asyncio.get_event_loop()
        status = await loop.run_in_executor(EXECUTOR, _firebase_read_email_verified_by_nickname_sync, nickname)
        EMAIL_VERIFIED_CACHE[nickname] = status
        EMAIL_VERIFIED_CACHE_TIME[nickname] = now
        return status
    except Exception as e:
        print(f"⚠️ Не удалось получить статус подтверждения почты для '{nickname}': {e}")
        return EMAIL_VERIFIED_CACHE.get(nickname)

async def get_uid_callsign(uid: str):
    now = datetime.now().timestamp()
    cached_time = UID_CALLSIGN_CACHE_TIME.get(uid, 0)
    cached_value = UID_CALLSIGN_CACHE.get(uid)
    ttl = UID_CALLSIGN_NEGATIVE_TTL if (uid in UID_CALLSIGN_CACHE and cached_value is None) else UID_CALLSIGN_CACHE_TTL
    if uid in UID_CALLSIGN_CACHE and (now - cached_time) < ttl:
        return cached_value
    if not fs_db:
        return UID_CALLSIGN_CACHE.get(uid)
    try:
        loop = asyncio.get_event_loop()
        callsign = await loop.run_in_executor(EXECUTOR, _firebase_read_profile_callsign_sync, uid)
        UID_CALLSIGN_CACHE[uid] = callsign
        UID_CALLSIGN_CACHE_TIME[uid] = now
        return callsign
    except Exception as e:
        print(f"⚠️ Не удалось получить callsign для uid {uid}: {e}")
        return UID_CALLSIGN_CACHE.get(uid)


async def get_commander_queue():
    now = datetime.now().timestamp()
    if QUEUE_CACHE['current'] is not None and (now - QUEUE_CACHE['time']) < QUEUE_CACHE_TTL:
        return QUEUE_CACHE['current']
    if not fs_db:
        return QUEUE_CACHE['current'] or []
    try:
        loop = asyncio.get_event_loop()
        current = await loop.run_in_executor(EXECUTOR, _firebase_read_queue_sync)
        QUEUE_CACHE['current'] = current
        QUEUE_CACHE['time'] = now
        return current
    except Exception as e:
        print(f"⚠️ Не удалось получить очередь на командование: {e}")
        return QUEUE_CACHE['current'] or []


async def compute_expected_squad_commanders() -> dict:
    """Считает ожидаемого командира и его заместителя для всех активных
    ротационных мероприятий. На каждую игру назначаются первые ДВА бойца
    очереди, которые отметились «Приду» именно на эту игру и не находятся
    в отпуске. Оба локально перемещаются в конец очереди для расчёта следующих
    мероприятий; Firebase меняется только при подаче отчёта о явке.

    Возвращает {event_id: [командир, заместитель]} (список может содержать
    одного человека, если в очереди подходит только один кандидат).
    Старые event-документы определяются по прежнему image_key.
    """
    events = read_json(EVENTS_FILE, {})
    active_events = [
        (event_id, event) for event_id, event in events.items()
        if event.get('status', 'active') == 'active' and event_has_expected_commander(event)
    ]
    active_events.sort(key=lambda item: item[1].get('start_time', 0))

    queue = await get_commander_queue()
    local_queue = []
    for entry in queue:
        uid = entry.get('uid')
        if not uid:
            continue
        callsign = await get_uid_callsign(uid)
        if callsign:
            local_queue.append(f"{CLAN_TAG}{callsign}")

    vacations = read_json(VACATIONS_FILE, {})
    result = {}
    for event_id, event in active_events:
        accepted = set(await filter_event_eligible_nicknames(
            event.get('accepted', {}).keys(), event
        ))
        event_start_dt = datetime.fromtimestamp(event['start_time'], MSK)
        vacation_set = build_vacation_set_for_date(vacations, event_start_dt)

        selected = []
        # VERTO_KOL не назначается ни основным КО, ни заместителем
        # на мероприятия, которые проходят не в субботу. В субботу
        # ограничение не действует. Дата проверяется по часовому поясу MSK.
        is_saturday_event = event_start_dt.weekday() == 5
        restricted_commander_nickname = f"{CLAN_TAG}VERTO_KOL".strip().casefold()

        # Проходим очередь, пока не найдём двух подходящих бойцов.
        for nickname in list(local_queue):
            if nickname in selected or nickname not in accepted:
                continue
            if nickname.strip().casefold() == restricted_commander_nickname and not is_saturday_event:
                continue
            if nickname.strip().lower() in vacation_set:
                continue
            selected.append(nickname)
            if len(selected) == 2:
                break

        result[event_id] = selected
        # Перемещаем обоих выбранных в конец в порядке назначения:
        # командир, затем заместитель.
        for nickname in selected:
            try:
                local_queue.append(local_queue.pop(local_queue.index(nickname)))
            except ValueError:
                continue

    return result


class MemberIndex:
    """Индекс участников гильдии для O(1)-поиска вместо линейного перебора
    guild.members на каждый вызов (который раньше происходил, в частности,
    внутри find_member_by_nickname на КАЖДЫЙ ник в build_mentions_for_nicknames —
    то есть 26 бойцов в упоминаниях = 26 полных сканов гильдии). Обновляется
    при старте (rebuild) и точечно при join/remove/update конкретного участника."""
    def __init__(self):
        self._by_display: dict[str, discord.Member] = {}
        self._guild: discord.Guild | None = None

    def rebuild(self, guild: discord.Guild):
        # Защита от построения индекса по неполному списку участников —
        # если discord.py в момент вызова ещё не догрузил кэш (например,
        # сразу после реконнекта, до завершения chunk loading), guild.members
        # может содержать заметно меньше человек, чем было в предыдущем
        # индексе. В этом случае старый (более полный) индекс безопаснее
        # сохранить, чем затереть его урезанным — иначе упоминания начинают
        # молча "промахиваться" мимо реальных людей без единой ошибки в логах.
        new_members = {m.display_name: m for m in guild.members}
        if self._by_display and len(new_members) < len(self._by_display) * 0.7:
            print(f"⚠️ MemberIndex.rebuild: новый список участников ({len(new_members)}) "
                  f"заметно меньше предыдущего индекса ({len(self._by_display)}) — "
                  f"сохраняю старый индекс вместо перезаписи урезанным.")
            self._guild = guild
            return
        self._guild = guild
        self._by_display = new_members

    def upsert(self, member: discord.Member):
        # Точечное обновление одного участника (используется в
        # on_member_join/on_member_update) — без полного rebuild.
        self._by_display[member.display_name] = member

    def remove(self, member: discord.Member):
        self._by_display.pop(member.display_name, None)

    def get_exact(self, display_name: str) -> discord.Member | None:
        return self._by_display.get(display_name)

    def get_fuzzy(self, nickname: str) -> discord.Member | None:
        # Fallback на случай расхождения регистра/лишних символов —
        # используется ТОЛЬКО если точное совпадение не найдено.
        needle = nickname.lower()
        for name, member in self._by_display.items():
            if needle in name.lower():
                return member
        return None

    @property
    def guild(self) -> discord.Guild | None:
        return self._guild


member_index = MemberIndex()


async def find_discord_user(nickname: str, thread):
    """Обёртка для обратной совместимости мест, где guild берётся из thread —
    реальный поиск теперь идёт через member_index (O(1))."""
    try:
        if member_index.guild is None:
            member_index.rebuild(thread.guild)
        member = member_index.get_exact(nickname)
        if member:
            return member
        return member_index.get_fuzzy(nickname)
    except Exception as e:
        print(f"Ошибка при поиске пользователя {nickname}: {e}")
        return None


async def find_member_by_nickname(nickname: str):
    """Больше НЕ делает fetch_channel(VACATION_CHANNEL_ID) ради guild —
    это был лишний HTTP-запрос на КАЖДЫЙ вызов. guild уже закэширован
    в member_index при старте бота."""
    try:
        member = member_index.get_exact(nickname)
        if member:
            return member
        return member_index.get_fuzzy(nickname)
    except Exception as e:
        print(f"Ошибка поиска участника: {e}")
        return None

async def filter_event_eligible_nicknames(nicknames, event: dict) -> list:
    """Оставляет только игроков, имеющих обязательную роль мероприятия.
    Для проектных событий это роль соответствующего проекта, для «vylazka» —
    «Вылазки ArmA». Для остальных мероприятий возвращает исходный список."""
    requirement = get_event_required_role(event)
    if requirement is None:
        return list(nicknames)

    role_id, role_name = requirement
    if not role_id:
        print(
            f"⚠️ Не задан ID требуемой роли «{role_name}» для image_key="
            f"'{event.get('image_key')}' — игроки исключены из списков."
        )
        return []

    eligible = []
    for nickname in nicknames:
        member = await find_member_by_nickname(nickname)
        if member_has_event_required_role(member, event):
            eligible.append(nickname)
    return eligible

async def try_dm_member(member, text: str, context: str = "") -> bool:
    """Отправляет личное сообщение с тихим fallback: если ЛС у пользователя
    закрыты (discord.Forbidden) или он недоступен — просто логирует
    предупреждение, не прерывая вызывающий код. Единая точка для всех
    точечных ЛС-уведомлений бойцам (дисциплина, отпуска, отыгрыши, награды,
    результаты проверки)."""
    if not member:
        return False
    try:
        await member.send(text)
        return True
    except discord.Forbidden:
        print(f"ℹ️ Не удалось отправить ЛС {getattr(member, 'display_name', member)}"
              f"{f' ({context})' if context else ''}: личные сообщения закрыты.")
    except Exception as e:
        print(f"⚠️ Ошибка отправки ЛС {getattr(member, 'display_name', member)}"
              f"{f' ({context})' if context else ''}: {e}")
    return False


async def send_chunked(thread, text, user_name="") -> list:
    """Возвращает список ID отправленных сообщений (нужно для последующего удаления)."""
    ids = []
    if not text:
        return ids
    chunk_size = 1800
    if len(text) <= chunk_size:
        msg = await thread.send(text)
        ids.append(msg.id)
        await asyncio.sleep(0.5)
        return ids
    chunks = [text[i:i + chunk_size] for i in range(0, len(text), chunk_size)]
    for chunk in chunks:
        try:
            msg = await thread.send(chunk)
            ids.append(msg.id)
            await asyncio.sleep(0.5)
        except Exception as e:
            print(f"Ошибка при отправке части: {e}")
            raise
    return ids


# ============== ПОСТРОЕНИЕ ТЕКСТОВ ==============

# es("Это автоматическая проверка бойцов на **соответствие требованиям членства в клане** — всех, кто не в отпуске. Проводится 1 раз в неделю по субботам в 12:00 по МСК."),
# es("Игнорирование результатов проверки приведёт к **назначению дисциплинарных взысканий**."),
# es("Дисциплинарные взыскания не накладываются на бойцов в течение 1 месяца после вступления в клан."), "",
# es(f"📅 Проверка от {current_time.strftime('%d.%m.%Y %H:%M')} МСК"), " ",

def build_intro_lines(current_time: datetime) -> list:
    return [
        es("🔔 **Итоговая проверка бойцов**"), "",
        es("Это последняя автоматическая проверка всех бойцов на **соответствие требованиям членства в клане** — даже тех, кто в отпуске. Больше невозможно вступить в клан, не выполнив все эти требования. Исходим из того, что проверки больше никогда не будут проводиться. Это всегда занимало много нашего времени, чтобы эта функция могла работать каждую неделю, но, при всем уважении к тем, кто в клане давно, мы больше не можем этим заниматься. Возможно, нам не удалось донести важность прохождения регистрации, указания правильного позывного на проектах или подтверждения контактных данных. Мы каждую неделю просили об исправлении проблем с регистрацией как минимум 16 недель — с 26 июля 2026 года. Мы писали и здесь, и в личных сообщениях — и от имени бота, и с личных аккаунтов. Мы всегда с вами говорили об этом. Мы в очередной раз недавно посвятили этому большую часть встречи на всеклановом собрании. Далее последуют выговоры в ручном формате — вплоть до исключения, о чём мы неоднократно предупреждали. Если вы не знаете, для чего это нужно, или если у вас есть категорическое отторжение к требованиям членства в клане, предлагаем вам связаться с нами, чтобы обсудить это индивидуально. Если вы находитесь в отпуске, к вам это применяется по завершении отпуска. Мы всегда были максимально лояльными к нашим бойцам в этих вопросах и остаёмся такими. Надеемся на понимание."),
        es(f"📅 Проверка от {current_time.strftime('%d.%m.%Y %H:%M')} МСК"), " ",
    ]


def build_intro_message(current_time: datetime) -> str:
    return "\n".join(build_intro_lines(current_time))


def build_user_message(discord_user, issues: list) -> str:
    red_issues = [i for i in issues if i['severity'] == 'red']
    yellow_issues = [i for i in issues if i['severity'] == 'yellow']
    parts = [f"👤 **{discord_user.mention}**", ""]
    def issue_line(issue):
        text = issue['text'].strip()
        if not text:
            text = f"({issue['column']})"
        return f"* {text}"
    if red_issues:
        parts.append(es("🔴 **Критические проблемы:**"))
        for issue in red_issues:
            parts.append(issue_line(issue))
        parts.append("")
    if yellow_issues:
        parts.append(es("🟡 **Значимые проблемы:**"))
        for issue in yellow_issues:
            parts.append(issue_line(issue))
        parts.append("")
    return "\n".join(parts).strip("\n")


#    parts = [es("🔍 **По результатам автоматической проверки у вас найдены следующие проблемы:**"), ""]
#    parts.append(es("⚠️ Пожалуйста, исправьте их как можно скорее — игнорирование приведёт к дисциплинарному взысканию."))

def build_user_message_dm(issues: list) -> str:
    """Тот же список проблем, что и build_user_message, но без упоминания
    (в ЛС упоминать самого получателя бессмысленно) — для дублирования
    результатов проверки в личные сообщения."""
    red_issues = [i for i in issues if i['severity'] == 'red']
    yellow_issues = [i for i in issues if i['severity'] == 'yellow']
    parts = [es("🔍 **По результатам итоговой автоматической проверки у вас найдены следующие проблемы:**"), ""]

    def issue_line(issue):
        text = issue['text'].strip()
        if not text:
            text = f"({issue['column']})"
        return f"* {text}"

    if red_issues:
        parts.append(es("🔴 **Критические проблемы:**"))
        for issue in red_issues:
            parts.append(issue_line(issue))
        parts.append("")
    if yellow_issues:
        parts.append(es("🟡 **Значимые проблемы:**"))
        for issue in yellow_issues:
            parts.append(issue_line(issue))
        parts.append("")
    parts.append(es("⚠️ Это последняя автоматическая проверка всех бойцов на **соответствие требованиям членства в клане** — даже тех, кто в отпуске. Больше невозможно вступить в клан, не выполнив все эти требования. Исходим из того, что проверки больше никогда не будут проводиться. Это всегда занимало много нашего времени, чтобы эта функция могла работать каждую неделю, но, при всем уважении к тем, кто в клане давно, мы больше не можем этим заниматься. Возможно, нам не удалось донести важность прохождения регистрации, указания правильного позывного на проектах или подтверждения контактных данных. Мы каждую неделю просили об исправлении проблем с регистрацией как минимум 16 недель — с 26 июля 2026 года. Мы писали и здесь, и в личных сообщениях — и от имени бота, и с личных аккаунтов. Мы всегда с вами говорили об этом. Мы в очередной раз недавно посвятили этому большую часть встречи на всеклановом собрании. Далее последуют выговоры в ручном формате — вплоть до исключения, о чём мы неоднократно предупреждали. Если вы не знаете, для чего это нужно, или если у вас есть категорическое отторжение к требованиям членства в клане, предлагаем вам связаться с нами, чтобы обсудить это индивидуально. Если вы находитесь в отпуске, к вам это применяется по завершении отпуска. Мы всегда были максимально лояльными к нашим бойцам в этих вопросах и остаёмся такими. Надеемся на понимание."))
    return "\n".join(parts).strip("\n")

def _load_check_history() -> dict:
    return load_json(CHECK_HISTORY_FILE, {})


def _increment_check_history(user_ids: list):
    """Увеличивает счётчик 'сколько раз этого бойца уже фиксировали с
    проблемами регистрации' — НЕЗАВИСИМО от того, нажималась ли кнопка
    взыскания. Именно этот счётчик определяет, появится ли кнопка на
    СЛЕДУЮЩЕЙ проверке (начиная с 3-й фиксации, т.е. когда prior >= 2)."""
    if not user_ids:
        return
    history = load_json(CHECK_HISTORY_FILE, {})
    now_iso = datetime.now(MSK).isoformat()
    for uid in user_ids:
        key = str(uid)
        entry = history.get(key, {'times_flagged': 0})
        entry['times_flagged'] = entry.get('times_flagged', 0) + 1
        entry['last_flagged_at'] = now_iso
        history[key] = entry
    save_json(CHECK_HISTORY_FILE, history)


def parse_join_date_for_check(raw: str):
    """Разбирает столбец 'Дата вступления в клан': либо 'ДД.ММ.ГГГГ', либо
    произвольная строка вида 'До 2026 года' (трактуется как заведомо давняя
    дата — условие '>= 30 дней в клане' в любом случае выполняется).
    Возвращает datetime с tzinfo (MSK) либо None, если распознать не удалось."""
    raw = (raw or '').strip()
    if not raw:
        return None
    if raw.lower().startswith('до'):
        return MSK.localize(datetime(2000, 1, 1))
    try:
        return MSK.localize(datetime.strptime(raw, '%d.%m.%Y'))
    except Exception:
        return None

async def check_spreadsheet() -> bool:
    """Возвращает True при успешном завершении (независимо от того,
    нашлись проблемы или нет), False — при сбое (используется вызывающим
    кодом scheduled_check_spreadsheet для корректной пометки слота)."""
    if check_lock.locked():
        return False
    async with check_lock:
        try:
            if not gc:
                return False

            # Отмечаем ISO-неделю, на которую пришёлся этот прогон — неважно,
            # ручной он или плановый. Используется scheduled_check_spreadsheet
            # ниже, чтобы не дублировать проверку в течение одной и той же
            # недели, если ручная проверка уже прошла раньше планового времени.
            await mark_check_week_done(datetime.now(MSK))

            thread = await client.fetch_channel(THREAD_ID)

            loop = asyncio.get_running_loop()
            sheet = await loop.run_in_executor(EXECUTOR, _open_worksheet_sync, SPREADSHEET_URL, SHEET_NAME)
            # Диапазон расширен до колонки K — там теперь читается
            # 'Дата вступления в клан' (см. JOIN_DATE_COLUMN).
            data_with_colors = await get_sheet_data_with_colors(sheet, 'A1:L35')
            if not data_with_colors or len(data_with_colors) < 2:
                print("⚠️ Проверка бойцов: Google Sheets вернул пустые/неполные данные — публикация отменена, старый отчёт сохранён.")
                return False

            headers = [cell['value'] for cell in data_with_colors[0]]
            rows = data_with_colors[1:]
            current_time = datetime.now(MSK)

            # Единый отпускной фильтр для ВСЕХ способов запуска check_spreadsheet():
            # планировщик, кнопка админ-панели и команда !check.
            if SPREADSHEET_CHECK_VACATION_FILTER_ENABLED:
                vacation_set = build_active_vacation_set(
                    load_json(VACATIONS_FILE, {}), current_time
                )
            else:
                vacation_set = set()

            join_date_idx = headers.index(JOIN_DATE_COLUMN) if JOIN_DATE_COLUMN in headers else None

            user_issues = {}
            users_not_found = []
            nickname_by_user = {}
            join_date_raw_by_user = {}

            for row in rows:
                raw_nickname = ''
                if NICKNAME_COLUMN in headers:
                    nick_idx = headers.index(NICKNAME_COLUMN)
                    if nick_idx < len(row):
                        raw_nickname = row[nick_idx]['value'].strip()
                nickname = extract_nickname(raw_nickname)
                if not nickname:
                    continue
                if nickname.strip().lower() in vacation_set:
                    continue

                join_date_raw = ''
                if join_date_idx is not None and join_date_idx < len(row):
                    join_date_raw = row[join_date_idx]['value'].strip()

                issues = []
                for col_name in COLUMNS_TO_CHECK:
                    if col_name in headers:
                        col_idx = headers.index(col_name)
                        if col_idx < len(row):
                            cell_data = row[col_idx]
                            color = get_color_category(cell_data['bg'])
                            if color in ['red', 'yellow']:
                                issues.append({'column': col_name, 'text': cell_data['value'].strip(), 'severity': color})

                # Проверка подтверждения почты — источник Firebase, а не
                # таблица. None означает "профиля на сайте не найдено" —
                # в этом случае проблему не добавляем (это отдельная история,
                # уже покрытая проверкой "Сайт клана (без клантега)").
                if USE_FIREBASE_BACKEND:
                    email_verified = await get_email_verified_status(nickname)
                    if email_verified is False:
                        issues.append({
                            'column': 'Подтверждение почты',
                            'text': 'Не подтверждена электронная почта на сайте клана',
                            'severity': 'red'
                        })

                if issues:
                    discord_user = await find_discord_user(nickname, thread)
                    if discord_user:
                        user_issues[discord_user] = issues
                        nickname_by_user[discord_user.id] = nickname
                        join_date_raw_by_user[discord_user.id] = join_date_raw
                    else:
                        users_not_found.append(nickname)

            # Данные готовы и корректны — теперь можно безопасно удалить
            # старый отчёт (мы точно знаем, что новый будет опубликован).
            prev = load_json(CHECK_MESSAGES_FILE, {})
            for msg_id in prev.get('message_ids', []):
                try:
                    old_msg = await thread.fetch_message(msg_id)
                    await old_msg.delete()
                except Exception:
                    pass

            check_history = _load_check_history()
            new_message_ids = []
            button_targets = {}

            if user_issues or users_not_found:
                intro = build_intro_message(current_time)
                if len(intro) <= EXPECTED_INTRO_MAX_LEN:
                    new_message_ids += await send_chunked(thread, intro, "вводное сообщение")

                for discord_user, issues in user_issues.items():
                    user_msg = build_user_message(discord_user, issues)
                    new_message_ids += await send_chunked(thread, user_msg, discord_user.display_name)
                    await try_dm_member(discord_user, build_user_message_dm(issues), context="результаты проверки бойцов")

                    # === Кнопка "Подтвердить неоднократное нарушение" ===
                    nickname = nickname_by_user.get(discord_user.id)
                    join_date_raw = join_date_raw_by_user.get(discord_user.id, '')
                    prior_flags = check_history.get(str(discord_user.id), {}).get('times_flagged', 0)
                    join_date_dt = parse_join_date_for_check(join_date_raw)
                    days_in_clan_ok = bool(join_date_dt) and (current_time - join_date_dt).days >= MIN_DAYS_IN_CLAN_FOR_IGNORING_BUTTON
                    show_button = bool(nickname) and prior_flags >= MIN_PRIOR_FLAGS_FOR_IGNORING_BUTTON and days_in_clan_ok

                    if show_button:
                        btn_msg = await thread.send(
                            content=f"{discord_user.mention}\n\n" +
                                    es("⚠️ Этот боец уже неоднократно предупреждался о проблемах с регистрацией "
                                       "и состоит в клане достаточно долго."),
                            view=IgnoringCommandButtonView()
                        )
                        new_message_ids.append(btn_msg.id)
                        button_targets[str(btn_msg.id)] = {'discord_user_id': discord_user.id, 'nickname': nickname}
                        await asyncio.sleep(0.5)

                if users_not_found:
                    not_found_msg = ("\n\n" + es("⚠️ **Не удалось найти в Discord:**\n") + ", ".join(users_not_found))
                    new_message_ids += await send_chunked(thread, not_found_msg, "список ненайденных")

                print(f"✅ Проверка бойцов опубликована: {len(user_issues)} с проблемами, "
                      f"{len(users_not_found)} не найдено в Discord, {len(new_message_ids)} сообщений отправлено, "
                      f"{len(button_targets)} кнопок взыскания показано.")
            else:
                print("✅ Проверка бойцов выполнена: проблем не обнаружено, публикация не потребовалась.")

            async with _check_write_lock:
                save_json(CHECK_MESSAGES_FILE, {
                    'message_ids': new_message_ids, 'thread_id': THREAD_ID, 'button_targets': button_targets
                })

            _increment_check_history([u.id for u in user_issues.keys()])
            return True
        except Exception as e:
            print(f"Ошибка при проверке: {e}")
            return False


async def scheduled_check_spreadsheet():
    """Обёртка над check_spreadsheet исключительно для планировщика.
    Защищает от повторного постинга, если по какой-то причине окажется
    запущено больше одного процесса бота одновременно.

    Дополнительно: если на ТЕКУЩЕЙ ISO-неделе проверка уже выполнялась
    ВРУЧНУЮ (через кнопку в админ-панели или команду !check) — плановый
    еженедельный запуск пропускается целиком, повторная проверка состоится
    только на следующей неделе (см. mark_check_week_done/get_last_check_week).

    ВАЖНО: слот помечается выполненным ТОЛЬКО ПОСЛЕ успешного завершения
    check_spreadsheet(). Раньше слот помечался ДО вызова — если проверка
    падала (например, Google API был временно недоступен), следующая
    попытка была возможна только через 2 суток (следующий плановый запуск),
    а не при ближайшей возможности."""
    now = datetime.now(MSK)

    current_week = _iso_week_key(now)
    if get_last_check_week() == current_week:
        print(f"ℹ️ Проверка бойцов за неделю {current_week} уже была выполнена вручную — "
              f"плановый еженедельный запуск пропущен.")
        return

    slot_key = now.strftime('%Y-%m-%d %H:%M')
    last = load_json(LAST_SCHEDULED_CHECK_FILE, {})
    if last.get('slot') == slot_key and last.get('status') == 'completed':
        print(f"⚠️ Плановая проверка для {slot_key} уже выполнена (PID {last.get('pid')}), пропускаю дубль.")
        return

    success = await check_spreadsheet()

    if success:
        save_json(LAST_SCHEDULED_CHECK_FILE, {
            'slot': slot_key, 'pid': os.getpid(), 'at': now.isoformat(), 'status': 'completed'
        })
    else:
        # Не помечаем слот как 'completed' — при следующем срабатывании
        # (например, ручном или через APScheduler misfire) попытка
        # повторится, а не будет отложена на 2 суток.
        print(f"⚠️ Плановая проверка для {slot_key} завершилась неуспехом, слот НЕ помечен выполненным — будет предпринята повторная попытка.")
        save_json(LAST_SCHEDULED_CHECK_FILE, {
            'slot': slot_key, 'pid': os.getpid(), 'at': now.isoformat(), 'status': 'failed'
        })

# ============== РАБОТА С ДАННЫМИ ==============

_FIRESTORE_CACHE = {}
_FIRESTORE_CACHE_LOCK = threading.Lock()

BACKUP_SAFETY_DIR = os.path.join(BASE_DIR, 'backups')


def _firestore_doc_ref(doc_name):
    return fs_db.collection('botData').document(doc_name)


def _firestore_read_sync(doc_name):
    """Синхронное чтение (выполняется в EXECUTOR, не блокирует event loop)."""
    doc_ref = _firestore_doc_ref(doc_name)
    snap = doc_ref.get()
    if snap.exists:
        return (snap.to_dict() or {}).get('data', {})
    return {}


def _firestore_write_sync(doc_name, data):
    """Синхронная запись (выполняется в EXECUTOR, не блокирует event loop).

    ВАЖНО: раньше исключение глушилось ЗДЕСЬ (try/except с print) — из-за
    этого вызывающий код (OrderedFirestoreWriter._flush_one) НИКОГДА не
    видел ошибку и всегда считал запись успешной, даже если она реально
    провалилась. Это делало мёртвой всю логику ретрая/возврата данных
    в _pending при сбое. Теперь исключение пробрасывается наверх —
    логирование и решение о повторной попытке теперь на стороне writer'а."""
    if not fs_db:
        raise RuntimeError("Firebase не инициализирован")
    doc_ref = _firestore_doc_ref(doc_name)
    doc_ref.set({'data': data, 'updatedAt': firestore.SERVER_TIMESTAMP})

class OrderedFirestoreWriter:
    """Гарантирует ПОРЯДОК записи для каждого документа отдельно и
    схлопывает (coalesce) быстро следующие друг за другом изменения одного
    и того же doc_name — если за короткое окно submit() вызван несколько
    раз для одного документа, реальная запись в Firestore произойдёт
    только ОДИН РАЗ с последним переданным состоянием.

    ВАЖНО (drain-цикл): раньше _flush_one делал ОДИН pop() и завершался.
    Если submit() вызывался повторно ПОКА шла запись предыдущей версии
    (task ещё не done()) — новая версия зависала в _pending и могла
    остаться неотправленной в Firebase НАВСЕГДА (до следующего случайного
    submit того же документа). При рестарте бота кэш откатывался бы
    к устаревшей версии из облака. Теперь _flush_one работает в цикле:
    после записи снова проверяет _pending и, если там появилось что-то
    новое, пишет и это тоже — гарантированно "выгребает" очередь до пуста."""
    def __init__(self, debounce: float = 0.5):
        self._debounce = debounce
        self._pending: dict[str, dict] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    def submit(self, doc_name: str, data: dict):
        # Кладём КОПИЮ — вызывающий код (save_json) может продолжить
        # использовать словарь после submit(), и без copy.deepcopy
        # в Firebase мог бы улететь не тот снимок, что был на момент вызова.
        self._pending[doc_name] = copy.deepcopy(data)
        if doc_name not in self._tasks or self._tasks[doc_name].done():
            self._tasks[doc_name] = asyncio.create_task(self._flush_one(doc_name))

    async def _flush_one(self, doc_name: str):
        lock = self._locks.setdefault(doc_name, asyncio.Lock())
        async with lock:
            await asyncio.sleep(self._debounce)
            while True:
                data = self._pending.pop(doc_name, None)
                if data is None:
                    return

                loop = asyncio.get_running_loop()
                write_succeeded = False
                for attempt in range(3):
                    try:
                        await loop.run_in_executor(EXECUTOR, _firestore_write_sync, doc_name, data)
                        write_succeeded = True
                        break
                    except Exception as e:
                        if attempt == 2:
                            print(f"❌ Запись в Firebase ({doc_name}) не удалась после 3 попыток: {e}")
                        else:
                            await asyncio.sleep(1 * (attempt + 1))

                if not write_succeeded:
                    # Транзиентный сбой Firestore — возвращаем данные в
                    # очередь (если их там ещё нет более свежей версии),
                    # чтобы они не потерялись безвозвратно. Раньше
                    # _firestore_write_sync сама глушила исключение, из-за
                    # чего этот except никогда не срабатывал, и провалившаяся
                    # запись молча считалась успешной.
                    self._pending.setdefault(doc_name, data)
                    return

                if doc_name not in self._pending:
                    return

    async def flush_document(self, doc_name: str, timeout: float = 15.0) -> bool:
        """Дожидается успешной записи одного документа; False при таймауте/ошибке."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            task = self._tasks.get(doc_name)
            if task is None or task.done():
                return doc_name not in self._pending
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
            except asyncio.TimeoutError:
                return False
            except Exception:
                return False

    async def flush(self, timeout: float = 15.0):
        """Дожидается, пока ВСЕ отложенные записи будут выгружены —
        вызывается перед принудительным перезапуском/остановкой бота,
        чтобы не потерять данные, всё ещё сидящие в debounce-паузе
        (EXECUTOR.shutdown сам по себе их не ждёт, так как задачи этого
        writer'а могут быть ещё внутри asyncio.sleep, а не в пуле потоков)."""
        deadline = asyncio.get_running_loop().time() + timeout
        while self._pending or any(not t.done() for t in self._tasks.values()):
            if asyncio.get_running_loop().time() > deadline:
                print(f"⚠️ OrderedFirestoreWriter.flush(): таймаут {timeout}с, часть записей могла не завершиться.")
                return
            await asyncio.sleep(0.1)


firestore_writer = OrderedFirestoreWriter(debounce=0.5)

def _write_local_backup_sync(filename, data):
    """Пишет резервную JSON-копию на диск АТОМАРНО: сначала во временный
    файл в той же папке, затем os.replace(). Суффикс временного файла
    включает не только PID, но и уникальный случайный хвост — раньше
    два ПАРАЛЛЕЛЬНЫХ вызова этой функции для ОДНОГО И ТОГО ЖЕ filename
    (из разных потоков EXECUTOR, где PID один и тот же на весь процесс)
    использовали один и тот же временный путь и могли повредить содержимое
    друг друга при записи — а именно этот файл служит аварийным бэкапом на
    случай недоступности Firebase, повреждённым он быть не должен."""
    tmp_path = f"{filename}.tmp_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, filename)
    except Exception as e:
        print(f"⚠️ Не удалось записать резервную копию '{filename}': {e}")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass



def _read_local_backup_sync(filename, default):
    if not os.path.exists(filename):
        return default
    try:
        with open(filename, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        print(f"⚠️ Не удалось прочитать резервную копию '{filename}': {e}")
        return default


def _data_size(data) -> int:
    if isinstance(data, dict):
        return len(data)
    if isinstance(data, list):
        return len(data)
    return 0 if data in (None, {}, []) else 1


def _is_suspicious_wipe(old_data, new_data) -> bool:
    """Эвристика 'подозрительного' массового стирания: было заметное
    количество записей, стало пусто (или почти пусто) за один вызов.
    НЕ блокирует запись (админ мог реально удалить всё намеренно —
    например, удалить последнее мероприятие), но включает создание
    защитного снапшота ПЕРЕД перезаписью, чтобы данные можно было
    восстановить вручную при ошибке. Порог old_size >= 3 нужен, чтобы
    не создавать лишний шум на естественных 'опустошениях' вроде
    закрытия последней временной голосовой комнаты (0-2 штуки — норма)."""
    old_size = _data_size(old_data)
    new_size = _data_size(new_data)
    if old_size < 3:
        return False
    if new_size == 0:
        return True
    if new_size < old_size * 0.2:
        return True
    return False


def _save_wipe_safety_snapshot_sync(doc_name, old_data):
    """Сохраняет 'слепок' данных ПЕРЕД подозрительным массовым стиранием —
    и в отдельную коллекцию Firebase (botData_safety), и локально на диск
    (backups/{doc_name}_wipe_TIMESTAMP.json). Это чисто аварийная копия
    для ручного восстановления, в обычном чтении она не участвует."""
    timestamp = datetime.now(MSK).strftime('%Y%m%d_%H%M%S')
    if fs_db:
        try:
            fs_db.collection('botData_safety').document(f"{doc_name}_{timestamp}").set({
                'data': old_data, 'savedAt': firestore.SERVER_TIMESTAMP, 'reason': 'suspicious_wipe'
            })
        except Exception as e:
            print(f"⚠️ Не удалось сохранить защитный снапшот в Firebase для '{doc_name}': {e}")
    try:
        os.makedirs(BACKUP_SAFETY_DIR, exist_ok=True)
        snapshot_path = os.path.join(BACKUP_SAFETY_DIR, f"{doc_name}_wipe_{timestamp}.json")
        with open(snapshot_path, 'w', encoding='utf-8') as f:
            json.dump(old_data, f, indent=2, ensure_ascii=False)
        print(f"🛟 Обнаружено подозрительное массовое удаление данных в '{doc_name}' — "
              f"создан защитный снапшот: {snapshot_path}")
    except Exception as e:
        print(f"⚠️ Не удалось сохранить локальный защитный снапшот для '{doc_name}': {e}")


async def load_all_firebase_data():
    """Загружает все данные бота из Firebase в память при старте
    (только в режиме DATA_BACKEND='firebase'). Если чтение конкретной
    коллекции не удалось (сетевая ошибка и т.п.) — НЕ считаем её пустой,
    а подстраховываемся локальным бэкап-файлом (если он есть), чтобы
    не потерять реальные данные и случайно не затереть их где-то ниже."""
    if not USE_FIREBASE_BACKEND:
        print("ℹ️ DATA_BACKEND='json' — работаю напрямую с локальными JSON-файлами, Firebase не используется.")
        return
    if not fs_db:
        print("⚠️ Firebase не инициализирован — данные бота НЕ будут сохраняться в облако!")
        return
    loop = asyncio.get_event_loop()
    for local_name, doc_name in FIREBASE_DATA_MAP.items():
        try:
            data = await loop.run_in_executor(EXECUTOR, _firestore_read_sync, doc_name)
            with _FIRESTORE_CACHE_LOCK:
                _FIRESTORE_CACHE[local_name] = data
            # Зеркалируем актуальное состояние Firebase в локальный бэкап,
            # чтобы бэкап был свежим даже если сегодня никто ничего не сохранял.
            await loop.run_in_executor(EXECUTOR, _write_local_backup_sync, local_name, data)
        except Exception as e:
            print(f"❌ Ошибка загрузки '{doc_name}' из Firebase: {e}")
            fallback = await loop.run_in_executor(EXECUTOR, _read_local_backup_sync, local_name, None)
            if fallback is not None:
                print(f"🛟 Использую локальный бэкап '{local_name}' вместо недоступных данных Firebase.")
                with _FIRESTORE_CACHE_LOCK:
                    _FIRESTORE_CACHE[local_name] = fallback
            else:
                print(f"⚠️ Локальный бэкап для '{local_name}' тоже не найден — коллекция будет считаться пустой.")
                with _FIRESTORE_CACHE_LOCK:
                    _FIRESTORE_CACHE[local_name] = {}
    print(f"✅ Данные бота загружены из Firebase ({len(FIREBASE_DATA_MAP)} коллекций), локальные бэкапы синхронизированы.")


def load_json(filename, default=None):
    """Читает данные С ГАРАНТИЕЙ безопасности мутации — возвращает
    ГЛУБОКУЮ КОПИЮ. Используй эту функцию, если собираешься менять
    результат и сохранять его обратно через save_json()."""
    if default is None:
        default = {}
    if filename not in FIREBASE_DATA_MAP:
        if not os.path.exists(filename):
            return default
        try:
            with open(filename, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return default

    if not USE_FIREBASE_BACKEND:
        return _read_local_backup_sync(filename, default)

    with _FIRESTORE_CACHE_LOCK:
        cached = _FIRESTORE_CACHE.get(filename)
    if cached is None:
        return default
    return copy.deepcopy(cached)


def read_json(filename, default=None):
    """Читает данные БЕЗ глубокого копирования — быстрее load_json(), но
    вызывающий код НЕ ДОЛЖЕН мутировать результат (и тем более передавать
    его в save_json()). Предназначена для чисто читающих путей, которые
    вызываются очень часто (например, поиск мероприятия по message_id на
    каждый клик кнопки) — там deepcopy всего словаря событий на каждый
    вызов был измеримо лишней нагрузкой при отсутствии реальной мутации."""
    if default is None:
        default = {}
    if filename not in FIREBASE_DATA_MAP or not USE_FIREBASE_BACKEND:
        # Для JSON-режима/локальных файлов гарантий по неизменности объекта
        # в памяти всё равно нет (каждый вызов читает диск заново) — просто
        # делегируем в load_json().
        return load_json(filename, default)

    with _FIRESTORE_CACHE_LOCK:
        cached = _FIRESTORE_CACHE.get(filename)
    return cached if cached is not None else default


def save_json(filename, data):
    if filename not in FIREBASE_DATA_MAP:
        _write_local_backup_sync(filename, data)  # теперь тоже атомарная запись
        return

    if not USE_FIREBASE_BACKEND:
        # РЕЖИМ JSON: пишем напрямую на диск, Firebase не трогаем вообще.
        _write_local_backup_sync(filename, data)
        return

    # РЕЖИМ FIREBASE: сразу обновляем кэш (для мгновенной консистентности
    # внутри процесса), затем в фоне (через EXECUTOR, не блокируя event loop)
    # пишем и в Firebase, и зеркальный бэкап на диск.
    doc_name = FIREBASE_DATA_MAP[filename]
    with _FIRESTORE_CACHE_LOCK:
        old_data = _FIRESTORE_CACHE.get(filename)
        _FIRESTORE_CACHE[filename] = copy.deepcopy(data)

    if _is_suspicious_wipe(old_data, data):
        try:
            EXECUTOR.submit(_save_wipe_safety_snapshot_sync, doc_name, old_data)
        except Exception as e:
            print(f"❌ Не удалось запланировать защитный снапшот для '{doc_name}': {e}")

    if fs_db:
        # Раньше запись шла напрямую через EXECUTOR.submit(...) — при частых
        # последовательных изменениях ОДНОГО И ТОГО ЖЕ документа порядок
        # выполнения в пуле потоков не гарантирован, и более старая запись
        # теоретически могла завершиться позже новой, перезаписав в облаке
        # актуальное состояние устаревшим. firestore_writer гарантирует
        # порядок и схлопывает промежуточные версии одного документа
        # (пишется только САМОЕ ПОСЛЕДНЕЕ состояние на момент реальной записи).
        firestore_writer.submit(doc_name, data)

    try:
        EXECUTOR.submit(_write_local_backup_sync, filename, data)
    except Exception as e:
        print(f"⚠️ Не удалось запланировать резервную запись '{filename}': {e}")

# ============== ОДНОРАЗОВАЯ РАССЫЛКА УЧАСТНИКАМ ==============

TECH_WARNING_EXCLUDED_ROLE_IDS = {
    1284456321005129778,
    1548661262894895104,
    1557399397753557033,
}
TECH_WARNING_ALLOWED_NICK_TAGS = {"en-y", "en-yr"}
TECH_WARNING_ONLINE_STATUSES = {
    discord.Status.online,
    discord.Status.idle,
    discord.Status.dnd,
}
TECH_WARNING_PANEL_TEXT = (
    "## 📣 Панель рассылки\n"
    "Здесь запускается рассылка через личные сообщения для тех, кто не состоит в клане.\n"
    "Перед запуском бот покажет предварительный список и попросит подтверждение.\n"
    "\n"
    "**Наблюдавшиеся онлайн** — участники, которых бот хотя бы раз наблюдал онлайн "
    "с момента включения трекера; новые наблюдаемые онлайн-участники добавляются "
    "в активную кампанию.\n"
    "**Не наблюдались онлайн** — участники, которых трекер ещё ни разу не видел "
    "в сети."
)
TECH_WARNING_STATE = {}
_TECH_WARNING_STATE_READY = False
_TECH_WARNING_WORKER_TASK = None
_TECH_WARNING_GUILD_ID = None


def _tech_warning_default_state():
    return {
        "online_seen": {},
        "competitor_ids": [],
        "notice_deliveries": {},
        "campaign": None,
        "campaign_history": [],
        "panel_message_id": None,
        "daily_throttle": {
            "date": None,
            "limit": None,
            # used_count — зарезервированные слоты. Неизвестная отправка
            # после сбоя тоже занимает слот, чтобы не превысить дневной максимум.
            "used_count": 0,
            "sent_count": 0,
            # Сохраняется между перезапусками и не сбрасывается в полночь.
            "next_send_at": None,
        },
    }


def _tech_warning_save_state():
    save_json(TECH_WARNING_STATE_FILE, TECH_WARNING_STATE)


def _tech_warning_write_local_backup_sync(snapshot: dict) -> bool:
    """Независимо от EXECUTOR создаёт атомарный локальный backup снимка состояния."""
    tmp_path = f"{TECH_WARNING_STATE_FILE}.tech_tmp_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(snapshot, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, TECH_WARNING_STATE_FILE)
        return True
    except Exception as exc:
        print(f"❌ Не удалось надёжно сохранить локальное состояние рассылки: {exc}")
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        return False


async def _tech_warning_persist_state_durable() -> bool:
    """Блокирует DM, пока отметка sending не сохранена в надёжном хранилище."""
    doc_name = FIREBASE_DATA_MAP.get(TECH_WARNING_STATE_FILE)
    if USE_FIREBASE_BACKEND:
        if not fs_db or not doc_name:
            print("⚠️ Отправка рассылки заблокирована: Firebase-хранилище не инициализировано.")
            return False
        saved = await firestore_writer.flush_document(doc_name, timeout=15.0)
        if not saved:
            print("⚠️ Отправка рассылки приостановлена: состояние не удалось подтвердить в Firestore.")
        return saved
    loop = asyncio.get_running_loop()
    snapshot = copy.deepcopy(TECH_WARNING_STATE)
    return await loop.run_in_executor(EXECUTOR, _tech_warning_write_local_backup_sync, snapshot)


def _tech_warning_initialize_state():
    """Загружает отдельное состояние и восстанавливает безопасные статусы после рестарта."""
    global TECH_WARNING_STATE, _TECH_WARNING_STATE_READY
    state = load_json(TECH_WARNING_STATE_FILE, _tech_warning_default_state())
    if not isinstance(state, dict):
        state = _tech_warning_default_state()
    defaults = _tech_warning_default_state()
    for key, value in defaults.items():
        state.setdefault(key, copy.deepcopy(value))

    # Если процесс оборвался во время HTTP-запроса, нельзя угадывать,
    # дошло ли сообщение. Такие адресаты переводятся в unknown и не повторяются.
    deliveries = state.setdefault("notice_deliveries", {})
    recovered_inflight = False
    for notice_hash, per_user in list(deliveries.items()):
        if not isinstance(per_user, dict):
            deliveries[notice_hash] = {}
            continue
        for user_id, record in list(per_user.items()):
            if isinstance(record, dict) and record.get("status") == "sending":
                recovered_inflight = True
                record["status"] = "unknown"
                record["updated_at"] = datetime.now().astimezone().isoformat()

    campaign = state.get("campaign")
    if isinstance(campaign, dict):
        recipients = campaign.setdefault("recipients", {})
        for user_id, record in recipients.items():
            if isinstance(record, dict) and record.get("status") == "sending":
                recovered_inflight = True
                record["status"] = "unknown"
                record["reason"] = "Процесс перезапустился во время отправки; проверьте вручную."
                record["updated_at"] = datetime.now().astimezone().isoformat()
        if campaign.get("status") == "running":
            has_queue = any(
                isinstance(record, dict) and record.get("status") == "queued"
                for record in recipients.values()
            )
            if not has_queue and campaign.get("mode") == "online":
                campaign["status"] = "waiting_online"
            elif not has_queue and campaign.get("mode") == "offline":
                campaign["status"] = "completed"

# Если процесс оборвался во время отправки, неизвестный результат
    # считается занятым дневным слотом, а следующая отправка откладывается.
    if recovered_inflight:
        throttle = state.setdefault("daily_throttle", {})
        if not isinstance(throttle, dict):
            throttle = {}
            state["daily_throttle"] = throttle

        recovery_target = datetime.now(MSK) + timedelta(
            minutes=TECH_WARNING_RECOVERY_PAUSE_MINUTES
        )

        try:
            saved_target = datetime.fromisoformat(
                str(throttle.get("next_send_at"))
            )
            if saved_target.tzinfo is None:
                saved_target = MSK.localize(saved_target)
            else:
                saved_target = saved_target.astimezone(MSK)
        except (TypeError, ValueError):
            saved_target = None

        if saved_target is None or saved_target < recovery_target:
            throttle["next_send_at"] = recovery_target.isoformat()

    TECH_WARNING_STATE = state
    _TECH_WARNING_STATE_READY = True
    _tech_warning_save_state()


def _tech_warning_timestamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _tech_warning_notice_hash(message: str) -> str:
    # Незначимые различия пробелов/регистра не создают новую кампанию-дубликат.
    normalized = re.sub(r"\s+", " ", message).strip().casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]


def _tech_warning_competitor_ids() -> set:
    raw = TECH_WARNING_STATE.get("competitor_ids", [])
    result = set()
    if isinstance(raw, (list, tuple, set)):
        for value in raw:
            try:
                result.add(int(value))
            except (TypeError, ValueError):
                continue
    return result


def _tech_warning_filter_reason(member: discord.Member) -> str | None:
    if member.bot:
        return "бот"

    if any(role.id in TECH_WARNING_EXCLUDED_ROLE_IDS for role in member.roles):
        return "исключённая роль"

    if member.id in _tech_warning_competitor_ids():
        return "ID из черного списка"

    name = member.display_name or member.name or ""
    bracket_tags = re.findall(r"\[([^\]]+)\]", name)
    if bracket_tags:
        normalized = {tag.strip().casefold() for tag in bracket_tags}
        if not normalized.intersection(TECH_WARNING_ALLOWED_NICK_TAGS):
            return "квадратный тег ника не [En-Y] / [En-Yr]"

    return None


async def _tech_warning_resolve_guild():
    """Определяет сервер по заданному ADMIN_CHANNEL_ID, не выбирая случайную гильдию."""
    global _TECH_WARNING_GUILD_ID
    channel = client.get_channel(ADMIN_CHANNEL_ID)
    if channel is None:
        try:
            channel = await client.fetch_channel(ADMIN_CHANNEL_ID)
        except Exception as exc:
            print(f"⚠️ Не удалось получить канал панели рассылки: {exc}")
            return None
    guild = getattr(channel, "guild", None)
    if guild is None:
        print("⚠️ ADMIN_CHANNEL_ID не является каналом сервера; трекер уведомлений не запущен.")
        return None
    _TECH_WARNING_GUILD_ID = guild.id
    if not guild.chunked:
        try:
            await guild.chunk()
        except Exception as exc:
            print(f"⚠️ Не удалось загрузить полный список участников для рассылки: {exc}")
    return guild


def _tech_warning_delivery_record(notice_hash: str, user_id: int):
    deliveries = TECH_WARNING_STATE.setdefault("notice_deliveries", {})
    per_user = deliveries.setdefault(notice_hash, {})
    return per_user.get(str(user_id))


def _tech_warning_candidate_snapshot(guild: discord.Guild, mode: str, message: str):
    notice_hash = _tech_warning_notice_hash(message)
    seen = TECH_WARNING_STATE.setdefault("online_seen", {})
    seen_ids = {int(value) for value in seen.keys() if str(value).isdigit()}
    if mode == "online":
        candidate_ids = seen_ids
    else:
        candidate_ids = {member.id for member in guild.members} - seen_ids

    eligible = []
    excluded = {}
    attempted = 0
    missing = 0
    for user_id in sorted(candidate_ids):
        member = guild.get_member(user_id)
        if member is None:
            missing += 1
            continue
        reason = _tech_warning_filter_reason(member)
        if reason:
            excluded[reason] = excluded.get(reason, 0) + 1
            continue
        if _tech_warning_delivery_record(notice_hash, user_id) is not None:
            attempted += 1
            continue
        eligible.append(user_id)
    return {
        "notice_hash": notice_hash,
        "candidate_count": len(candidate_ids),
        "eligible_ids": eligible,
        "excluded": excluded,
        "already_attempted": attempted,
        "missing": missing,
    }


def _tech_warning_preview_text(mode: str, snapshot: dict) -> str:
    mode_label = "наблюдались онлайн" if mode == "online" else "ещё ни разу не наблюдались онлайн"
    lines = [
        "**Предварительный просмотр кампании**",
        f"Группа: **{mode_label}**",
        f"Всего в группе: **{snapshot['candidate_count']}**",
        f"Подходят к отправке: **{len(snapshot['eligible_ids'])}**",
        f"Ранее уже предпринималась попытка отправки: **{snapshot['already_attempted']}**",
    ]
    if snapshot["missing"]:
        lines.append(f"Уже не найдены на сервере: **{snapshot['missing']}**")
    if snapshot["excluded"]:
        lines.append("Исключения:")
        for reason, count in sorted(snapshot["excluded"].items()):
            lines.append(f"• {reason}: **{count}**")
    else:
        lines.append("Фильтры не исключили дополнительных участников.")
    lines.append("\nПосле подтверждения очередь сохранится между перезапусками. Успешные и неопределённые попытки повторно не отправляются.")
    return "\n".join(lines)


def _tech_warning_enqueue_new_online(member: discord.Member):
    """Регистрирует первого наблюдаемого online/idle/dnd и добавляет в текущую online-кампанию."""
    if not _TECH_WARNING_STATE_READY or member.bot:
        return False

    seen = TECH_WARNING_STATE.setdefault("online_seen", {})
    user_key = str(member.id)
    changed = False
    if user_key not in seen:
        seen[user_key] = {"first_seen_at": _tech_warning_timestamp()}
        changed = True

    campaign = TECH_WARNING_STATE.get("campaign")
    if campaign and campaign.get("mode") == "online" and campaign.get("status") in {
        "running", "waiting_online", "paused"
    }:
        recipients = campaign.setdefault("recipients", {})
        previous_delivery = _tech_warning_delivery_record(campaign.get("notice_hash", ""), member.id)
        if user_key not in recipients:
            now = _tech_warning_timestamp()
            if previous_delivery is not None:
                recipients[user_key] = {
                    "status": "skipped", "reason": "ранее уже предпринималась попытка отправки", "updated_at": now
                }
            else:
                recipients[user_key] = {"status": "queued", "updated_at": now}
                if campaign.get("status") == "waiting_online":
                    campaign["status"] = "running"
            changed = True
        else:
            # Если участника ранее пропустили из-за роли/ника, а затем он
            # стал подходить под фильтры, разрешаем поставить его в очередь.
            record = recipients[user_key]
            filter_reasons = {
                "бот", "исключённая роль", "ID из черного списка",
                "квадратный тег ника не [En-Y] / [En-Yr]",
            }
            if (
                isinstance(record, dict)
                and record.get("status") == "skipped"
                and record.get("reason") in filter_reasons
                and _tech_warning_filter_reason(member) is None
                and previous_delivery is None
            ):
                record.update({"status": "queued", "updated_at": _tech_warning_timestamp()})
                record.pop("reason", None)
                if campaign.get("status") == "waiting_online":
                    campaign["status"] = "running"
                changed = True

    if changed:
        _tech_warning_save_state()
        return True
    return False


async def _tech_warning_scan_current_presence(guild: discord.Guild | None = None):
    if not _TECH_WARNING_STATE_READY:
        return
    if guild is None:
        guild = await _tech_warning_resolve_guild()
    if guild is None:
        return
    for member in guild.members:
        if not member.bot and member.status in TECH_WARNING_ONLINE_STATUSES:
            _tech_warning_enqueue_new_online(member)
    _tech_warning_ensure_worker()


async def _tech_warning_start_campaign(mode: str, message: str, created_by: int):
    if mode not in {"online", "offline"}:
        return False, "Неизвестная группа получателей."
    current = TECH_WARNING_STATE.get("campaign")
    if current and current.get("status") not in {"completed", "stopped"}:
        return False, (
            f"Уже есть активная кампания ({current.get('status')}). "
            "Сначала поставьте её на паузу и остановите, затем запускайте следующую."
        )

    guild = await _tech_warning_resolve_guild()
    if guild is None:
        return False, "Не удалось определить сервер по каналу панели."
    snapshot = _tech_warning_candidate_snapshot(guild, mode, message)

    if current:
        history = TECH_WARNING_STATE.setdefault("campaign_history", [])
        history.append({
            "id": current.get("id"), "mode": current.get("mode"),
            "status": current.get("status"), "created_at": current.get("created_at"),
            "recipient_count": len(current.get("recipients", {})),
        })
        TECH_WARNING_STATE["campaign_history"] = history[-10:]

    campaign = {
        "id": uuid.uuid4().hex[:12],
        "mode": mode,
        "message": message.strip(),
        "notice_hash": snapshot["notice_hash"],
        "created_at": _tech_warning_timestamp(),
        "created_by": int(created_by),
        "status": "running" if snapshot["eligible_ids"] else ("waiting_online" if mode == "online" else "completed"),
        "queue_created": len(snapshot["eligible_ids"]),
        "recipients": {
            str(user_id): {"status": "queued", "updated_at": _tech_warning_timestamp()}
            for user_id in snapshot["eligible_ids"]
        },
    }
    TECH_WARNING_STATE["campaign"] = campaign
    _tech_warning_save_state()
    if not await _tech_warning_persist_state_durable():
        # Никаких DM не начинается, пока сам факт создания очереди не подтверждён.
        campaign["status"] = "paused"
        _tech_warning_save_state()
        return False, "Не удалось надёжно сохранить кампанию. Очередь оставлена на паузе; проверьте хранилище и попробуйте продолжить позже."
    _tech_warning_ensure_worker()
    return True, campaign


def _tech_warning_campaign_counts(campaign: dict):
    counts = {"queued": 0, "sending": 0, "sent": 0, "failed": 0, "skipped": 0, "unknown": 0}
    for record in campaign.get("recipients", {}).values():
        if isinstance(record, dict):
            status = record.get("status")
            if status in counts:
                counts[status] += 1
    return counts


def _tech_warning_stats_text():
    campaign = TECH_WARNING_STATE.get("campaign")
    competitor_count = len(_tech_warning_competitor_ids())
    seen_count = len(TECH_WARNING_STATE.get("online_seen", {}))
    lines = [
        "**Трекер рассылки**",
        f"Наблюдались онлайн хотя бы раз: **{seen_count}**",
        f"ID из черного списка: **{competitor_count}**",
    ]
    if not campaign:
        lines.append("Активной или последней кампании пока нет.")
        return "\n".join(lines)
    counts = _tech_warning_campaign_counts(campaign)
    mode_label = "онлайн" if campaign.get("mode") == "online" else "никогда не наблюдались онлайн"
    lines.extend([
        f"Кампания: `{campaign.get('id', '—')}` · группа: **{mode_label}**",
        f"Состояние: **{campaign.get('status', '—')}**",
        f"Создана: {campaign.get('created_at', '—')}",
        f"В очереди: **{counts['queued']}** · отправляется: **{counts['sending']}** · доставлено: **{counts['sent']}**",
        f"Ошибки: **{counts['failed']}** · пропущено: **{counts['skipped']}** · неизвестный результат: **{counts['unknown']}**",
    ])
    for review_status, label in (("unknown", "Неизвестный результат — проверить вручную"), ("failed", "Не доставлено — проверить вручную")):
        review_ids = [
            user_id for user_id, record in campaign.get("recipients", {}).items()
            if isinstance(record, dict) and record.get("status") == review_status
        ]
        if review_ids:
            lines.append(f"{label}: " + ", ".join(f"`{user_id}`" for user_id in review_ids[:15]))
            if len(review_ids) > 15:
                lines.append(f"и ещё {len(review_ids) - 15}.")
    return "\n".join(lines)


async def _tech_warning_mark_result(user_id: int, status: str, reason: str | None = None):
    campaign = TECH_WARNING_STATE.get("campaign")
    if not campaign:
        return
    record = campaign.setdefault("recipients", {}).setdefault(str(user_id), {})
    record["status"] = status
    record["updated_at"] = _tech_warning_timestamp()
    if reason:
        record["reason"] = str(reason)[:300]
    _tech_warning_save_state()


def _tech_warning_get_daily_throttle():
    """Возвращает общий дневной лимит для всех кампаний рассылок."""
    throttle = TECH_WARNING_STATE.setdefault("daily_throttle", {})
    if not isinstance(throttle, dict):
        throttle = {}
        TECH_WARNING_STATE["daily_throttle"] = throttle

    today = datetime.now(MSK).date().isoformat()
    if throttle.get("date") != today:
        # next_send_at намеренно сохраняем: интервал между отправками
        # должен соблюдаться и при переходе через полночь.
        next_send_at = throttle.get("next_send_at")
        throttle.update({
            "date": today,
            "limit": random.randint(
                TECH_WARNING_DAILY_LIMIT_MIN,
                TECH_WARNING_DAILY_LIMIT_MAX,
            ),
            "used_count": 0,
            "sent_count": 0,
            "next_send_at": next_send_at,
        })
        _tech_warning_save_state()

    try:
        throttle["limit"] = int(throttle.get("limit"))
    except (TypeError, ValueError):
        throttle["limit"] = random.randint(
            TECH_WARNING_DAILY_LIMIT_MIN,
            TECH_WARNING_DAILY_LIMIT_MAX,
        )

    if not TECH_WARNING_DAILY_LIMIT_MIN <= throttle["limit"] <= TECH_WARNING_DAILY_LIMIT_MAX:
        throttle["limit"] = random.randint(
            TECH_WARNING_DAILY_LIMIT_MIN,
            TECH_WARNING_DAILY_LIMIT_MAX,
        )

    for key in ("used_count", "sent_count"):
        try:
            throttle[key] = max(0, int(throttle.get(key, 0)))
        except (TypeError, ValueError):
            throttle[key] = 0

    throttle.setdefault("next_send_at", None)
    return throttle


def _tech_warning_is_sending_time(now=None):
    """Разрешает начало отправки с 18:00:00 до 21:59:59.999 по Москве."""
    now = now or datetime.now(MSK)
    start = now.replace(
        hour=TECH_WARNING_SEND_WINDOW_START_HOUR,
        minute=0, second=0, microsecond=0,
    )
    end = now.replace(
        hour=TECH_WARNING_SEND_WINDOW_END_HOUR,
        minute=0, second=0, microsecond=0,
    )
    return start <= now < end


def _tech_warning_next_window_start(now=None, tomorrow=False):
    """Ближайшее 18:00 MSK; при tomorrow=True — 18:00 следующего дня."""
    now = now or datetime.now(MSK)
    target_date = now.date()
    if tomorrow or now.hour >= TECH_WARNING_SEND_WINDOW_END_HOUR:
        target_date += timedelta(days=1)
    target_naive = datetime.combine(target_date, datetime.min.time()).replace(
        hour=TECH_WARNING_SEND_WINDOW_START_HOUR
    )
    return MSK.localize(target_naive)


def _tech_warning_parse_throttle_datetime(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
        if parsed.tzinfo is None:
            parsed = MSK.localize(parsed)
        else:
            parsed = parsed.astimezone(MSK)
        return parsed
    except (TypeError, ValueError):
        return None


async def _tech_warning_wait_until(target, campaign):
    """Ожидает до времени target, проверяя паузу/остановку не реже раза в 5 секунд."""
    if target.tzinfo is None:
        target = MSK.localize(target)
    else:
        target = target.astimezone(MSK)

    while not client.is_closed():
        status = campaign.get("status")
        if status in {"stopped", "completed"}:
            return False
        if status == "paused":
            await asyncio.sleep(1)
            continue

        remaining = (target - datetime.now(MSK)).total_seconds()
        if remaining <= 0:
            return True
        await asyncio.sleep(min(remaining, 5))

    return False


async def _tech_warning_worker():
    """Последовательная отправка с дневным лимитом, временным окном и паузой."""
    while not client.is_closed():
        campaign = TECH_WARNING_STATE.get("campaign")
        if not campaign:
            return

        status = campaign.get("status")
        if status in {"stopped", "completed"}:
            return
        if status == "paused":
            # Не завершаем задачу на паузе: после Resume она продолжит работу.
            await asyncio.sleep(1)
            continue

        queued_ids = [
            int(user_id)
            for user_id, record in campaign.get("recipients", {}).items()
            if isinstance(record, dict)
            and record.get("status") == "queued"
            and str(user_id).isdigit()
        ]

        if not queued_ids:
            if campaign.get("mode") == "online":
                if campaign.get("status") != "waiting_online":
                    campaign["status"] = "waiting_online"
                    _tech_warning_save_state()
                await asyncio.sleep(2)
                continue

            campaign["status"] = "completed"
            _tech_warning_save_state()
            await _tech_warning_persist_state_durable()
            return

        if campaign.get("status") == "waiting_online":
            campaign["status"] = "running"
            _tech_warning_save_state()

        # Сначала завершаем очередь, затем проверяем расписание: пустая offline-
        # кампания должна стать completed даже ночью.
        now = datetime.now(MSK)
        if not _tech_warning_is_sending_time(now):
            next_open = _tech_warning_next_window_start(now)
            print(
                "⏰ Рассылка вне окна 18:00–22:00 MSK. "
                f"Следующее окно: {next_open.strftime('%d.%m.%Y %H:%M')} MSK"
            )
            if not await _tech_warning_wait_until(next_open, campaign):
                return
            continue

        throttle = _tech_warning_get_daily_throttle()
        if throttle["used_count"] >= throttle["limit"]:
            next_open = _tech_warning_next_window_start(now, tomorrow=True)
            print(
                "📊 Дневной лимит для рассылки исчерпан: "
                f"{throttle['used_count']}/{throttle['limit']}. "
                f"Следующее окно: {next_open.strftime('%d.%m.%Y %H:%M')} MSK"
            )
            if not await _tech_warning_wait_until(next_open, campaign):
                return
            continue

        next_send = _tech_warning_parse_throttle_datetime(throttle.get("next_send_at"))
        if next_send and next_send > now:
            if not await _tech_warning_wait_until(next_send, campaign):
                return
            continue

        user_id = queued_ids[0]
        guild = await _tech_warning_resolve_guild()
        if guild is None:
            await asyncio.sleep(5)
            continue

        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                await _tech_warning_mark_result(
                    user_id, "skipped", "Участник больше не состоит на сервере."
                )
                continue
            except discord.HTTPException as exc:
                print(f"⚠️ Не удалось повторно получить участника {user_id}: {exc}")
                await asyncio.sleep(5)
                continue

        if campaign.get("status") != "running":
            continue

        reason = _tech_warning_filter_reason(member)
        if reason:
            await _tech_warning_mark_result(user_id, "skipped", reason)
            continue

        notice_hash = campaign.get("notice_hash", "")
        previous_delivery = _tech_warning_delivery_record(notice_hash, user_id)
        if previous_delivery is not None:
            await _tech_warning_mark_result(
                user_id, "skipped", "Для этого текста уже была попытка отправки."
            )
            continue

        # Повторная проверка всех ограничений после получения участника.
        now = datetime.now(MSK)
        if not _tech_warning_is_sending_time(now):
            next_open = _tech_warning_next_window_start(now)
            if not await _tech_warning_wait_until(next_open, campaign):
                return
            continue

        throttle = _tech_warning_get_daily_throttle()
        if throttle["used_count"] >= throttle["limit"]:
            next_open = _tech_warning_next_window_start(now, tomorrow=True)
            if not await _tech_warning_wait_until(next_open, campaign):
                return
            continue

        next_send = _tech_warning_parse_throttle_datetime(throttle.get("next_send_at"))
        if next_send and next_send > now:
            if not await _tech_warning_wait_until(next_send, campaign):
                return
            continue

        # Резервируем слот ДО HTTP-запроса. Если процесс упадёт после того,
        # как Discord принял DM, лимит всё равно не будет превышен.
        previous_used_count = throttle["used_count"]
        previous_next_send_at = throttle.get("next_send_at")
        reservation_date = throttle["date"]
        throttle["used_count"] = previous_used_count + 1
        throttle["next_send_at"] = (
            now + timedelta(minutes=TECH_WARNING_RECOVERY_PAUSE_MINUTES)
        ).isoformat()

        deliveries = TECH_WARNING_STATE.setdefault("notice_deliveries", {}).setdefault(
            notice_hash, {}
        )
        delivery = {
            "status": "sending",
            "started_at": _tech_warning_timestamp(),
            "campaign_id": campaign.get("id"),
            "daily_reservation_date": reservation_date,
        }
        deliveries[str(user_id)] = delivery
        recipient_record = campaign.setdefault("recipients", {}).setdefault(str(user_id), {})
        recipient_record.update({
            "status": "sending",
            "updated_at": _tech_warning_timestamp(),
        })
        _tech_warning_save_state()

        if not await _tech_warning_persist_state_durable():
            # API ещё не вызывался — возвращаем слот и адресата в очередь.
            throttle["used_count"] = previous_used_count
            throttle["next_send_at"] = previous_next_send_at
            deliveries.pop(str(user_id), None)
            recipient_record.update({
                "status": "queued",
                "updated_at": _tech_warning_timestamp(),
            })
            _tech_warning_save_state()
            await asyncio.sleep(5)
            continue

        # Администратор мог нажать Pause/Stop во время сохранения резерва.
        if campaign.get("status") != "running":
            throttle["used_count"] = previous_used_count
            throttle["next_send_at"] = previous_next_send_at
            deliveries.pop(str(user_id), None)
            if campaign.get("status") == "stopped":
                recipient_record.update({
                    "status": "skipped",
                    "reason": "Кампания остановлена до начала отправки.",
                    "updated_at": _tech_warning_timestamp(),
                })
            else:
                recipient_record.update({
                    "status": "queued",
                    "updated_at": _tech_warning_timestamp(),
                })
            _tech_warning_save_state()
            await _tech_warning_persist_state_durable()
            if campaign.get("status") == "stopped":
                return
            continue

        # Последняя проверка окна — непосредственно перед member.send().
        now = datetime.now(MSK)
        if not _tech_warning_is_sending_time(now):
            throttle["used_count"] = previous_used_count
            throttle["next_send_at"] = previous_next_send_at
            deliveries.pop(str(user_id), None)
            recipient_record.update({
                "status": "queued",
                "updated_at": _tech_warning_timestamp(),
            })
            _tech_warning_save_state()
            await _tech_warning_persist_state_durable()
            next_open = _tech_warning_next_window_start(now)
            if not await _tech_warning_wait_until(next_open, campaign):
                return
            continue

        try:
            await member.send(
                campaign.get("message", ""),
                allowed_mentions=discord.AllowedMentions.none(),
            )

            sent_at = datetime.now(MSK)
            pause_minutes = random.randint(
                TECH_WARNING_PAUSE_MIN_MINUTES,
                TECH_WARNING_PAUSE_MAX_MINUTES,
            )
            next_allowed = sent_at + timedelta(minutes=pause_minutes)

            delivery.update({
                "status": "sent",
                "updated_at": _tech_warning_timestamp(),
            })
            recipient_record.update({
                "status": "sent",
                "updated_at": _tech_warning_timestamp(),
            })
            if throttle.get("date") == sent_at.date().isoformat():
                throttle["sent_count"] += 1
            throttle["next_send_at"] = next_allowed.isoformat()

            _tech_warning_save_state()
            if not await _tech_warning_persist_state_durable():
                # До отправки уже был надёжно сохранён резерв + 15-минутный
                # защитный интервал. При рестарте sending станет unknown.
                print(
                    "⚠️ Сообщение отправлено, но сохранение результата не подтверждено. "
                    "Слот дневного лимита оставлен занятым для безопасности."
                )

            print(
                f"📨 Сообщение для рассылки отправлено участнику {user_id}. "
                f"Дневной лимит: {throttle['used_count']}/{throttle['limit']}. "
                f"Следующая отправка не ранее чем через {pause_minutes} мин."
            )
            if not await _tech_warning_wait_until(next_allowed, campaign):
                return

        except discord.HTTPException as exc:
            status_code = getattr(exc, "status", None)

            if status_code == 429:
                # Discord явно отклонил запрос по rate limit: сообщение не отправлено.
                throttle["used_count"] = previous_used_count
                throttle["next_send_at"] = previous_next_send_at
                deliveries.pop(str(user_id), None)
                recipient_record.update({
                    "status": "queued",
                    "updated_at": _tech_warning_timestamp(),
                })
                try:
                    retry_after = max(1.0, float(getattr(exc, "retry_after", 5.0)))
                except (TypeError, ValueError):
                    retry_after = 5.0
                _tech_warning_save_state()
                await _tech_warning_persist_state_durable()
                print(f"⏳ Discord вернул 429; соблюдаю Retry-After: {retry_after:.1f} сек.")
                retry_target = datetime.now(MSK) + timedelta(seconds=retry_after)
                if not await _tech_warning_wait_until(retry_target, campaign):
                    return
                continue

            if isinstance(status_code, int) and 400 <= status_code < 500:
                # Явный отказ 4xx: DM не принят Discord, слот можно вернуть.
                throttle["used_count"] = previous_used_count
                throttle["next_send_at"] = previous_next_send_at
                delivery.update({
                    "status": "failed",
                    "updated_at": _tech_warning_timestamp(),
                    "error": str(exc)[:300],
                })
                recipient_record.update({
                    "status": "failed",
                    "reason": str(exc)[:300],
                    "updated_at": _tech_warning_timestamp(),
                })
            else:
                # 5xx/необычный ответ может означать неопределённый результат.
                # Слот не возвращаем, повторно этому участнику не отправляем.
                delivery.update({
                    "status": "unknown",
                    "updated_at": _tech_warning_timestamp(),
                    "error": str(exc)[:300],
                })
                recipient_record.update({
                    "status": "unknown",
                    "reason": "Неопределённый ответ Discord; проверьте вручную.",
                    "updated_at": _tech_warning_timestamp(),
                })
                throttle["next_send_at"] = (
                    datetime.now(MSK)
                    + timedelta(minutes=TECH_WARNING_RECOVERY_PAUSE_MINUTES)
                ).isoformat()

            _tech_warning_save_state()
            await _tech_warning_persist_state_durable()
            print(f"⚠️ Ошибка Discord при отправке участнику {user_id}: {exc}")

        except Exception as exc:
            # Неизвестная ошибка: нельзя утверждать, что DM точно не дошёл.
            # Поэтому сохраняем слот и не повторяем сообщение этому участнику.
            delivery.update({
                "status": "unknown",
                "updated_at": _tech_warning_timestamp(),
                "error": str(exc)[:300],
            })
            recipient_record.update({
                "status": "unknown",
                "reason": "Неопределённый результат отправки; проверьте вручную.",
                "updated_at": _tech_warning_timestamp(),
            })
            throttle["next_send_at"] = (
                datetime.now(MSK)
                + timedelta(minutes=TECH_WARNING_RECOVERY_PAUSE_MINUTES)
            ).isoformat()
            _tech_warning_save_state()
            await _tech_warning_persist_state_durable()
            print(f"⚠️ Неопределённая ошибка при отправке участнику {user_id}: {exc}")


def _tech_warning_ensure_worker():
    global _TECH_WARNING_WORKER_TASK
    campaign = TECH_WARNING_STATE.get("campaign")
    if not _TECH_WARNING_STATE_READY or client.is_closed() or not campaign:
        return
    if campaign.get("status") not in {"running", "waiting_online"}:
        return
    if campaign.get("status") == "running" and not any(
        isinstance(record, dict) and record.get("status") == "queued"
        for record in campaign.get("recipients", {}).values()
    ):
        return
    if _TECH_WARNING_WORKER_TASK is None or _TECH_WARNING_WORKER_TASK.done():
        _TECH_WARNING_WORKER_TASK = asyncio.create_task(
            _tech_warning_worker(), name="technical-warning-dm-worker"
        )


def _tech_warning_parse_ids(raw: str):
    valid = set()
    invalid = []
    for token in re.split(r"[\s,;]+", raw or ""):
        token = token.strip()
        if not token:
            continue
        if re.fullmatch(r"\d{15,22}", token):
            valid.add(int(token))
        else:
            invalid.append(token[:40])
    return valid, invalid


async def _tech_warning_set_campaign_status(action: str):
    campaign = TECH_WARNING_STATE.get("campaign")
    if not campaign:
        return False, "Кампания ещё не запускалась."
    status = campaign.get("status")
    if action == "pause":
        if status in {"completed", "stopped"}:
            return False, "Кампания уже завершена или остановлена."
        campaign["status"] = "paused"
        message = "Кампания поставлена на паузу. Новые online-участники всё ещё учитываются; уже начатая отправка может завершиться."
    elif action == "resume":
        if status != "paused":
            return False, "На паузе сейчас ничего нет."
        campaign["status"] = "running"
        message = "Кампания продолжена."
    elif action == "stop":
        if status in {"completed", "stopped"}:
            return False, "Кампания уже завершена или остановлена."
        for record in campaign.get("recipients", {}).values():
            if isinstance(record, dict) and record.get("status") == "queued":
                record["status"] = "skipped"
                record["reason"] = "Кампания остановлена администратором."
                record["updated_at"] = _tech_warning_timestamp()
        campaign["status"] = "stopped"
        message = "Кампания остановлена. Уже начатая отправка может завершиться; успешные и неопределённые попытки повторяться не будут."
    else:
        return False, "Неизвестное действие."
    _tech_warning_save_state()
    persisted = await _tech_warning_persist_state_durable()
    _tech_warning_ensure_worker()
    if not persisted:
        return False, message + " Внимание: хранилище не подтвердило сохранение изменения."
    return True, message


async def _tech_warning_ensure_panel():
    """Обновляет постоянную панель технической рассылки без повторной публикации."""
    if not _TECH_WARNING_STATE_READY:
        return
    try:
        channel = client.get_channel(ADMIN_CHANNEL_ID) or await client.fetch_channel(ADMIN_CHANNEL_ID)
        message = await _find_persistent_bot_message(
            channel,
            saved_message_ids=(TECH_WARNING_STATE.get("panel_message_id"),),
            component_custom_ids=(
                "technical_warning_start_online",
                "technical_warning_start_offline",
                "technical_warning_pause",
                "technical_warning_resume",
            ),
            legacy_titles=(
                es("🛠️ Панель технических уведомлений"),
                es("📣 Панель рассылки"),
            ),
            history_limit=150,
        )

        if message is None:
            message = await channel.send(
                view=TechnicalWarningPanelView(),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await _edit_persistent_components_v2_message(message, TechnicalWarningPanelView())

        TECH_WARNING_STATE["panel_message_id"] = message.id
        _tech_warning_save_state()
        print(f"✅ Панель технической рассылки обновлена (ID: {message.id})")
    except Exception as exc:
        # Не удаляем старое сообщение и не создаём новый дубль при сбое Discord.
        print(f"⚠️ Не удалось найти или обновить панель технической рассылки: {exc}")


def build_vacation_set_for_date(vacations: dict, target_date: datetime) -> set:
    """Множество ников (в нижнем регистре), которые находились/находятся
    в отпуске НА УКАЗАННУЮ ДАТУ. Строится ОДИН РАЗ за весь набор отпусков —
    вместо N проходов по всему словарю (по одному на каждого бойца).

    ВАЖНО: учитываются не только отпуска со статусом 'active', но и уже
    ЗАВЕРШЁННЫЕ ('ended_early', 'ended_scheduled'). Проверка по одному лишь
    'active' ломала историю: боец, бывший в отпуске в день ПРОШЕДШЕГО
    мероприятия, но уже вышедший из него, задним числом попадал в список
    «Не отметились» — и, что гораздо хуже, получал дисциплинарное взыскание
    за мероприятие, на котором отсутствовал легитимно.

    Помимо текущих записей перебирается АРХИВ: vacations[nickname] хранит
    ровно один отпуск на бойца, и при оформлении нового старая запись
    затиралась — история терялась безвозвратно.

    Для досрочно закрытых отпусков фактическим окончанием считается дата
    closed_at (включительно), а не изначально запланированный end.

    'pending'  — ещё не утверждён, боец обязан отмечаться → НЕ учитываем.
    'rejected' — отклонён, отпуска не было вовсе        → НЕ учитываем.
    """
    target_date_only = target_date.date() if hasattr(target_date, 'date') else target_date
    # Если передан datetime (а не просто дата), сравниваем с моментом досрочного
    # закрытия отпуска с точностью до времени
    target_dt = None
    if isinstance(target_date, datetime):
        target_dt = target_date if target_date.tzinfo else MSK.localize(target_date)
    result = set()


    # Архив вынесен в ОТДЕЛЬНЫЙ файл, а не в ключ внутри vacations: иначе
    # семь существующих циклов `for ... in vacations.items()` (включая два
    # dict-comprehension с v.get('status') в show_vacation_list) падали бы
    # на нём с AttributeError, так как значение оказалось бы списком.
    entries = list((vacations or {}).items())
    for archived in (load_json(VACATION_ARCHIVE_FILE, {}) or {}).values():
        nick = archived.get('nickname')
        if nick:
            entries.append((nick, archived))

    for vac_name, data in entries:
        if not vac_name or not isinstance(data, dict):
            continue
        if data.get('status') not in ('active', 'ended_early', 'ended_scheduled'):
            continue
        try:
            start = datetime.fromisoformat(data['start']).date()
            end = datetime.fromisoformat(data['end']).date()
        except Exception:
            continue
        # Досрочное закрытие.
        if data.get('status') == 'ended_early' and data.get('closed_at'):
            try:
                closed_dt = datetime.fromisoformat(data['closed_at'])
                if closed_dt.tzinfo is None:
                    closed_dt = MSK.localize(closed_dt)
                closed = closed_dt.astimezone(MSK).date()
            except Exception:
                closed_dt, closed = None, None
            if closed is not None:
                if closed < start:
                    # Отпуск закрыли ДО его начала — его как будто не было вообще.
                    continue
                if closed < end:
                    end = closed
                # Мероприятие в день закрытия, но уже ПОСЛЕ момента закрытия,
                # в отпуск не попадает (боец уже вернулся). Мероприятия того же
                # дня ДО закрытия по-прежнему считаются отпускными.
                if target_dt is not None and target_dt >= closed_dt:
                    continue
        if start <= target_date_only <= end:
            result.add(vac_name.strip().lower())
    return result

def build_active_vacation_set(vacations: dict, current_date: datetime) -> set:
    """Обратно совместимая обёртка — чтобы не менять все места вызова разом.
    Новый код должен использовать build_vacation_set_for_date()."""
    return build_vacation_set_for_date(vacations, current_date)


def is_on_vacation_dynamic(nickname: str, current_date: datetime) -> bool:
    """Сохранена для мест, где нужна разовая проверка ОДНОГО бойца
    (например, при отметке 'Приду' конкретным человеком) — там читать
    все отпуска целиком один раз тоже нормально, просто не в цикле."""
    vacations = load_json(VACATIONS_FILE, {})
    active_set = build_active_vacation_set(vacations, current_date)
    return nickname.strip().lower() in active_set

async def get_active_members(current_date: datetime, registered_before: datetime = None,
                             vacation_set: set = None, event: dict = None) -> list:
    """Список активных (не в отпуске) бойцов. Отпуска читаются и разбираются
    РОВНО ОДИН РАЗ за вызов (а не по разу на каждого бойца клана).

    vacation_set можно передать готовым (уже построенным где-то выше по
    стеку вызовов — например, в build_event_embed, где он одновременно
    нужен и здесь, и для get_expected_squad_commander) — тогда функция
    не будет читать VACATIONS_FILE и строить набор заново."""
    members = await load_clan_members_from_firebase()
    if vacation_set is None:
        vacations = load_json(VACATIONS_FILE, {})
        vacation_set = build_active_vacation_set(vacations, current_date)
    filtered = [m for m in members if m.strip().lower() not in vacation_set]
    if registered_before is not None:
        filtered = [
            m for m in filtered
            if get_member_created_at(m) is None or get_member_created_at(m) <= registered_before
        ]
    if event is not None:
        filtered = await filter_event_eligible_nicknames(filtered, event)
    return filtered


async def build_mentions_for_nicknames(nicknames: list, event: dict = None) -> str:
    """Строит через пробел Discord-упоминания игроков по их позывным
    (запасной вариант — жирный текст ника, если пользователь Discord не найден)."""
    mentions = []
    for nickname in nicknames:
        member = await find_member_by_nickname(nickname)
        if event is not None and not member_has_event_required_role(member, event):
            continue
        mentions.append(member.mention if member else f"**{nickname}**")
    return " ".join(mentions)


async def get_all_active_members_mentions(target_date: datetime, event: dict = None) -> str:
    """Упоминания ВСЕХ действующих бойцов клана (composition из
    ACTIVE_CLAN_COMPOSITIONS), которые НЕ в отпуске НА УКАЗАННУЮ ДАТУ.
    Используется везде, где раньше пинговалась роль 'Боец ArmA' целиком —
    теперь эта роль нигде в коде не пингуется вообще.

    ВАЖНО: передавать дату НАЧАЛА МЕРОПРИЯТИЯ, а не datetime.now(). Иначе
    боец, уходящий в отпуск до старта, получит анонс мероприятия, на котором
    его заведомо не будет, — а тот, кто к старту уже вернётся, анонс
    не получит вовсе."""
    active_members = await get_active_members(target_date, event=event)
    return await build_mentions_for_nicknames(active_members, event=event)



async def get_vacation_role(guild):
    role = guild.get_role(ROLE_IDS['otpusk'])
    if role:
        return role
    # Фоллбэк на случай, если роль с этим ID вдруг не найдена на сервере
    # (например, роль была удалена) — создаём заново по старому принципу.
    try:
        return await guild.create_role(name="Отпуск", mentionable=False)
    except Exception:
        return None


async def update_vacation_role(member, has_vacation: bool):
    try:
        guild = member.guild
        role = await get_vacation_role(guild)
        if not role:
            return
        if has_vacation:
            if role not in member.roles:
                await member.add_roles(role)
        else:
            if role in member.roles:
                await member.remove_roles(role)
    except Exception as e:
        print(f"❌ Ошибка обновления роли: {e}")


# ============== UI КОМПОНЕНТЫ ==============

# ============== ЯКОРНЫЕ СООБЩЕНИЯ АДМИН-КАНАЛА ==============
# Три постоянных сообщения в ADMIN_CHANNEL_ID: панель управления, уведомления
# (с сайта) и логирование. У двух последних есть собственные ветки — именно
# в них публикуются новые уведомления/логи. ID всех трёх сообщений и обеих
# веток хранятся в ADMIN_ANCHORS_FILE, чтобы бот находил их же при рестарте,
# а не плодил дубликаты.

ANCHOR_EMBED_COLOR = discord.Color.blue()

NOTIFICATIONS_ANCHOR_DESCRIPTION = (
    "Здесь в ветке публикуются все уведомления с сайта для игроков — "
    "дисциплинарные взыскания, зачтённые отыгрыши и т.п."
)

LOGGING_ANCHOR_DESCRIPTION = (
    "Здесь в ветке публикуются все логи бота — для диагностики проблем без необходимости "
    "подключаться к серверу напрямую."
)


BOT_STARTED_AT = datetime.now(MSK)

def _message_has_component_custom_id(message, target_custom_id: str) -> bool:
    """Ищет custom_id рекурсивно в обычных и Components V2 компонентах сообщения."""
    pending = list(getattr(message, "components", ()) or ())
    while pending:
        component = pending.pop()
        if getattr(component, "custom_id", None) == target_custom_id:
            return True
        pending.extend(getattr(component, "children", ()) or ())
    return False


def _message_has_component_text(message, marker: str) -> bool:
    """Ищет текстовый маркер в дереве Components V2 (например, заголовок якоря)."""
    if not marker:
        return False
    pending = list(getattr(message, "components", ()) or ())
    while pending:
        component = pending.pop()
        for attribute in ("content", "text", "label", "placeholder"):
            value = getattr(component, attribute, None)
            if isinstance(value, str) and marker in value:
                return True
        pending.extend(getattr(component, "children", ()) or ())
    return False


async def _find_persistent_bot_message(
    channel,
    *,
    saved_message_ids=(),
    fallback_message_ids=(),
    component_custom_ids=(),
    component_text_markers=(),
    legacy_titles=(),
    history_limit=100,
):
    """Ищет уже опубликованное сообщение бота, не создавая дубликат.

    Сначала проверяются сохранённые и известные ID, затем история по custom_id
    Components V2 или заголовку старого embed. Отсутствующее сообщение
    (NotFound) допускает переход к следующему способу поиска; ошибки доступа
    и HTTP пробрасываются вызывающему коду, чтобы он не опубликовал дубль.
    """
    candidate_ids = []
    seen_ids = set()
    for raw_id in (*tuple(saved_message_ids or ()), *tuple(fallback_message_ids or ())):
        if raw_id is None or raw_id == "":
            continue
        try:
            message_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if message_id not in seen_ids:
            seen_ids.add(message_id)
            candidate_ids.append(message_id)

    for message_id in candidate_ids:
        try:
            candidate = await channel.fetch_message(message_id)
        except discord.NotFound:
            continue
        except (discord.Forbidden, discord.HTTPException):
            raise
        if client.user and candidate.author.id == client.user.id:
            return candidate

    custom_ids = tuple(component_custom_ids or ())
    text_markers = tuple(component_text_markers or ())
    titles = set(legacy_titles or ())
    if not custom_ids and not text_markers and not titles:
        return None

    async for candidate in channel.history(limit=history_limit):
        if not client.user or candidate.author.id != client.user.id:
            continue
        has_legacy_title = any(
            embed.title in titles for embed in (candidate.embeds or ())
        )
        has_component = any(
            _message_has_component_custom_id(candidate, custom_id)
            for custom_id in custom_ids
        )
        has_component_text = any(
            _message_has_component_text(candidate, marker)
            for marker in text_markers
        )
        if has_legacy_title or has_component or has_component_text:
            return candidate

    return None


async def _edit_persistent_components_v2_message(message, view, *, attachments=None):
    """Обновляет постоянное сообщение на месте, сохраняя его ID и закрепление.

    Для очистки старых embeds используется только параметр списка embeds.
    Это исключает конфликт аргументов discord.py. При ошибке сообщение
    сохраняется, чтобы не создавать вторую панель поверх первой.
    """
    await message.edit(
        content=None,
        embeds=[],
        attachments=[] if attachments is None else attachments,
        view=view,
        allowed_mentions=discord.AllowedMentions.none(),
    )


def _build_admin_thread_anchor_view(title: str, description: str):
    """Строит компактный якорь ветки админ-канала на Components V2."""
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(
        discord.ui.TextDisplay(f"## {title}\n{description}"),
        accent_color=ANCHOR_EMBED_COLOR.value,
    ))
    return view


def build_notifications_anchor_view():
    return _build_admin_thread_anchor_view(
        es("ℹ️ Уведомления"), NOTIFICATIONS_ANCHOR_DESCRIPTION
    )


def build_logging_anchor_view():
    return _build_admin_thread_anchor_view(
        es("🔧 Логирование"), LOGGING_ANCHOR_DESCRIPTION
    )


async def _find_or_create_anchor(
    channel,
    title: str,
    view_builder,
    thread_name: str = None,
    saved_message_id: int = None,
):
    """Находит якорь по ID/содержимому и обновляет его в Components V2.

    Существующее сообщение редактируется на месте: его ID, закрепление и
    существующая ветка сохраняются. Новое сообщение создаётся только если
    старое действительно отсутствует.
    """
    message = await _find_persistent_bot_message(
        channel,
        saved_message_ids=(saved_message_id,),
        component_text_markers=(title,),
        legacy_titles=(title,),
        history_limit=150,
    )

    view = view_builder()
    if message is None:
        message = await channel.send(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await _edit_persistent_components_v2_message(message, view)

    thread = None
    if thread_name:
        thread = message.thread
        if thread is None:
            try:
                thread = await message.create_thread(name=thread_name)
            except Exception as e:
                print(f"⚠️ Не удалось создать ветку '{thread_name}': {e}")
    return message, thread


# Известный ID ранее опубликованной панели комбата. Нужен как fallback,
# если локальное хранилище якорей было очищено или восстановлено из старой копии.
KNOWN_ADMIN_PANEL_MESSAGE_ID = 1545844848815505439


async def _ensure_admin_panel_message(channel, anchors: dict):
    """Обновляет найденную панель комбата или создаёт её только при отсутствии."""
    message = await _find_persistent_bot_message(
        channel,
        saved_message_ids=(anchors.get('panel_message_id'),),
        fallback_message_ids=(KNOWN_ADMIN_PANEL_MESSAGE_ID,),
        component_custom_ids=("admin_create_event", "admin_refresh_templates"),
        legacy_titles=(
            es("🛠️ Панель управления комбата и заместителей"),
            es("🛠️ Панель бота для комбата и заместителей"),
        ),
        history_limit=150,
    )

    if message is None:
        message = await channel.send(
            view=AdminMainMenuView(),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await _edit_persistent_components_v2_message(message, AdminMainMenuView())

    anchors['panel_message_id'] = message.id
    save_json(ADMIN_ANCHORS_FILE, anchors)
    return message


async def ensure_admin_channel_anchors():
    """Обновляет постоянную панель комбата и два якоря веток админ-канала."""
    channel = await client.fetch_channel(ADMIN_CHANNEL_ID)
    anchors = load_json(ADMIN_ANCHORS_FILE, {})

    try:
        panel_msg = await _ensure_admin_panel_message(channel, anchors)
        print(f"✅ Панель управления обновлена (ID: {panel_msg.id})")
    except Exception as e:
        # Не удаляем найденную панель и не публикуем копию при ошибке edit/fetch.
        print(f"⚠️ Не удалось обновить панель управления: {e}")

    try:
        notif_msg, notif_thread = await _find_or_create_anchor(
            channel,
            es("ℹ️ Уведомления"),
            build_notifications_anchor_view,
            thread_name="ℹ️ Уведомления",
            saved_message_id=anchors.get('notifications_message_id'),
        )
        anchors['notifications_message_id'] = notif_msg.id
        if notif_thread:
            anchors['notifications_thread_id'] = notif_thread.id
    except Exception as e:
        print(f"⚠️ Не удалось обновить якорь 'Уведомления': {e}")

    try:
        log_msg, log_thread = await _find_or_create_anchor(
            channel,
            es("🔧 Логирование"),
            build_logging_anchor_view,
            thread_name="🔧 Логирование",
            saved_message_id=anchors.get('logging_message_id'),
        )
        anchors['logging_message_id'] = log_msg.id
        if log_thread:
            anchors['logging_thread_id'] = log_thread.id
    except Exception as e:
        print(f"⚠️ Не удалось обновить якорь 'Логирование': {e}")

    save_json(ADMIN_ANCHORS_FILE, anchors)
    print("✅ Якорные сообщения админ-канала проверены (панель, уведомления, логирование)")



async def get_notifications_thread_id():
    anchors = load_json(ADMIN_ANCHORS_FILE, {})
    return anchors.get('notifications_thread_id')


async def get_logging_thread_id():
    anchors = load_json(ADMIN_ANCHORS_FILE, {})
    return anchors.get('logging_thread_id')

# ============== САМОСТОЯТЕЛЬНЫЙ ВЫБОР ГОСТЕВЫХ РОЛЕЙ ==============

SELF_ASSIGN_CHANNEL_ID = 1447222045539827876

SELF_ASSIGN_ROLES = [
    (1557399397753557033, "World of Warcraft"),
    (1250828979284213812, "Гость ArmA"),
    (908462339089641522, "DayZ"),
    (908461959794532404, "Squad"),
    (1118883618375348316, "The Elder Scrolls"),
]

SERVER_INTRO_IMAGE_FILENAME = "enemy-rounded.png"   # лежит в IMAGES_DIR (папка images рядом с bot.py)
SERVER_ADMIN_MENTIONS = "<@316641571284058113> и <@328581459998801920>"  # BURBON и MORTA

SERVER_INTRO_TEXT = (
    "## Мультиигровое сообщество ENEMY\n"
    "Добро пожаловать на площадку для любителей военных и исторических игр: от средневековых сражений "
    "до современных операций в ArmA Reforger. Это клан-сообщество единомышленников, "
    "где можно найти не только напарников или целые команды по играм, но и делиться видео, проводить "
    "стримы и узнавать о новостях из мира компьютерных игр.\n\n"
    "Наш лозунг: ***\"С мечом в руке и кланом в сердце!\"***\n\n"
    f"Администраторы: {SERVER_ADMIN_MENTIONS}."
)

SERVER_DIRECTIONS_TEXT = (
    "## Игровые направления\n"
    "Наше сообщество состоит из **открытых** и **закрытых** направлений (кланов, гильдий):\n"
    "* **Открытые** направления доступны каждому без заявок.\n"
    "* **Закрытые** направления доступны только по заявке.\n\n"
    "Чтобы вступить в **открытое** направление, достаточно взять роль под этим сообщением, а в "
    "**закрытое** - подать заявку на нашем сайте. "
    "Каждый имеет право создать **новое** направление и быть его лидером. Чтобы создать "
    "**новое** направление, обратитесь к администратору сообщества."
)

SERVER_INTRO_LINKS = [
    ("## **Сайт**", "https://mis-enemy.ru/"),
    ("## **Паблик в ВКонтакте**", "https://vk.com/mis_enemy"),
    ("## **Канал в Telegram**", "https://t.me/mis_enemy"),
    ("## **Канал в TikTok**", "https://www.tiktok.com/@mis_enemy"),
    ("## **Канал в Instagram**", "https://www.instagram.com/mis_enemy"),
]


async def process_self_assign_selection(interaction: discord.Interaction, selected_values,
                                        role_choices=None, require_clan_member=False,
                                        selection_context="самостоятельный выбор роли",
                                        clan_member_required_message=None):
    """Единая логика самостоятельной выдачи/снятия ролей в существующих меню.
    По умолчанию сохраняет прежнее поведение гостевого меню; для меню проектов
    получает соответствующий список ролей и проверяет членство в ArmA."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    selected_ids = {int(v) for v in selected_values}
    member = interaction.user
    guild = interaction.guild
    role_choices = role_choices if role_choices is not None else SELF_ASSIGN_ROLES

    if require_clan_member and not member_has_klan_arma_role(member):
        denial_text = clan_member_required_message or es(
            "⛔ Выбор проектных ролей доступен только бойцам из «Личного состава» и «Офицерского состава» ArmA."
        )
        await interaction.followup.send(denial_text, ephemeral=True)
        return

    # Отклонённые/исключённые игроки не могут повторно выбрать роль WoW.
    # Если роль уже оказалась у пользователя из-за автоназначения, ниже она
    # также попадёт в список to_remove после удаления из selected_ids.
    blocked_wow_attempt = (
        WOW_ACCESS_ROLE_ID in selected_ids
        and wow_module.is_user_blocked(member.id)
    )
    if blocked_wow_attempt:
        selected_ids.discard(WOW_ACCESS_ROLE_ID)

    # Роль 'Клан ArmA' автоматически есть у действующих бойцов 'Личного состава' и
    # 'Офицерского состава'. Ограничение гостевой роли сохраняем без изменений.
    guest_role_id = ROLE_IDS.get('gost_arma')
    klan_arma_role = guild.get_role(ROLE_IDS['klan_arma']) if guild and ROLE_IDS.get('klan_arma') else None
    is_already_clan_member = bool(klan_arma_role and klan_arma_role in member.roles)
    choice_role_ids = {role_id for role_id, _ in role_choices}
    blocked_guest_attempt = bool(guest_role_id and guest_role_id in choice_role_ids
                                 and is_already_clan_member and guest_role_id in selected_ids)
    if blocked_guest_attempt:
        selected_ids.discard(guest_role_id)

    to_add, to_remove = [], []
    for role_id, name in role_choices:
        # Не снимаем роль World of Warcraft у отклонённых/исключённых игроков.
        if role_id == WOW_ACCESS_ROLE_ID and blocked_wow_attempt:
            continue
        role = guild.get_role(role_id)
        if not role:
            continue
        has_role = role in member.roles
        wants_role = role_id in selected_ids
        if wants_role and not has_role:
            to_add.append(role)
        elif not wants_role and has_role:
            to_remove.append(role)
    try:
        if to_add:
            await member.add_roles(*to_add, reason=f"{selection_context}: выдача ролей")
        if to_remove:
            await member.remove_roles(*to_remove, reason=f"{selection_context}: снятие ролей")
    except Exception as e:
        await interaction.followup.send(f"❌ Ошибка изменения ролей: {e}", ephemeral=True)
        return

    parts = []
    if to_add:
        parts.append("Выданы: " + ", ".join(r.name for r in to_add))
    if to_remove:
        parts.append("Сняты: " + ", ".join(r.name for r in to_remove))
    if not parts:
        parts.append("Изменений нет — уже всё соответствует вашему выбору.")

    message_lines = [es("✅ ") + " | ".join(parts)]
    if blocked_guest_attempt:
        message_lines.append(es("⚠️ Роль 'Гость ArmA' вам не нужна и не может быть выдана: вы уже состоите "
                                 "в клане (состав 'Личный состав' или выше). Она предназначена только для тех, кто "
                                 "ещё не входит в клан."))
    if blocked_wow_attempt:
        message_lines.append(
            "⛔ Вы не можете повторно выбрать роль World of Warcraft: "
            "ранее ваша заявка была отклонена или вы были исключены из гильдии."
        )
    await interaction.followup.send("\n".join(message_lines), ephemeral=True)


class ServerIntroLayoutView(discord.ui.LayoutView):
    """Постоянное приветственное сообщение сервера (Components V2): описание
    сообщества, ссылки на платформы, игровые направления и меню выбора
    гостевых ролей. Заменяет прежнее отдельное embed-сообщение с выбором ролей."""
    def __init__(self):
        super().__init__(timeout=None)

        options = [discord.SelectOption(label=name, value=str(role_id)) for role_id, name in SELF_ASSIGN_ROLES]
        roles_select = discord.ui.Select(
            placeholder="Роли (чтобы снять - уберите галочку)",
            options=options, min_values=0, max_values=len(options),
            custom_id="self_assign_guest_roles"
        )

        async def _select_callback(interaction: discord.Interaction):
            await process_self_assign_selection(interaction, roles_select.values)
        roles_select.callback = _select_callback

        children = [
            discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{SERVER_INTRO_IMAGE_FILENAME}")),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.large),
            discord.ui.TextDisplay(SERVER_INTRO_TEXT),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.large),
            discord.ui.TextDisplay("## Платформы"),
        ]
        for text, url in SERVER_INTRO_LINKS:
            children.append(discord.ui.Section(
                text,
                accessory=discord.ui.Button(style=discord.ButtonStyle.link, url=url, label="Открыть")
            ))
        children += [
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.large),
            discord.ui.TextDisplay(SERVER_DIRECTIONS_TEXT),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay("### Открытые направления:\n* **World of Warcraft** (действующее, по заявке в разделе)\n* **DayZ** (неактуальное)\n* **Squad** (неактуальное)\n* **The Elder Scrolls** (неактуальное)"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay("### Закрытые направления:\n* **ArmA Reforger** (действующее, по заявке на сайте)\n\nДля дружественных сообществ и отрядов ниже можно получить гостевую роль."),
            # Блок ролей: разделитель -> подзаголовок -> меню выбора
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay("### Роли"),
            discord.ui.ActionRow(roles_select),
        ]
        self.add_item(discord.ui.Container(*children, accent_color=9881319))


async def ensure_self_assign_roles_message():
    """Обновляет постоянное приветственное сообщение с выбором ролей на месте."""
    channel = await client.fetch_channel(SELF_ASSIGN_CHANNEL_ID)
    image_path = os.path.join(IMAGES_DIR, SERVER_INTRO_IMAGE_FILENAME)
    if not os.path.exists(image_path):
        print(f"⚠️ Файл {image_path} не найден — приветственное сообщение сервера не обновлено.")
        return

    no_mentions = discord.AllowedMentions.none()
    anchors = load_json(ADMIN_ANCHORS_FILE, {})
    try:
        message = await _find_persistent_bot_message(
            channel,
            saved_message_ids=(
                anchors.get('server_intro_message_id'),
                anchors.get('self_assign_roles_message_id'),
            ),
            component_custom_ids=("self_assign_guest_roles",),
            legacy_titles=(es("🎮 Гостевые роли"),),
            history_limit=100,
        )

        image_file = discord.File(image_path, filename=SERVER_INTRO_IMAGE_FILENAME)
        if message is None:
            message = await channel.send(
                view=ServerIntroLayoutView(),
                file=image_file,
                allowed_mentions=no_mentions,
            )
        else:
            await _edit_persistent_components_v2_message(
                message,
                ServerIntroLayoutView(),
                attachments=[image_file],
            )

        anchors['server_intro_message_id'] = message.id

        # Если после предыдущей миграции осталась отдельная старая панель ролей,
        # удаляем только её — основное приветственное сообщение сохраняет свой ID.
        legacy_roles_id = anchors.get('self_assign_roles_message_id')
        if legacy_roles_id and str(legacy_roles_id) != str(message.id):
            try:
                legacy_message = await channel.fetch_message(int(legacy_roles_id))
                if client.user and legacy_message.author.id == client.user.id:
                    await legacy_message.delete()
            except discord.NotFound:
                pass
            except Exception as cleanup_error:
                print(f"⚠️ Не удалось удалить отдельную старую панель ролей: {cleanup_error}")

        anchors.pop('self_assign_roles_message_id', None)
        save_json(ADMIN_ANCHORS_FILE, anchors)
        print(f"✅ Приветственное сообщение сервера обновлено (ID: {message.id})")
    except Exception as e:
        # Не удаляем старое сообщение при временной ошибке редактирования.
        print(f"⚠️ Не удалось найти или обновить приветственное сообщение сервера: {e}")


class IgnoringCommandButtonView(discord.ui.View):
    """Кнопка на еженедельном отчёте проверки бойцов (см. check_spreadsheet) —
    доступна только комбату/заместителям (ADMIN_USER_IDS), показывается
    только для бойцов с >= 2 прошлыми фиксациями проблем и >= 30 дней
    в клане (см. MIN_PRIOR_FLAGS_FOR_IGNORING_BUTTON/MIN_DAYS_IN_CLAN_FOR_IGNORING_BUTTON).
    Целевой боец резолвится по message.id через CHECK_MESSAGES_FILE['button_targets']."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label=es("⚠️ Подтвердить неоднократное нарушение"),
                        style=discord.ButtonStyle.danger, custom_id="check_ignoring_command_confirm")
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(es("⛔ Доступно только комбату и его заместителям!"), ephemeral=True)
            return

        check_messages = load_json(CHECK_MESSAGES_FILE, {})
        target = (check_messages.get('button_targets') or {}).get(str(interaction.message.id))
        if not target:
            await interaction.response.send_message(
                es("❌ Не удалось определить бойца для этой кнопки (возможно, уже обработана ранее)."), ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        nickname = target['nickname']
        discord_user_id = target['discord_user_id']

        uid = await get_uid_by_nickname(nickname)
        if uid:
            result = await apply_ignoring_command_discipline(uid)
            status = result.get('status') if result else 'retryable_error'
            if status == 'retryable_error':
                await interaction.followup.send(es("⚠️ Временный сбой, попробуйте ещё раз позже."), ephemeral=True)
                return
            if status == 'profile_not_found':
                await interaction.followup.send(es("⚠️ Профиль на сайте не найден (возможно, был удалён)."), ephemeral=True)
            elif result and result.get('action'):
                word, verb = _disc_action_word_and_verb(result['action'])
                await interaction.followup.send(es(f"✅ Бойцу {nickname} {verb} {word}."), ephemeral=True)
            else:
                await interaction.followup.send(
                    es(f"ℹ️ Дисциплинарный лимит для {nickname} уже исчерпан (3 замечания и 3 выговора), "
                       "новое взыскание не добавлено."), ephemeral=True
                )
        else:
            applied = await apply_pending_ignoring_command_violation(discord_user_id, nickname)
            if applied.get('action_word'):
                extra = " Боец достиг порога исключения — роли в Discord сняты (discord-only режим)." if applied.get('expelled') else ""
                await interaction.followup.send(
                    es(f"✅ Боец {nickname} ещё не зарегистрирован на сайте — {applied['action_word']} сохранено "
                       f"и будет автоматически применено на сайте после его регистрации.{extra}"), ephemeral=True
                )
            else:
                await interaction.followup.send(
                    es(f"ℹ️ Дисциплинарный лимит (discord-only) для {nickname} уже исчерпан."), ephemeral=True
                )

        try:
            await interaction.message.edit(view=None)
        except Exception:
            pass
        async with _check_write_lock:
            fresh = load_json(CHECK_MESSAGES_FILE, {})
            fresh.get('button_targets', {}).pop(str(interaction.message.id), None)
            save_json(CHECK_MESSAGES_FILE, fresh)


class VacationModal(discord.ui.Modal, title=es("🏖️ Рапорт на отпуск")):
    start_date = discord.ui.TextInput(label="Дата начала (ДД.ММ.ГГГГ)", placeholder="15.08.2026", required=True, max_length=10)
    end_date = discord.ui.TextInput(label="Дата окончания (ДД.ММ.ГГГГ)", placeholder="22.08.2026", required=True, max_length=10)
    reason = discord.ui.TextInput(label="Причина отпуска", style=discord.TextStyle.paragraph, required=True, max_length=500)
    async def on_submit(self, interaction):
        await handle_vacation_request(interaction, interaction.user.display_name, self.start_date.value, self.end_date.value, self.reason.value, by_admin=False)


class AdminVacationModal(discord.ui.Modal, title=es("🏖️ Отпуск для бойца (комбат)")):
    player_name = discord.ui.TextInput(label="Позывной бойца с клантегом", placeholder="[En-Y]Killa", required=True, max_length=35)
    start_date = discord.ui.TextInput(label="Дата начала (ДД.ММ.ГГГГ)", placeholder="15.08.2026", required=True, max_length=10)
    end_date = discord.ui.TextInput(label="Дата окончания (ДД.ММ.ГГГГ)", placeholder="22.08.2026", required=True, max_length=10)
    reason = discord.ui.TextInput(label="Причина отпуска", style=discord.TextStyle.paragraph, required=True, max_length=500)
    async def on_submit(self, interaction):
        await handle_vacation_request(interaction, self.player_name.value, self.start_date.value, self.end_date.value, self.reason.value, by_admin=True)

class SendMessageModal(discord.ui.Modal, title=es("📝 Отправка обычного сообщения")):
    channel_id = discord.ui.TextInput(label="ID канала или ветки", required=True, max_length=20)
    message_text = discord.ui.TextInput(label="Текст сообщения", style=discord.TextStyle.paragraph, required=True, max_length=2000)
    async def on_submit(self, interaction):
        try:
            channel = await client.fetch_channel(int(self.channel_id.value))
            await channel.send(self.message_text.value)
            await interaction.response.send_message(es("✅ Сообщение отправлено!"), ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"❌ Ошибка: {e}", ephemeral=True)

class DeleteMessageModal(discord.ui.Modal, title=es("🗑️ Удаление сообщения")):
    channel_id = discord.ui.TextInput(label="ID канала или ветки", required=True, max_length=20)
    message_id = discord.ui.TextInput(label="ID сообщения", required=True, max_length=20)
    async def on_submit(self, interaction):
        try:
            channel = await client.fetch_channel(int(self.channel_id.value))
            message = await channel.fetch_message(int(self.message_id.value))
            await message.delete()
            await interaction.response.send_message(es("✅ Сообщение удалено!"), ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"❌ Ошибка: {e}", ephemeral=True)


class ExtractMessageModal(discord.ui.Modal, title=es("🔍 Извлечь код сообщения")):
    channel_id = discord.ui.TextInput(label="ID канала или ветки", required=True, max_length=20)
    message_id = discord.ui.TextInput(label="ID сообщения", required=True, max_length=20)
    async def on_submit(self, interaction):
        try:
            await extract_message_structure(interaction, int(self.channel_id.value), int(self.message_id.value))
        except Exception as e:
            await interaction.response.send_message(f"❌ Ошибка: {e}", ephemeral=True)


class EventCreateModal(discord.ui.Modal):
    def __init__(self, event_type=None, image_key=None, num_games=0, mandatory=True, created_by_discord_id=None):
        super().__init__(title=es("📅 Создание мероприятия"))
        if event_type not in EVENT_TYPE_CONFIG:
            raise ValueError('Для создания мероприятия необходимо выбрать тип с изображением.')
        self.event_type = event_type
        self.image_key = get_event_type_image_key(self.event_type)
        self.num_games = num_games
        self.mandatory = mandatory
        self.created_by_discord_id = created_by_discord_id
        self.event_title = discord.ui.TextInput(label="Название мероприятия", required=True, max_length=100)
        self.event_description = discord.ui.TextInput(label="Описание", style=discord.TextStyle.paragraph, required=True, max_length=1000)
        self.event_date = discord.ui.TextInput(label="Дата мероприятия (ДД.ММ.ГГГГ)", placeholder="01.12.2026", required=True, max_length=10)
        self.start_time = discord.ui.TextInput(label="Время начала (ЧЧ:ММ)", placeholder="19:30", required=True, max_length=5)
        self.end_time = discord.ui.TextInput(label="Время окончания (ЧЧ:ММ)", placeholder="22:00", required=True, max_length=5)
        self.add_item(self.event_title)
        self.add_item(self.event_description)
        self.add_item(self.event_date)
        self.add_item(self.start_time)
        self.add_item(self.end_time)

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            date_str = self.event_date.value.strip()
            start = MSK.localize(datetime.strptime(f"{date_str} {self.start_time.value.strip()}", "%d.%m.%Y %H:%M"))
            end = MSK.localize(datetime.strptime(f"{date_str} {self.end_time.value.strip()}", "%d.%m.%Y %H:%M"))
            if end <= start:
                end += timedelta(days=1)  # мероприятие переходит через полночь
            # Пересечения проверяем только для мероприятий игроков (канцелярия)
            error = validate_event_times(start, end, creating=True,
                                          check_overlap=(self.created_by_discord_id is not None))
            if error:
                await interaction.followup.send(es("❌ ") + error, ephemeral=True)
                return
            await create_event(self.event_title.value, self.event_description.value, start, end,
                                image_key=self.image_key, event_type=self.event_type,
                                num_games=self.num_games, mandatory=self.mandatory,
                                created_by_discord_id=self.created_by_discord_id)
            await interaction.followup.send(es("✅ Мероприятие создано!"), ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Ошибка: {e}", ephemeral=True)

class EventEditModal(discord.ui.Modal):
    def __init__(self, event_id, current_title, current_description, current_date, current_start_time, current_end_time,
                 image_key='none', event_type=None, num_games=0, mandatory=True):
        super().__init__(title=es("✏️ Редактирование мероприятия"))
        self.event_id = event_id
        self.image_key = image_key
        self.event_type = event_type
        self.num_games = num_games
        self.mandatory = mandatory
        self.event_title = discord.ui.TextInput(label="Название мероприятия", default=current_title, required=True, max_length=100)
        self.event_description = discord.ui.TextInput(label="Описание", style=discord.TextStyle.paragraph, default=current_description, required=True, max_length=1000)
        self.event_date = discord.ui.TextInput(label="Дата мероприятия (ДД.ММ.ГГГГ)", default=current_date, required=True, max_length=10)
        self.start_time = discord.ui.TextInput(label="Время начала (ЧЧ:ММ)", default=current_start_time, required=True, max_length=5)
        self.end_time = discord.ui.TextInput(label="Время окончания (ЧЧ:ММ)", default=current_end_time, required=True, max_length=5)
        self.add_item(self.event_title)
        self.add_item(self.event_description)
        self.add_item(self.event_date)
        self.add_item(self.start_time)
        self.add_item(self.end_time)

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            date_str = self.event_date.value.strip()
            start = MSK.localize(datetime.strptime(f"{date_str} {self.start_time.value.strip()}", "%d.%m.%Y %H:%M"))
            end = MSK.localize(datetime.strptime(f"{date_str} {self.end_time.value.strip()}", "%d.%m.%Y %H:%M"))
            if end <= start:
                end += timedelta(days=1)
            # При редактировании "начало в прошлом" не блокируем (идущее
            # мероприятие можно править), но лимит 6 часов действует всегда,
            # а пересечения проверяются для мероприятий игроков, если правит
            # не командование.
            edited_event = read_json(EVENTS_FILE, {}).get(self.event_id, {})
            check_overlap = (edited_event.get('created_by_discord_id') is not None
                             and interaction.user.id not in ADMIN_USER_IDS)
            error = validate_event_times(start, end, creating=False, check_overlap=check_overlap,
                                          exclude_event_id=self.event_id)
            if error:
                await interaction.followup.send(es("❌ ") + error, ephemeral=True)
                return
            await update_event(self.event_id, self.event_title.value, self.event_description.value, start, end,
                                image_key=self.image_key, event_type=self.event_type,
                                num_games=self.num_games, mandatory=self.mandatory)
            await interaction.followup.send(es("✅ Мероприятие обновлено!"), ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Ошибка: {e}", ephemeral=True)

class EventSetupView(discord.ui.View):
    """Шаг настройки мероприятия. Сначала обязательно выбирается тип,
    затем при необходимости — число матчей и обязательность отметок.
    Для player_mode остаются прежние ограничения канцелярии: официальные
    проектные/ротационные типы недоступны, отметки необязательны.
    """
    def __init__(self, player_mode: bool = False, created_by_discord_id: int = None):
        super().__init__(timeout=180)
        self.player_mode = player_mode
        self.created_by_discord_id = created_by_discord_id
        self.event_type = None
        self.image_key = 'none'
        self.num_games = 0
        self.mandatory = not player_mode

        type_options = []
        for key, config in EVENT_TYPE_CONFIG.items():
            if player_mode and not config.get('player_allowed', False):
                continue
            type_options.append(discord.SelectOption(
                label=config['label'][:100], value=key,
                emoji='🕓' if config.get('rotational') else '🧩'
            ))
        self.type_select = discord.ui.Select(
            placeholder='🧩 Выберите тип мероприятия (обязательно)...',
            options=type_options, min_values=1, max_values=1, row=0
        )
        self.type_select.callback = self._type_cb
        self.add_item(self.type_select)

        if not player_mode:
            games_options = [discord.SelectOption(label=f"{n} {pluralize_games(n)}", value=str(n), default=(n == 0)) for n in range(MAX_GAMES + 1)]
            self.games_select = discord.ui.Select(placeholder="🎮 Количество игр...", options=games_options, row=1)
            self.games_select.callback = self._games_cb
            self.add_item(self.games_select)

            mandatory_options = [
                discord.SelectOption(label="Отметки обязательны", value="yes", emoji="✅", default=True),
                discord.SelectOption(label="Отметки необязательны", value="no", emoji="🚫"),
            ]
            self.mandatory_select = discord.ui.Select(placeholder="📌 Обязательность отметок...", options=mandatory_options, row=2)
            self.mandatory_select.callback = self._mandatory_cb
            self.add_item(self.mandatory_select)

        next_btn = discord.ui.Button(label=es("➡️ Далее"), style=discord.ButtonStyle.primary, row=3)
        next_btn.callback = self._next_cb
        self.add_item(next_btn)

    async def _type_cb(self, interaction):
        self.event_type = self.type_select.values[0]
        self.image_key = get_event_type_image_key(self.event_type)
        if EVENT_TYPE_CONFIG[self.event_type].get('always_optional'):
            self.mandatory = False
        await interaction.response.defer()

    async def _games_cb(self, interaction):
        self.num_games = int(self.games_select.values[0])
        await interaction.response.defer()

    async def _mandatory_cb(self, interaction):
        self.mandatory = (self.mandatory_select.values[0] == 'yes')
        await interaction.response.defer()

    async def _next_cb(self, interaction):
        if not self.event_type:
            await interaction.response.send_message(
                es('⛔ Сначала выберите тип мероприятия.'), ephemeral=True
            )
            return
        self.stop()
        await interaction.response.send_modal(EventCreateModal(
            event_type=self.event_type, image_key=self.image_key,
            num_games=self.num_games, mandatory=self.mandatory,
            created_by_discord_id=self.created_by_discord_id
        ))


class EventEditSetupView(discord.ui.View):
    """Редактирование типа мероприятия. Старые мероприятия получают пункт
    «Оставить текущий тип», поэтому их image_key и вложения не меняются,
    пока администратор явно не выберет новый тип из справочника.
    """
    def __init__(self, event_id):
        super().__init__(timeout=180)
        self.event_id = event_id
        events = load_json(EVENTS_FILE, {})
        event = events.get(event_id, {})
        self.is_player_event = event.get('created_by_discord_id') is not None
        self.event_type = '__keep__'
        self.image_key = event.get('image_key', 'none')
        self.original_image_key = self.image_key
        self.num_games = event.get('num_games', 0)
        self.mandatory = event.get('mandatory', True)

        current_type_key = get_event_type_key(event)
        current_label = (
            'текущий старый формат' if current_type_key == 'general'
            else get_event_type_label(event)
        )
        type_options = [discord.SelectOption(
            label=f'Оставить текущий тип: {current_label}'[:100],
            value='__keep__', emoji='⏮️', default=True
        )]
        for key, config in EVENT_TYPE_CONFIG.items():
            if self.is_player_event and not config.get('player_allowed', False):
                continue
            type_options.append(discord.SelectOption(
                label=config['label'][:100], value=key,
                emoji='🕓' if config.get('rotational') else '🧩'
            ))
        self.type_select = discord.ui.Select(
            placeholder='🧩 Тип мероприятия...', options=type_options,
            min_values=1, max_values=1, row=0
        )
        self.type_select.callback = self._type_cb
        self.add_item(self.type_select)

        if not self.is_player_event:
            games_options = [discord.SelectOption(label=f"{n} {pluralize_games(n)}", value=str(n), default=(n == self.num_games)) for n in range(MAX_GAMES + 1)]
            self.games_select = discord.ui.Select(placeholder="🎮 Количество игр...", options=games_options, row=1)
            self.games_select.callback = self._games_cb
            self.add_item(self.games_select)

            mandatory_options = [
                discord.SelectOption(label="Отметки обязательны", value="yes", emoji="✅", default=self.mandatory),
                discord.SelectOption(label="Отметки необязательны", value="no", emoji="🚫", default=(not self.mandatory)),
            ]
            self.mandatory_select = discord.ui.Select(placeholder="📌 Обязательность отметок...", options=mandatory_options, row=2)
            self.mandatory_select.callback = self._mandatory_cb
            self.add_item(self.mandatory_select)

        next_btn = discord.ui.Button(label=es("➡️ Далее"), style=discord.ButtonStyle.primary, row=3)
        next_btn.callback = self._next_cb
        self.add_item(next_btn)

    async def _type_cb(self, interaction):
        selected = self.type_select.values[0]
        self.event_type = selected
        if selected == '__keep__':
            self.image_key = self.original_image_key
        else:
            self.image_key = get_event_type_image_key(selected)
            if EVENT_TYPE_CONFIG[selected].get('always_optional'):
                self.mandatory = False
        await interaction.response.defer()

    async def _games_cb(self, interaction):
        self.num_games = int(self.games_select.values[0])
        await interaction.response.defer()

    async def _mandatory_cb(self, interaction):
        self.mandatory = (self.mandatory_select.values[0] == 'yes')
        await interaction.response.defer()

    async def _next_cb(self, interaction):
        self.stop()
        await open_edit_modal(
            interaction, self.event_id, image_key=self.image_key,
            event_type=self.event_type, num_games=self.num_games,
            mandatory=self.mandatory
        )


class WeeklyEventSetupView(discord.ui.View):
    """Настройка еженедельного шаблона: день, обязательный тип, число матчей и отметки."""
    def __init__(self, weekly_id=None, defaults=None):
        super().__init__(timeout=180)
        self.weekly_id = weekly_id
        self.defaults = defaults or {}
        self.day_of_week = self.defaults.get('day_of_week', 'sat')
        has_saved_type = bool(self.defaults.get('event_type') or self.defaults.get('image_key'))
        if has_saved_type:
            self.event_type = self.defaults.get('event_type') or get_event_type_key(self.defaults.get('image_key', 'none'))
            if self.event_type not in EVENT_TYPE_CONFIG:
                self.event_type = 'general'
        else:
            self.event_type = None
        self.image_key = (
            self.defaults.get('image_key')
            if self.defaults.get('image_key')
            else get_event_type_image_key(self.event_type) if self.event_type else 'none'
        )
        self.num_games = self.defaults.get('num_games', 0)
        self.mandatory = self.defaults.get('mandatory', True)
        if self.event_type and get_event_type_config(self.event_type).get('always_optional'):
            self.mandatory = False

        day_options = [
            discord.SelectOption(label=name, value=key, default=(key == self.day_of_week))
            for key, name in WEEKDAY_NAMES.items()
        ]
        self.day_select = discord.ui.Select(placeholder="📅 День недели...", options=day_options, row=0)
        self.day_select.callback = self._day_callback
        self.add_item(self.day_select)

        type_options = [
            discord.SelectOption(
                label=config['label'][:100], value=key,
                emoji='🕓' if config.get('rotational') else '🧩',
                default=(key == self.event_type)
            )
            for key, config in EVENT_TYPE_CONFIG.items()
        ]
        self.type_select = discord.ui.Select(
            placeholder="🧩 Тип мероприятия (обязательно)...", options=type_options,
            min_values=1, max_values=1, row=1
        )
        self.type_select.callback = self._type_callback
        self.add_item(self.type_select)

        games_options = [discord.SelectOption(label=f"{n} {pluralize_games(n)}", value=str(n), default=(n == self.num_games)) for n in range(MAX_GAMES + 1)]
        self.games_select = discord.ui.Select(placeholder="🎮 Количество игр...", options=games_options, row=2)
        self.games_select.callback = self._games_callback
        self.add_item(self.games_select)

        mandatory_options = [
            discord.SelectOption(label="Отметки обязательны", value="yes", emoji="✅", default=self.mandatory),
            discord.SelectOption(label="Отметки необязательны", value="no", emoji="🚫", default=(not self.mandatory)),
        ]
        self.mandatory_select = discord.ui.Select(placeholder="📌 Обязательность отметок...", options=mandatory_options, row=3)
        self.mandatory_select.callback = self._mandatory_callback
        self.add_item(self.mandatory_select)

        next_btn = discord.ui.Button(label=es("➡️ Далее"), style=discord.ButtonStyle.primary, row=4)
        next_btn.callback = self._next_callback
        self.add_item(next_btn)

    async def _day_callback(self, interaction):
        self.day_of_week = self.day_select.values[0]
        await interaction.response.defer()

    async def _type_callback(self, interaction):
        self.event_type = self.type_select.values[0]
        self.image_key = get_event_type_image_key(self.event_type)
        if EVENT_TYPE_CONFIG[self.event_type].get('always_optional'):
            self.mandatory = False
        await interaction.response.defer()

    async def _games_callback(self, interaction):
        self.num_games = int(self.games_select.values[0])
        await interaction.response.defer()

    async def _mandatory_callback(self, interaction):
        self.mandatory = (self.mandatory_select.values[0] == "yes")
        await interaction.response.defer()

    async def _next_callback(self, interaction):
        if self.event_type not in EVENT_TYPE_CONFIG:
            await interaction.response.send_message(
                es('⛔ Выберите тип мероприятия с изображением.'), ephemeral=True
            )
            return
        self.stop()
        await interaction.response.send_modal(
            WeeklyEventModal(weekly_id=self.weekly_id, day_of_week=self.day_of_week,
                             image_key=self.image_key, event_type=self.event_type,
                             num_games=self.num_games, mandatory=self.mandatory,
                             defaults=self.defaults)
        )


class WeeklyEventModal(discord.ui.Modal):
    def __init__(self, weekly_id=None, day_of_week='sat', image_key='none', event_type=None, num_games=0, mandatory=True, defaults=None):
        super().__init__(title=es("🔁 Еженедельное мероприятие"))
        self.weekly_id = weekly_id
        self.day_of_week = day_of_week
        self.image_key = image_key
        self.event_type = event_type
        self.num_games = num_games
        self.mandatory = mandatory
        defaults = defaults or {}
        self.name_input = discord.ui.TextInput(label="Название", default=clean_event_title(defaults.get('name', '')), required=True, max_length=100)
        self.description_input = discord.ui.TextInput(label="Описание", style=discord.TextStyle.paragraph, default=defaults.get('description', ''), required=True, max_length=1000)
        self.start_time_input = discord.ui.TextInput(label="Время начала (ЧЧ:ММ)", default=defaults.get('start_time', '16:30'), required=True, max_length=5)
        self.end_time_input = discord.ui.TextInput(label="Время окончания (ЧЧ:ММ)", default=defaults.get('end_time', '19:30'), required=True, max_length=5)
        self.add_item(self.name_input)
        self.add_item(self.description_input)
        self.add_item(self.start_time_input)
        self.add_item(self.end_time_input)

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            start_h, start_m = map(int, self.start_time_input.value.strip().split(':'))
            end_h, end_m = map(int, self.end_time_input.value.strip().split(':'))

            weekly_events = load_json(WEEKLY_EVENTS_FILE, {})
            entry = {
                'name': self.name_input.value,
                'description': self.description_input.value,
                'day_of_week': self.day_of_week,
                'start_time': f"{start_h:02d}:{start_m:02d}",
                'end_time': f"{end_h:02d}:{end_m:02d}",
                'image_key': self.image_key,
                'event_type': self.event_type,
                'num_games': self.num_games,
                'mandatory': self.mandatory
            }
            weekly_id = self.weekly_id or str(uuid.uuid4())
            weekly_events[weekly_id] = entry
            save_json(WEEKLY_EVENTS_FILE, weekly_events)
            await interaction.followup.send(es(f"✅ Еженедельное мероприятие «{entry['name']}» сохранено!"), ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Ошибка: {e}", ephemeral=True)


class WeeklyEventsManageSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        weekly_events = load_json(WEEKLY_EVENTS_FILE, {})
        # Пропускаем служебный ключ '_seeded' (флаг однократной инициализации
        # дефолтных шаблонов, см. ensure_weekly_events_file) — без этой
        # проверки он попадал бы в список выбора как мусорная "запись
        # мероприятия" и ронял бы .get('name', wid) с AttributeError,
        # так как значение '_seeded' — булево True, а не словарь.
        options = [discord.SelectOption(label=entry.get('name', wid)[:100], value=wid)
                   for wid, entry in weekly_events.items() if wid != '_seeded']
        if options:
            self.select = discord.ui.Select(placeholder="🔁 Выберите мероприятие для управления...", options=options[:MAX_SELECT_OPTIONS], row=0)
            self.select.callback = self._select_callback
            self.add_item(self.select)
        add_btn = discord.ui.Button(label=es("➕ Добавить новое"), style=discord.ButtonStyle.success, row=1)
        add_btn.callback = self._add_callback
        self.add_item(add_btn)

    async def _select_callback(self, interaction):
        weekly_id = self.select.values[0]
        weekly_events = load_json(WEEKLY_EVENTS_FILE, {})
        entry = weekly_events.get(weekly_id)
        if not entry:
            await interaction.response.send_message(es("❌ Не найдено!"), ephemeral=True)
            return
        text = (
            f"**{entry['name']}**\n\n{entry['description']}\n\n"
            f"День: {WEEKDAY_NAMES.get(entry['day_of_week'], entry['day_of_week'])}\n"
            f"Время: {entry['start_time']} - {entry['end_time']}\n"
            f"Тип мероприятия: {get_event_type_label(entry)}\n"
            f"Матчей: {entry.get('num_games', 0)}\n"
            f"Обязательны ли отметки: {'Да' if entry.get('mandatory', True) else 'Нет'}"
        )
        await interaction.response.send_message(text, view=WeeklyEventManageActionsView(weekly_id), ephemeral=True)

    async def _add_callback(self, interaction):
        await interaction.response.send_message(
            es("📅 Настройте новое еженедельное мероприятие:"),
            view=WeeklyEventSetupView(), ephemeral=True
        )


class WeeklyEventManageActionsView(discord.ui.View):
    def __init__(self, weekly_id):
        super().__init__(timeout=180)
        self.weekly_id = weekly_id

    @discord.ui.button(label=es("✏️ Редактировать"), style=discord.ButtonStyle.primary)
    async def edit_btn(self, interaction, button):
        weekly_events = load_json(WEEKLY_EVENTS_FILE, {})
        entry = weekly_events.get(self.weekly_id)
        if not entry:
            await interaction.response.send_message(es("❌ Не найдено!"), ephemeral=True)
            return
        await interaction.response.send_message(
            es("📅 Измените день и тип мероприятия (или оставьте как есть) и нажмите Далее:"),
            view=WeeklyEventSetupView(weekly_id=self.weekly_id, defaults=entry), ephemeral=True
        )

    @discord.ui.button(label=es("🗑️ Удалить"), style=discord.ButtonStyle.danger)
    async def delete_btn(self, interaction, button):
        weekly_events = load_json(WEEKLY_EVENTS_FILE, {})
        if self.weekly_id in weekly_events:
            name = weekly_events[self.weekly_id].get('name', self.weekly_id)
            del weekly_events[self.weekly_id]
            save_json(WEEKLY_EVENTS_FILE, weekly_events)
            await interaction.response.send_message(es(f"✅ «{name}» удалено."), ephemeral=True)
        else:
            await interaction.response.send_message(es("❌ Не найдено!"), ephemeral=True)


async def clear_logging_thread():
    """Удаляет все сообщения бота из ветки логирования (не трогая сообщения
    других пользователей, если такие там окажутся).

    Использует discord.Thread.purge() с bulk=True — это ОДИН запрос на
    группу до 100 сообщений (для сообщений младше 14 дней), а не отдельный
    запрос на КАЖДОЕ удаляемое сообщение. При типичном логе в сотни-тысячи
    строк построчное удаление занимало минуты; purge справляется за секунды.
    Сообщения старше 14 дней discord.py автоматически переключает на
    поштучное удаление внутри purge() — это уже встроенное поведение
    библиотеки, дополнительно ничего реализовывать не нужно."""
    thread_id = await get_logging_thread_id()
    if not thread_id:
        return 0
    thread = await client.fetch_channel(thread_id)
    try:
        deleted_messages = await thread.purge(limit=None, check=lambda m: m.author.id == client.user.id, bulk=True)
        return len(deleted_messages)
    except Exception as e:
        print(f"⚠️ Ошибка при очистке ветки логирования через purge(): {e}")
        return 0


class ConfirmClearLogsView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=60)

    @discord.ui.button(label=es("✅ Да, очистить логи"), style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            deleted = await clear_logging_thread()
            await interaction.followup.send(es(f"✅ Удалено сообщений: **{deleted}**."), ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Ошибка: {e}", ephemeral=True)

    @discord.ui.button(label=es("🚫 Отмена"), style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        await interaction.response.send_message(es("🚫 Очистка отменена."), ephemeral=True)


class TechnicalWarningComposeModal(discord.ui.Modal):
    def __init__(self, mode: str):
        title = "Рассылка: онлайн" if mode == "online" else "Рассылка: не наблюдались онлайн"
        super().__init__(title=es(title))
        self.mode = mode
        self.message_text = discord.ui.TextInput(
            label="Текст для рассылки",
            style=discord.TextStyle.paragraph,
            placeholder="Введите полный текст сообщения для личных сообщений...",
            required=True,
            min_length=5,
            max_length=1900,
        )
        self.add_item(self.message_text)

    async def on_submit(self, interaction):
        if interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(es("⛔ Доступно только администраторам."), ephemeral=True)
            return
        message = self.message_text.value.strip()
        if len(message) < 5:
            await interaction.response.send_message(es("❌ Текст слишком короткий."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = await _tech_warning_resolve_guild()
        if guild is None:
            await interaction.followup.send(es("❌ Не удалось определить сервер."), ephemeral=True)
            return
        snapshot = _tech_warning_candidate_snapshot(guild, self.mode, message)
        preview = _tech_warning_preview_text(self.mode, snapshot)
        preview_embed = discord.Embed(
            title=es("Предпросмотр сообщения для рассылки"),
            description=preview,
            color=discord.Color.orange(),
        )
        for index in range(0, len(message), 1024):
            chunk = message[index:index + 1024]
            field_name = "Текст сообщения" if index == 0 else "Текст сообщения (продолжение)"
            preview_embed.add_field(name=field_name, value=chunk, inline=False)
        await interaction.followup.send(
            embed=preview_embed,
            view=TechnicalWarningConfirmView(self.mode, message, interaction.user.id),
            ephemeral=True,
        )


class TechnicalWarningConfirmView(discord.ui.View):
    def __init__(self, mode: str, message: str, author_id: int):
        super().__init__(timeout=300)
        self.mode = mode
        self.message = message
        self.author_id = author_id

    @discord.ui.button(label=es("✅ Подтвердить запуск"), style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if interaction.user.id not in ADMIN_USER_IDS or interaction.user.id != self.author_id:
            await interaction.response.send_message(es("⛔ Подтвердить запуск может только открывший предпросмотр администратор."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        success, result = await _tech_warning_start_campaign(self.mode, self.message, interaction.user.id)
        if not success:
            await interaction.followup.send(f"❌ {result}", ephemeral=True)
            return
        counts = _tech_warning_campaign_counts(result)
        await interaction.followup.send(
            es(f"✅ Кампания `{result['id']}` создана. В очередь добавлено: **{counts['queued']}**.\nСостояние: **{result['status']}**."),
            ephemeral=True,
        )
        self.stop()

    @discord.ui.button(label=es("Отмена"), style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        if interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(es("⛔ Доступно только администраторам."), ephemeral=True)
            return
        await interaction.response.send_message(es("🚫 Запуск отменён. Никакие сообщения не отправлены."), ephemeral=True)
        self.stop()


class TechnicalWarningCompetitorIdsModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title=es("🚫 Черный список ID — исключения"))
        self.add_ids = discord.ui.TextInput(
            label="Добавить ID (по одному в строке)",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=3500,
        )
        self.remove_ids = discord.ui.TextInput(
            label="Удалить ID (по одному в строке)",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=3500,
        )
        self.add_item(self.add_ids)
        self.add_item(self.remove_ids)

    async def on_submit(self, interaction):
        if interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(es("⛔ Доступно только администраторам."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        add_ids, invalid_add = _tech_warning_parse_ids(self.add_ids.value)
        remove_ids, invalid_remove = _tech_warning_parse_ids(self.remove_ids.value)
        current = _tech_warning_competitor_ids()
        before = set(current)
        add_ids.difference_update(remove_ids)
        added_count = len(add_ids - before)
        removed_count = len(remove_ids.intersection(before))
        current.update(add_ids)
        current.difference_update(remove_ids)
        TECH_WARNING_STATE["competitor_ids"] = sorted(current)
        _tech_warning_save_state()
        persisted = await _tech_warning_persist_state_durable()
        details = [
            ("✅ Список сохранён." if persisted else "⚠️ Список изменён в памяти, но хранилище не подтвердило запись."),
            f"Сейчас в нём **{len(current)}** ID.",
            f"Новых ID добавлено: **{added_count}**, удалено: **{removed_count}**.",
        ]
        invalid = invalid_add + invalid_remove
        if invalid:
            details.append("Некорректных значений пропущено: " + str(len(invalid)) + ".")
            details.append("Примеры: " + ", ".join(invalid[:5]))
        details.append("ID из черного списка исключаются из будущих кампаний и перепроверяются перед отправкой.")
        await interaction.followup.send("\n".join(details), ephemeral=True)


def _make_layout_button(label, style, custom_id, callback):
    """Создаёт кнопку для ActionRow в Components V2 и привязывает callback."""
    button = discord.ui.Button(
        label=es(label),
        style=style,
        custom_id=custom_id
    )
    button.callback = callback
    return button


class TechnicalWarningPanelView(discord.ui.LayoutView):
    """Панель рассылки на Components V2."""
    def __init__(self):
        super().__init__(timeout=None)

        children = [
            discord.ui.TextDisplay(TECH_WARNING_PANEL_TEXT),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.large),
            discord.ui.TextDisplay("### Запуск рассылки"),
            discord.ui.ActionRow(
                _make_layout_button(
                    "📨 Уведомить наблюдавшихся онлайн", discord.ButtonStyle.primary,
                    "technical_warning_start_online", self.start_online
                ),
                _make_layout_button(
                    "🌙 Уведомить не наблюдавшихся онлайн", discord.ButtonStyle.secondary,
                    "technical_warning_start_offline", self.start_offline
                ),
            ),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay("### Управление рассылкой"),
            discord.ui.ActionRow(
                _make_layout_button("⏸ Пауза", discord.ButtonStyle.secondary,
                                    "technical_warning_pause", self.pause_campaign),
                _make_layout_button("▶ Продолжить", discord.ButtonStyle.success,
                                    "technical_warning_resume", self.resume_campaign),
                _make_layout_button("⏹ Остановить", discord.ButtonStyle.danger,
                                    "technical_warning_stop", self.stop_campaign),
            ),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay("### Контроль и статистика"),
            discord.ui.ActionRow(
                _make_layout_button("📊 Статистика", discord.ButtonStyle.primary,
                                    "technical_warning_stats", self.show_stats),
                _make_layout_button("🚫 Черный список", discord.ButtonStyle.secondary,
                                    "technical_warning_competitor_ids", self.manage_competitors),
            ),
        ]
        self.add_item(discord.ui.Container(*children, accent_color=9881319))

    async def _admin_check(self, interaction):
        if interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(
                es("⛔ Доступно только комбату и его заместителям!"), ephemeral=True
            )
            return False
        return True

    async def start_online(self, interaction: discord.Interaction):
        if await self._admin_check(interaction):
            await interaction.response.send_modal(TechnicalWarningComposeModal("online"))

    async def start_offline(self, interaction: discord.Interaction):
        if await self._admin_check(interaction):
            await interaction.response.send_modal(TechnicalWarningComposeModal("offline"))

    async def pause_campaign(self, interaction: discord.Interaction):
        if not await self._admin_check(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        success, message = await _tech_warning_set_campaign_status("pause")
        await interaction.followup.send(("✅ " if success else "⚠️ ") + message, ephemeral=True)

    async def resume_campaign(self, interaction: discord.Interaction):
        if not await self._admin_check(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        success, message = await _tech_warning_set_campaign_status("resume")
        await interaction.followup.send(("✅ " if success else "⚠️ ") + message, ephemeral=True)

    async def stop_campaign(self, interaction: discord.Interaction):
        if not await self._admin_check(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        success, message = await _tech_warning_set_campaign_status("stop")
        await interaction.followup.send(("✅ " if success else "⚠️ ") + message, ephemeral=True)

    async def show_stats(self, interaction: discord.Interaction):
        if not await self._admin_check(interaction):
            return
        await interaction.response.send_message(_tech_warning_stats_text(), ephemeral=True)

    async def manage_competitors(self, interaction: discord.Interaction):
        if not await self._admin_check(interaction):
            return
        await interaction.response.send_modal(TechnicalWarningCompetitorIdsModal())


class AdminMainMenuView(discord.ui.LayoutView):
    """Главная панель комбата и заместителей на Components V2."""
    def __init__(self):
        super().__init__(timeout=None)

        started_str = BOT_STARTED_AT.strftime('%d.%m.%Y %H:%M')
        main_children = [
            discord.ui.TextDisplay(
                "## 🛠️ Панель бота для комбата и заместителей\n"
                "Здесь вы можете управлять функциями бота через кнопки. "
                "Доступные инструменты сгруппированы по назначению.\n"
                f"*Последний запуск бота: {started_str} МСК*"
            ),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.large),
            discord.ui.TextDisplay("### 📅 Мероприятия"),
            discord.ui.ActionRow(
                _make_layout_button("📅 Создание единоразового мероприятия", discord.ButtonStyle.primary,
                                    "admin_create_event", self.create_event_button),
                _make_layout_button("🔁 Управление шаблонами еженедельных мероприятий", discord.ButtonStyle.secondary,
                                    "admin_weekly_events", self.weekly_events_button),
            ),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay("### 💬 Сообщения"),
            discord.ui.ActionRow(
                _make_layout_button("📝 Отправка обычного сообщения от имени бота", discord.ButtonStyle.success,
                                    "admin_send_message", self.send_message_button),
                _make_layout_button("🗑️ Удаление сообщения", discord.ButtonStyle.danger,
                                    "admin_delete_message", self.delete_message_button),
            ),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay("### 🏖️ Отпуска"),
            discord.ui.ActionRow(
                _make_layout_button("🏖️ Принудительный отпуск для бойца", discord.ButtonStyle.primary,
                                    "admin_vacation_for_player", self.vacation_for_player_button),
                _make_layout_button("🏖️ Список активных отпусков", discord.ButtonStyle.secondary,
                                    "admin_vacation_list", self.vacation_list_button),
            ),
        ]
        utility_children = [
            discord.ui.TextDisplay("### 🔍 Проверки и инструменты"),
            discord.ui.ActionRow(
                _make_layout_button("🔍 Принудительная проверка таблицы", discord.ButtonStyle.success,
                                    "admin_check_table", self.check_table_button),
                _make_layout_button("🔍 Извлечение кода сообщения", discord.ButtonStyle.secondary,
                                    "admin_extract_message", self.extract_message_button),
                _make_layout_button("🔄 Обновление оформления сообщений бота", discord.ButtonStyle.primary,
                                    "admin_refresh_templates", self.refresh_templates_button),
            ),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay("### ⚙️ Управление ботом"),
            discord.ui.ActionRow(
                _make_layout_button("🧹 Очистка логов", discord.ButtonStyle.danger,
                                    "admin_clear_logs", self.clear_logs_button),
                _make_layout_button("🔧 Принудительный перезапуск бота", discord.ButtonStyle.danger,
                                    "admin_force_restart", self.force_restart_button),
            ),
        ]
        # Discord ограничивает каждый Container десятью непосредственными детьми.
        self.add_item(discord.ui.Container(*main_children, accent_color=9881319))
        self.add_item(discord.ui.Container(*utility_children, accent_color=9881319))

    async def _admin_check(self, interaction):
        if interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(
                es("⛔ Доступно только комбату и его заместителям!"), ephemeral=True
            )
            return False
        return True

    async def create_event_button(self, interaction: discord.Interaction):
        if not await self._admin_check(interaction):
            return
        view = EventSetupView()
        await interaction.response.send_message(
            es("📅 Настройте параметры мероприятия и нажмите Далее:"),
            view=view, ephemeral=True
        )

    async def weekly_events_button(self, interaction: discord.Interaction):
        if not await self._admin_check(interaction):
            return
        ensure_weekly_events_file()
        await interaction.response.send_message(
            es("🔁 Управление еженедельными мероприятиями:"),
            view=WeeklyEventsManageSelectView(), ephemeral=True
        )

    async def send_message_button(self, interaction: discord.Interaction):
        if await self._admin_check(interaction):
            await interaction.response.send_modal(SendMessageModal())

    async def delete_message_button(self, interaction: discord.Interaction):
        if await self._admin_check(interaction):
            await interaction.response.send_modal(DeleteMessageModal())

    async def vacation_for_player_button(self, interaction: discord.Interaction):
        if await self._admin_check(interaction):
            await interaction.response.send_modal(AdminVacationModal())

    async def vacation_list_button(self, interaction: discord.Interaction):
        if await self._admin_check(interaction):
            await show_vacation_list(interaction)

    async def check_table_button(self, interaction: discord.Interaction):
        if not await self._admin_check(interaction):
            return
        if check_lock.locked():
            await interaction.response.send_message(es("⚠️ Проверка уже выполняется!"), ephemeral=True)
            return
        await interaction.response.send_message(es("🔍 Запускаю проверку таблицы..."), ephemeral=True)
        await check_spreadsheet()

    async def extract_message_button(self, interaction: discord.Interaction):
        if await self._admin_check(interaction):
            await interaction.response.send_modal(ExtractMessageModal())

    async def refresh_templates_button(self, interaction: discord.Interaction):
        if not await self._admin_check(interaction):
            return
        await interaction.response.send_message(
            es("🔄 Начинаю обновление шаблонов всех сообщений...\n"
               "Это может занять несколько минут."),
            ephemeral=True
        )
        (ev_updated, ev_errors, vac_updated, vac_errors,
         anchors_fixed, anketa_updated, anketa_errors) = await update_all_templates()
        await interaction.followup.send(
            es(f"📅 Мероприятий обновлено: **{ev_updated}** (ошибок: {ev_errors})\n"
               f"🏖️ Отпусков обновлено: **{vac_updated}** (ошибок: {vac_errors})\n"
               f"🛠️ Якорных сообщений обновлено: **{anchors_fixed}**\n"
               f"📝 Анкет ресинхронизировано: **{anketa_updated}** (ошибок: {anketa_errors})"),
            ephemeral=True
        )

    async def clear_logs_button(self, interaction: discord.Interaction):
        if not await self._admin_check(interaction):
            return
        await interaction.response.send_message(
            es("⚠️ Это удалит все сообщения бота в ветке логирования. Продолжить?"),
            view=ConfirmClearLogsView(), ephemeral=True
        )

    async def force_restart_button(self, interaction: discord.Interaction):
        if not await self._admin_check(interaction):
            return
        await interaction.response.send_message(
            es("🔧 Перезапускаю бота... Новый процесс запустится через несколько секунд."),
            ephemeral=True
        )
        await asyncio.sleep(1)
        await force_restart_bot()


class VacationRulesView(discord.ui.View):
    """Временная кнопка под правилами, показанными в канцелярии."""
    def __init__(self):
        # Сообщение с правилами ephemeral, поэтому view не нужно
        # регистрировать как постоянный при запуске бота.
        super().__init__(timeout=600)

    @discord.ui.button(
        label=es("📝 Перейти к форме рапорта на отпуск"),
        style=discord.ButtonStyle.primary,
    )
    async def open_vacation_form(self, interaction, button):
        await interaction.response.send_modal(VacationModal())


class VacationApprovalView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
    def get_nickname_by_message(self, interaction):
        vacations = read_json(VACATIONS_FILE, {})
        for nickname, data in vacations.items():
            # Новая схема хранит заявку на утверждение отдельно от готовой
            # публикации в канале отпусков. Fallback оставлен для старых заявок.
            approval_message_id = data.get('approval_message_id')
            if approval_message_id == interaction.message.id:
                return nickname
            if (data.get('status') == 'pending'
                    and data.get('message_id') == interaction.message.id):
                return nickname
        return None
    @discord.ui.button(label=es("✅ Утвердить отпуск"), style=discord.ButtonStyle.success, custom_id="vacation_approve")
    async def approve_button(self, interaction, button):
        if interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(es("⛔ Доступно только комбату и его заместителям!"), ephemeral=True)
            return
        nickname = self.get_nickname_by_message(interaction)
        if not nickname:
            await interaction.response.send_message(es("❌ Отпуск не найден!"), ephemeral=True)
            return
        await approve_vacation(interaction, nickname)
    @discord.ui.button(label=es("❌ Отклонить отпуск"), style=discord.ButtonStyle.danger, custom_id="vacation_reject")
    async def reject_button(self, interaction, button):
        if interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(es("⛔ Доступно только комбату и его заместителям!"), ephemeral=True)
            return
        nickname = self.get_nickname_by_message(interaction)
        if not nickname:
            await interaction.response.send_message(es("❌ Отпуск не найден!"), ephemeral=True)
            return
        await reject_vacation(interaction, nickname)


class VacationMessageView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
    def get_nickname_by_message(self, interaction):
        vacations = read_json(VACATIONS_FILE, {})
        for nickname, data in vacations.items():
            if data.get('message_id') == interaction.message.id:
                return nickname
        return None
    @discord.ui.button(label=es("✅ Завершить мой отпуск досрочно"), style=discord.ButtonStyle.success, custom_id="vacation_end_early")
    async def end_early_button(self, interaction, button):
        nickname = self.get_nickname_by_message(interaction)
        if not nickname:
            await interaction.response.send_message(es("❌ Отпуск не найден!"), ephemeral=True)
            return
        if interaction.user.display_name != nickname and interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(es("⛔ Только сам боец или командование!"), ephemeral=True)
            return
        await close_vacation(interaction, nickname, early=True, by_admin=False)
    @discord.ui.button(label=es("🔴 Закрыть отпуск для бойца"), style=discord.ButtonStyle.danger, custom_id="vacation_admin_close")
    async def admin_close_button(self, interaction, button):
        if interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(es("⛔ Доступно только комбату и его заместителям!"), ephemeral=True)
            return
        nickname = self.get_nickname_by_message(interaction)
        if not nickname:
            await interaction.response.send_message(es("❌ Отпуск не найден!"), ephemeral=True)
            return
        await close_vacation(interaction, nickname, early=True, by_admin=True)


# ============== ДИНАМИЧЕСКИЕ КНОПКИ МЕРОПРИЯТИЙ ==============

def get_event_id_by_message_id(message_id):
    # read_json — без deepcopy: вызывается на КАЖДЫЙ клик любой кнопки
    # мероприятия, а результат здесь только читается, не мутируется.
    events = read_json(EVENTS_FILE, {})
    for event_id, event in events.items():
        if event.get('message_id') == message_id:
            return event_id
    return None

MAX_EVENT_DURATION = timedelta(hours=6)

def validate_event_times(start: datetime, end: datetime, creating: bool,
                          check_overlap: bool, exclude_event_id: str = None):
    """Возвращает текст ошибки либо None, если всё в порядке.
      - creating=True: начало не может быть в прошлом;
      - длительность не больше MAX_EVENT_DURATION (6 часов);
      - check_overlap=True (мероприятия игроков): не пересекаться по времени
        с другими неотменёнными мероприятиями (вплотную 'конец = начало
        другого' разрешено)."""
    now = datetime.now(MSK)
    if creating and start < now:
        return "Нельзя создать мероприятие со временем начала в прошлом."
    if end - start > MAX_EVENT_DURATION:
        return "Мероприятие не может длиться более 6 часов."
    if check_overlap:
        start_ts, end_ts = start.timestamp(), end.timestamp()
        for eid, ev in read_json(EVENTS_FILE, {}).items():
            if eid == exclude_event_id or ev.get('status', 'active') == 'cancelled':
                continue
            ex_start, ex_end = ev.get('start_time'), ev.get('end_time')
            if ex_start is None or ex_end is None:
                continue
            if start_ts < ex_end and end_ts > ex_start:
                return (f"Время пересекается с мероприятием «{clean_event_title(ev.get('title', '?'))}» "
                        f"(<t:{int(ex_start)}:f> — <t:{int(ex_end)}:t>). "
                        f"Выберите время до его начала или после окончания.")
    return None

def user_can_manage_event(user_id: int, event: dict) -> bool:
    """Комбат/заместитель — всегда; либо автор мероприятия (боец состава
    'Личный состав'+, создавший его через раздел '🔵канцелярия-arma') — только для
    СВОИХ мероприятий. created_by_discord_id отсутствует (None) у всех
    мероприятий, созданных командованием/еженедельными шаблонами — для них
    доступ остаётся строго административным."""
    if user_id in ADMIN_USER_IDS:
        return True
    creator_id = event.get('created_by_discord_id')
    return creator_id is not None and creator_id == user_id


def user_can_manage_event_id(user_id: int, event_id: str) -> bool:
    events = read_json(EVENTS_FILE, {})
    event = events.get(event_id)
    if not event:
        return False
    return user_can_manage_event(user_id, event)


def event_created_late(event: dict) -> bool:
    """True, если мероприятие было создано менее чем за 24 часа до начала (п.12, п.13)."""
    created_at = event.get('created_at')
    if not created_at:
        return False
    return (event.get('start_time', 0) - created_at) < 24 * 3600

def desired_thread_name(event: dict) -> str:
    return f"💬 {build_display_title(event)}"[:100]


async def refresh_event_message(event_id):
    """Перерисовывает сообщение мероприятия (embed + актуальный набор кнопок).

    ВАЖНО: attachments передаётся ТОЛЬКО если image_key реально изменился
    с последнего рендера. Раньше File(path) прикреплялся заново при КАЖДОМ
    вызове (то есть на каждый клик 'Приду'/'Не приду') — это повторный
    multipart-upload одного и того же PNG-файла с диска. Если attachments
    вообще не передавать, discord.py сохраняет уже прикреплённое вложение,
    и embed.set_image(url='attachment://...') продолжает работать."""
    events = load_json(EVENTS_FILE, {})
    event = events.get(event_id)
    if not event:
        return
    try:
        channel = await client.fetch_channel(event['channel_id'])
        message = await channel.fetch_message(event['message_id'])
        embed = await build_event_embed(event_id)
        view = build_event_view(event, event_id)

        image_key = event.get('image_key', 'none')
        last_image_key = event.get('_last_rendered_image_key')

        if image_key != last_image_key:
            filename, path = get_image_info(image_key)
            if filename and path:
                await message.edit(embed=embed, view=view, attachments=[discord.File(path, filename=filename)])
            else:
                await message.edit(embed=embed, view=view, attachments=[])
            # merge-back: снимок events устарел (были сетевые await выше) —
            # переносим ТОЛЬКО своё служебное поле в свежие данные
            async with _events_write_lock:
                fresh_events = load_json(EVENTS_FILE, {})
                fresh_event = fresh_events.get(event_id)
                if fresh_event is not None:
                    fresh_event['_last_rendered_image_key'] = image_key
                    save_json(EVENTS_FILE, fresh_events)
        else:
            await message.edit(embed=embed, view=view)
    except Exception as e:
        print(f"⚠️ Не удалось обновить сообщение мероприятия: {e}")


class EmbedRefresher:
    """Коалесирует запросы на обновление embed'а мероприятия: если за короткое
    окно (delay секунд) по одному и тому же event_id пришло несколько
    запросов, реальный refresh_event_message() выполняется один раз на
    event_id, а не по разу на каждый клик.

    ВАЖНО (drain-цикл): раньше, если schedule() вызывался ПОКА _run() уже
    обрабатывал предыдущий батч (задача ещё не done()), новый event_id
    попадал в _pending, но не обрабатывался — новая задача не создавалась,
    а текущая уже не вернётся посмотреть на новый _pending. В итоге такой
    'хвостовой' клик мог не отрисоваться в embed НИКОГДА, до следующего
    случайного клика по этому же мероприятию. Теперь _run() работает
    циклом: после обработки батча снова проверяет _pending и, если там
    что-то появилось, обрабатывает и это тоже."""
    def __init__(self, delay: float = 1.5):
        self._delay = delay
        self._pending: set[str] = set()
        self._task: asyncio.Task | None = None

    def schedule(self, event_id: str):
        self._pending.add(event_id)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def _run(self):
        await asyncio.sleep(self._delay)
        while self._pending:
            ids, self._pending = self._pending, set()
            for eid in ids:
                try:
                    await refresh_event_message(eid)
                except Exception as e:
                    print(f"⚠️ EmbedRefresher: ошибка обновления {eid}: {e}")
            # Если за время обработки батча накопились новые запросы —
            # даём небольшую паузу и обрабатываем их тоже, не выходя
            # из цикла с необработанным хвостом.
            if self._pending:
                await asyncio.sleep(self._delay)


embed_refresher = EmbedRefresher(delay=1.5)


async def reveal_event_marks(event_id: str, reason: str):
    """Помечает, что список отметок мероприятия должен стать видимым ВСЕМ
    (а кнопка '📋 Отметки' — исчезнуть), и запускает перерисовку embed'а.
    Идемпотентно: повторный вызов для уже раскрытого мероприятия не делает
    ничего. Флаг сохраняется НАВСЕГДА — благодаря этому реактивация
    отменённого мероприятия НЕ прячет отметки обратно (важно: полагаться
    только на статус 'active'/'cancelled' было бы недостаточно именно
    из-за этого сценария)."""
    revealed_now = False
    async with _events_write_lock:
        events = load_json(EVENTS_FILE, {})
        event = events.get(event_id)
        if not event or event.get('marks_revealed'):
            return
        event['marks_revealed'] = True
        event['marks_revealed_reason'] = reason
        event['marks_revealed_at'] = int(datetime.now(MSK).timestamp())
        save_json(EVENTS_FILE, events)
        revealed_now = True
    if revealed_now:
        embed_refresher.schedule(event_id)


# --- Коллбэки кнопок (standalone-функции, чтобы работать в разных сочетаниях View) ---

async def _defer_ui_interaction(interaction: discord.Interaction, operation: str) -> bool:
    """Подтверждает interaction до любых потенциально медленных действий.

    Код 10062 означает, что Discord уже считает interaction неизвестным
    (обычно истёк 3-секундный срок первого ответа). Такой запрос уже нельзя
    восстановить через followup, поэтому штатно прекращаем обработку и
    записываем предупреждение вместо необработанного traceback.
    """
    if interaction.response.is_done():
        return True

    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
        return True
    except discord.NotFound as exc:
        if getattr(exc, "code", None) == 10062:
            logging.getLogger("enemy_bot.interactions").warning(
                "Interaction %s для операции '%s' истёк до подтверждения Discord; действие пропущено.",
                interaction.id,
                operation,
            )
            return False
        raise
    except discord.InteractionResponded:
        # Защита от повторного подтверждения, если ответ уже отправил другой путь.
        return True
    except Exception:
        logging.getLogger("enemy_bot.interactions").exception(
            "Не удалось подтвердить interaction %s для операции '%s'.",
            interaction.id,
            operation,
        )
        # При transient HTTP/network failure пробуем вернуть хотя бы явное
        # сообщение об ошибке, а не оставлять игрока с вечным "thinking".
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    es("⚠️ Discord не подтвердил нажатие. Попробуйте ещё раз."),
                    ephemeral=True,
                )
        except Exception:
            pass
        return False


async def on_accept_button(interaction: discord.Interaction):
    if not await _defer_ui_interaction(interaction, "event_accept"):
        return
    try:
        event_id = get_event_id_by_message_id(interaction.message.id)
        if not event_id:
            await interaction.followup.send(es("❌ Мероприятие не найдено!"), ephemeral=True)
            return
        await handle_event_response(interaction, event_id, "accept")
    except Exception as exc:
        logging.getLogger("enemy_bot.interactions").exception(
            "Ошибка обработки кнопки «Приду» (interaction_id=%s)", interaction.id
        )
        try:
            await interaction.followup.send(
                es("⚠️ Не удалось сохранить отметку из-за временной ошибки. Попробуйте ещё раз."),
                ephemeral=True
            )
        except Exception:
            pass


async def on_decline_button(interaction: discord.Interaction):
    if not await _defer_ui_interaction(interaction, "event_decline"):
        return
    try:
        event_id = get_event_id_by_message_id(interaction.message.id)
        if not event_id:
            await interaction.followup.send(es("❌ Мероприятие не найдено!"), ephemeral=True)
            return
        await handle_event_response(interaction, event_id, "decline")
    except Exception as exc:
        logging.getLogger("enemy_bot.interactions").exception(
            "Ошибка обработки кнопки «Не приду» (interaction_id=%s)", interaction.id
        )
        try:
            await interaction.followup.send(
                es("⚠️ Не удалось сохранить отметку из-за временной ошибки. Попробуйте ещё раз."),
                ephemeral=True
            )
        except Exception:
            pass


async def on_edit_button(interaction: discord.Interaction):
    event_id = get_event_id_by_message_id(interaction.message.id)
    if not event_id:
        await interaction.response.send_message(es("❌ Мероприятие не найдено!"), ephemeral=True)
        return
    if not user_can_manage_event_id(interaction.user.id, event_id):
        await interaction.response.send_message(es("⛔ Редактировать это мероприятие может только командование или его создатель!"), ephemeral=True)
        return
    await interaction.response.send_message(
        es("✏️ Измените параметры (или оставьте как есть) и нажмите Далее:"), view=EventEditSetupView(event_id), ephemeral=True
    )


async def on_attendance_button(interaction: discord.Interaction):
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message(es("⛔ Доступно только комбату и его заместителям!"), ephemeral=True)
        return
    event_id = get_event_id_by_message_id(interaction.message.id)
    if not event_id:
        await interaction.response.send_message(es("❌ Мероприятие не найдено!"), ephemeral=True)
        return
    await start_attendance_wizard(interaction, event_id)


async def on_cancel_button(interaction: discord.Interaction):
    event_id = get_event_id_by_message_id(interaction.message.id)
    if not event_id:
        await interaction.response.send_message(es("❌ Мероприятие не найдено!"), ephemeral=True)
        return
    if not user_can_manage_event_id(interaction.user.id, event_id):
        await interaction.response.send_message(es("⛔ Отменить это мероприятие может только командование или его создатель!"), ephemeral=True)
        return
    await cancel_event(interaction, event_id)


async def on_reactivate_button(interaction: discord.Interaction):
    event_id = get_event_id_by_message_id(interaction.message.id)
    if not event_id:
        await interaction.response.send_message(es("❌ Мероприятие не найдено!"), ephemeral=True)
        return
    if not user_can_manage_event_id(interaction.user.id, event_id):
        await interaction.response.send_message(es("⛔ Активировать это мероприятие может только командование или его создатель!"), ephemeral=True)
        return
    await reactivate_event(interaction, event_id)


async def on_delete_button(interaction: discord.Interaction):
    event_id = get_event_id_by_message_id(interaction.message.id)
    if not event_id:
        await interaction.response.send_message(es("❌ Мероприятие не найдено!"), ephemeral=True)
        return
    if not user_can_manage_event_id(interaction.user.id, event_id):
        await interaction.response.send_message(es("⛔ Удалить это мероприятие может только командование или его создатель!"), ephemeral=True)
        return
    await interaction.response.send_message(
        es("⚠️ Вы уверены, что хотите **полностью удалить** мероприятие? Это действие необратимо!"),
        view=ConfirmDeleteView(event_id), ephemeral=True
    )


async def on_mods_button(interaction: discord.Interaction):
    event_id = get_event_id_by_message_id(interaction.message.id)
    if not event_id:
        await interaction.response.send_message(es("❌ Мероприятие не найдено!"), ephemeral=True)
        return
    if not user_can_manage_event_id(interaction.user.id, event_id):
        await interaction.response.send_message(es("⛔ Опубликовать объявление о модах для этого мероприятия может только командование или его создатель!"), ephemeral=True)
        return
    await interaction.response.send_modal(ModsAnnounceModal(event_id))

VACATION_MARK_NOTICE = (
    "🏖️ Вы будете в отпуске на момент проведения этого мероприятия, поэтому вам не нужно отмечаться. "
    "Если вы хотите играть, закройте отпуск досрочно."
)

def build_personal_mark_status_text(event: dict, nickname: str) -> str:
    """Персональный статус отметки конкретного бойца на мероприятии —
    базовая часть ответа кнопки '📋 Отметки', доступная всем без исключения."""
    if get_event_required_role(event) is not None:
        member = member_index.get_exact(nickname) or member_index.get_fuzzy(nickname)
        if not member_has_event_required_role(member, event):
            return get_event_role_requirement_message(event)
    mark_state = (event.get('mark_states') or {}).get(nickname)
    if mark_state == 'accept' or (mark_state is None and nickname in (event.get('accepted') or {})):
        return es("ℹ️ Вы отметились: **Приду**")
    if (mark_state == 'decline' or (mark_state is None and nickname in (event.get('declined') or {}))):
        return es("ℹ️ Вы отметились: **Не приду**")

    # Не отмечен: если боец в отпуске на дату мероприятия, отмечаться ему не нужно
    try:
        event_start = datetime.fromtimestamp(event['start_time'], MSK)
        vacation_set = build_vacation_set_for_date(load_json(VACATIONS_FILE, {}), event_start)
        if nickname.strip().lower() in vacation_set:
            return es(VACATION_MARK_NOTICE)
    except Exception as e:
        print(f"⚠️ Не удалось проверить отпуск для статуса отметки ({nickname}): {e}")

    return es("❓ Вы пока не отметились на этом мероприятии")

async def on_marks_button(interaction: discord.Interaction):
    event_id = get_event_id_by_message_id(interaction.message.id)
    if not event_id:
        await interaction.response.send_message(es("❌ Мероприятие не найдено!"), ephemeral=True)
        return
    events = load_json(EVENTS_FILE, {})
    event = events.get(event_id)
    if not event:
        await interaction.response.send_message(es("❌ Мероприятие не найдено!"), ephemeral=True)
        return

    personal_status = build_personal_mark_status_text(event, interaction.user.display_name)

    # Для обычных бойцов — только их личный статус, без доступа к общему
    # (пока скрытому в рамках эксперимента) списку отметок остальных.
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message(personal_status, ephemeral=True)
        return

    # Для командования — личный статус ДОПОЛНИТЕЛЬНО к полному списку отметок.
    embed = await build_marks_report_embed(event_id)
    if not embed:
        await interaction.response.send_message(personal_status, ephemeral=True)
        return
    await interaction.response.send_message(content=personal_status, embed=embed, ephemeral=True)


class ConfirmDeleteView(discord.ui.View):
    def __init__(self, event_id):
        super().__init__(timeout=60)
        self.event_id = event_id

    @discord.ui.button(label=es("🗑️ Да, удалить"), style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        await delete_event(interaction, self.event_id)

    @discord.ui.button(label=es("🚫 Отмена"), style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        await interaction.response.send_message(es("🚫 Удаление отменено."), ephemeral=True)

class ModsAnnounceModal(discord.ui.Modal, title=es("🧩 Объявление для скачивания модов")):
    server_name = discord.ui.TextInput(label="Название сервера (необязательно)", required=False, max_length=100)
    server_ip = discord.ui.TextInput(label="IP-адрес сервера (необязательно)", required=False, max_length=100)
    server_port = discord.ui.TextInput(label="Порт сервера (необязательно)", required=False, max_length=10)
    password = discord.ui.TextInput(label="Пароль сервера (необязательно)", required=False, max_length=100)

    def __init__(self, event_id):
        super().__init__()
        self.event_id = event_id

    async def on_submit(self, interaction):
        # Сначала подтверждаем отправку формы: ниже есть несколько запросов к
        # Discord/Firebase и они могут занять больше разрешённых Discord 3 секунд.
        if not await _defer_ui_interaction(interaction, "mods_announcement"):
            return

        try:
            events = load_json(EVENTS_FILE, {})
            event = events.get(self.event_id)
            if not event:
                await interaction.followup.send(es("❌ Мероприятие не найдено!"), ephemeral=True)
                return

            thread = await get_or_create_thread(event, self.event_id, event['title'])
            if not thread:
                await interaction.followup.send(es("❌ Не удалось получить ветку мероприятия!"), ephemeral=True)
                return

            event_start = datetime.fromtimestamp(event['start_time'], MSK)

            if event_created_late(event):
                # Мероприятие создано менее чем за сутки — тегаем всех активных,
                # кто не в отпуске (роль 'Боец ArmA' целиком больше не пингуется).
                # Отпуска считаются НА ДАТУ МЕРОПРИЯТИЯ, а не на "сейчас": иначе
                # боец, уходящий в отпуск до старта, получал бы объявление о модах
                # для мероприятия, на котором его заведомо не будет, а тот, кто
                # к старту уже вернётся, — не получал бы его вовсе.
                mention_block = await get_all_active_members_mentions(event_start, event=event)
            else:
                # По умолчанию — только тем, кто отметился "Приду"
                accepted = await filter_event_eligible_nicknames(event.get('accepted', {}).keys(), event)
                if accepted:
                    mention_block = await build_mentions_for_nicknames(accepted, event=event)
                else:
                    # Никто ещё не отметился — тегаем всех активных, кто не в отпуске
                    mention_block = await get_all_active_members_mentions(event_start, event=event)

            server_name = self.server_name.value.strip()
            server_ip = self.server_ip.value.strip()
            server_port = self.server_port.value.strip()
            password = self.password.value.strip()
            text = render_mods_message(mention_block, event, server_name, password, server_ip, server_port)

            msg = await thread.send(text)
            events_fresh = load_json(EVENTS_FILE, {})
            fresh_event = events_fresh.get(self.event_id)
            if fresh_event:
                record_thread_message(fresh_event, msg.id, 'mods', mention_block=mention_block,
                                       extra={'server_name': server_name, 'password': password,
                                              'server_ip': server_ip, 'server_port': server_port})
                save_json(EVENTS_FILE, events_fresh)
            # Публикация объявления о модах — один из триггеров раскрытия отметок.
            await reveal_event_marks(self.event_id, 'mods_announcement')
            await interaction.followup.send(
                es("✅ Объявление для скачивания модов отправлено!"), ephemeral=True
            )
        except Exception as exc:
            logging.getLogger("enemy_bot.interactions").exception(
                "Ошибка публикации объявления о модах для мероприятия %s", self.event_id
            )
            try:
                await interaction.followup.send(
                    f"❌ Не удалось отправить объявление: {exc}", ephemeral=True
                )
            except discord.NotFound:
                # Если истёк и webhook-token followup, повторно ответить уже нельзя.
                pass

# --- Фабрики кнопок ---

def make_accept_button():
    b = discord.ui.Button(label=es("✅ Приду"), style=discord.ButtonStyle.success, custom_id="event_accept", row=0)
    b.callback = on_accept_button
    return b

def make_decline_button():
    b = discord.ui.Button(label=es("❌ Не приду"), style=discord.ButtonStyle.danger, custom_id="event_decline", row=0)
    b.callback = on_decline_button
    return b

def make_marks_button():
    b = discord.ui.Button(label=es("📋 Отметки"), style=discord.ButtonStyle.secondary, custom_id="event_marks", row=0)
    b.callback = on_marks_button
    return b

def make_edit_button():
    b = discord.ui.Button(label=es("✏️ Изменить"), style=discord.ButtonStyle.secondary, custom_id="event_edit", row=1)
    b.callback = on_edit_button
    return b

def make_attendance_button():
    b = discord.ui.Button(label=es("📝 Явка"), style=discord.ButtonStyle.success, custom_id="event_attendance", row=1)
    b.callback = on_attendance_button
    return b

def make_cancel_button():
    b = discord.ui.Button(label=es("🚫 Отменить"), style=discord.ButtonStyle.danger, custom_id="event_cancel", row=1)
    b.callback = on_cancel_button
    return b

def make_reactivate_button():
    b = discord.ui.Button(label=es("🔄 Активировать"), style=discord.ButtonStyle.success, custom_id="event_reactivate", row=1)
    b.callback = on_reactivate_button
    return b

def make_delete_button():
    b = discord.ui.Button(label=es("🗑️ Удалить"), style=discord.ButtonStyle.danger, custom_id="event_delete", row=1)
    b.callback = on_delete_button
    return b

def make_mods_button():
    b = discord.ui.Button(label=es("🧩 Моды"), style=discord.ButtonStyle.primary, custom_id="event_mods", row=1)
    b.callback = on_mods_button
    return b


async def build_marks_report_embed(event_id: str):
    """Отчёт по всем отметкам мероприятия НА МОМЕНТ ЗАПРОСА — используется
    кнопкой '📋 Отметки', которая показывается только тогда, когда обычные
    списки в embed'е скрыты экспериментом (is_marks_hidden_for_event)."""
    events = load_json(EVENTS_FILE, {})
    event = events.get(event_id)
    if not event:
        return None

    event_start_dt = datetime.fromtimestamp(event['start_time'], MSK)
    vacation_set = build_vacation_set_for_date(load_json(VACATIONS_FILE, {}), event_start_dt)
    active_members = await get_active_members(
        event_start_dt, registered_before=event_start_dt, vacation_set=vacation_set, event=event
    )
    accepted = await filter_event_eligible_nicknames(event.get('accepted', {}).keys(), event)
    if event.get('mandatory', True) or TRACK_DECLINED_MARKS_FOR_OPTIONAL_EVENTS:
        declined = await filter_event_eligible_nicknames(event.get('declined', {}).keys(), event)
    else:
        declined = []  # необязательные мероприятия не ведут список отказавшихся
    accepted = sort_event_marked_nicknames(event, accepted)
    declined = sort_event_marked_nicknames(event, declined)
    unmarked = [m for m in active_members if m not in accepted and m not in declined]

    embed = discord.Embed(title=es(f"📋 Отметки: {build_display_title(event)}"), color=discord.Color.blurple())

    def add_field(prefix, names):
        if not names:
            embed.add_field(name=es(f"{prefix} (0)"), value="—", inline=False)
            return
        chunks, current, current_len = [], [], 0
        for name in names:
            line_len = len(name) + 1
            if current and current_len + line_len > 1000:
                chunks.append(current)
                current, current_len = [], 0
            current.append(name)
            current_len += line_len
        if current:
            chunks.append(current)
        total = len(chunks)
        for idx, chunk in enumerate(chunks, start=1):
            suffix = f" ({idx}/{total})" if total > 1 else ""
            embed.add_field(name=es(f"{prefix} ({len(names)}){suffix}"), value=">>> " + "\n".join(chunk), inline=False)

    add_field("✅ Придут", accepted)
    if event.get('mandatory', True) or TRACK_DECLINED_MARKS_FOR_OPTIONAL_EVENTS:
        add_field("❌ Не придут", declined)
    add_field("❓ Не отметились", unmarked)
    embed.set_footer(text=f"Запрошено: {datetime.now(MSK).strftime('%d.%m.%Y %H:%M')} МСК")
    return embed


def build_event_view(event: dict, event_id: str = None, _force_register: bool = False) -> discord.ui.View:
    """Строит нужный набор кнопок в зависимости от текущего статуса мероприятия.
    Кнопка '📝 Явка' показывается для мероприятий с картинкой из
    ATTENDANCE_ELIGIBLE_IMAGE_KEYS (echo/asvdv/tt/ts/vylazka). Кнопка '📋 Отметки'
    показывается ТОЛЬКО когда обычные списки отметок скрыты экспериментом
    (см. is_marks_hidden_for_event).

    _force_register=True используется ИСКЛЮЧИТЕЛЬНО при регистрации
    персистентных views (register_persistent_event_views) — гарантирует,
    что custom_id 'event_marks' зарегистрирован и будет отвечать на клик
    независимо от того, в каком состоянии находится глобальный
    переключатель EXPERIMENT_HIDE_MARKS_ENABLED на момент старта бота
    (иначе, если бот перезапущен при выключенном переключателе, клик по
    кнопке 'Отметки' на СТАРЫХ, ещё не перерисованных сообщениях перестал
    бы отвечать вообще, до следующего вызова 'Обновление оформления
    сообщений бота')."""
    status = event.get('status', 'active')
    show_attendance = event_has_attendance(event) or event.get('image_key') in ATTENDANCE_ELIGIBLE_IMAGE_KEYS
    show_marks = _force_register or is_marks_hidden_for_event(event)
    view = discord.ui.View(timeout=None)
    if status == 'active':
        view.add_item(make_accept_button())
        view.add_item(make_decline_button())
        view.add_item(make_edit_button())
        if show_attendance:
            view.add_item(make_attendance_button())
        view.add_item(make_cancel_button())
        view.add_item(make_delete_button())
        view.add_item(make_mods_button())
    elif status == 'cancelled':
        view.add_item(make_edit_button())
        if show_attendance:
            view.add_item(make_attendance_button())
        view.add_item(make_reactivate_button())
        view.add_item(make_delete_button())
    elif status == 'completed':
        view.add_item(make_edit_button())
        if show_attendance:
            view.add_item(make_attendance_button())
        view.add_item(make_delete_button())
    if show_marks:
        view.add_item(make_marks_button())
    return view


def register_persistent_event_views():
    """Регистрирует персистентные callback'и кнопок мероприятий раздельными View
    по каждому статусу. image_key='echo' — ИСКУССТВЕННО, чтобы гарантированно
    зарегистрировать custom_id 'event_attendance'. _force_register=True —
    аналогично, для 'event_marks' (см. docstring build_event_view)."""
    for status in ('active', 'cancelled', 'completed'):
        client.add_view(build_event_view({'status': status, 'image_key': 'echo'}, _force_register=True))


# ============== REALTIME-СЛЕЖЕНИЕ ЗА FIREBASE (анкеты / changeLog / уведомления) ==============

FIRESTORE_WATCH_HANDLES = []
MAIN_EVENT_LOOP = None
FIRESTORE_WATCHERS_STARTED = False


def _watcher_state_doc_ref():
    return fs_db.collection('botData').document('_watcherState')


def _get_watcher_state_sync():
    snap = _watcher_state_doc_ref().get()
    return (snap.to_dict() or {}) if snap.exists else {}


def _set_watcher_state_field_sync(key, epoch_ts):
    _watcher_state_doc_ref().set({key: epoch_ts}, merge=True)


async def get_watcher_last_ts(key):
    if not fs_db:
        return None
    loop = asyncio.get_event_loop()
    try:
        state = await loop.run_in_executor(EXECUTOR, _get_watcher_state_sync)
        return state.get(key)
    except Exception as e:
        print(f"⚠️ Не удалось прочитать состояние watcher'а '{key}': {e}")
        return None


async def set_watcher_last_ts(key, dt: datetime):
    """Продвигает watermark МОНОТОННО: новое значение принимается только
    если оно больше уже сохранённого. Защищает от отката курсора назад,
    если несколько обработчиков одного watcher'а завершаются не по порядку
    доставки — без этой защиты курсор мог 'уехать назад' и вызвать повторную
    обработку уже виденных документов после следующего рестарта."""
    if not fs_db:
        return
    loop = asyncio.get_running_loop()
    try:
        current = await get_watcher_last_ts(key)
        new_ts = dt.timestamp()
        if current is not None and new_ts <= current:
            return
        await loop.run_in_executor(EXECUTOR, _set_watcher_state_field_sync, key, new_ts)
    except Exception as e:
        print(f"⚠️ Не удалось сохранить состояние watcher'а '{key}': {e}")



def _extract_timestamp(value):
    """Приводит значение поля createdAt (Firestore Timestamp) к datetime с tzinfo."""
    if isinstance(value, datetime):
        return value if value.tzinfo else pytz.UTC.localize(value)
    return datetime.now(pytz.UTC)


def _query_invited_by_sync(uid):
    docs = fs_db.collection('profiles').where(filter=FieldFilter('referredByUid', '==', uid)).stream()
    result = []
    for d in docs:
        dd = d.to_dict() or {}
        cs = (dd.get('callsign') or '').strip()
        if cs:
            result.append(cs)
    return result


async def get_invited_by_uid(uid):
    if not fs_db:
        return []
    loop = asyncio.get_event_loop()
    try:
        return await loop.run_in_executor(EXECUTOR, _query_invited_by_sync, uid)
    except Exception as e:
        print(f"⚠️ Ошибка запроса 'кого пригласил' для {uid}: {e}")
        return []


def get_anketa_message_info(uid: str):
    mapping = load_json(ANKETA_MESSAGES_FILE, {})
    return mapping.get(uid)


async def save_anketa_message_info(uid: str, message_id: int, channel_id: int, thread_id: int = None):
    async with _anketa_write_lock:
        mapping = load_json(ANKETA_MESSAGES_FILE, {})
    entry = mapping.get(uid, {})
    entry['message_id'] = message_id
    entry['channel_id'] = channel_id
    if thread_id is not None:
        entry['thread_id'] = thread_id
    mapping[uid] = entry
    save_json(ANKETA_MESSAGES_FILE, mapping)


def _firebase_read_profile_full_sync(uid):
    doc = fs_db.collection('profiles').document(uid).get()
    return (doc.to_dict() or {}) if doc.exists else None


async def get_profile_data(uid: str):
    if not fs_db:
        return None
    loop = asyncio.get_event_loop()
    try:
        return await loop.run_in_executor(EXECUTOR, _firebase_read_profile_full_sync, uid)
    except Exception as e:
        print(f"⚠️ Не удалось получить профиль {uid}: {e}")
        return None


async def find_member_by_discord_username(discord_username: str):
    """Ищет участника гильдии по полю 'Имя в Discord' анкеты (username, не
    display_name). Использует общий member_index.guild вместо отдельного
    fetch_channel(ANKETA_CHANNEL_ID) ради guild."""
    if not discord_username or member_index.guild is None:
        return None
    try:
        uname_lower = discord_username.strip().lower()
        for member in member_index.guild.members:
            if member.name.lower() == uname_lower or str(member).lower() == uname_lower:
                return member
        return None
    except Exception as e:
        print(f"⚠️ Ошибка поиска участника по имени пользователя Discord '{discord_username}': {e}")
        return None


_discord_link_cache_write_lock = asyncio.Lock()


async def resolve_and_cache_discord_user_id(uid: str, discord_username: str):
    """Возвращает Discord user ID для профиля uid, ПОСТОЯННО запоминая
    однажды найденное соответствие. find_member_by_discord_username ищет
    ТОЛЬКО среди текущих участников гильдии — после выхода бойца с сервера
    он больше не находится по имени пользователя, и ссылка на его Discord-
    профиль в анкете исчезла бы. Но сама ссылка discord.com/users/<id>
    продолжает работать независимо от членства в гильдии — если мы её
    хотя бы раз узнали, сохраняем навсегда."""
    if not discord_username:
        return None
    cache = read_json(DISCORD_LINK_CACHE_FILE, {})
    cached_id = cache.get(uid)

    member = await find_member_by_discord_username(discord_username)
    if member:
        if cached_id != member.id:
            async with _discord_link_cache_write_lock:
                fresh_cache = load_json(DISCORD_LINK_CACHE_FILE, {})
                fresh_cache[uid] = member.id
                save_json(DISCORD_LINK_CACHE_FILE, fresh_cache)
        return member.id

    return cached_id


def _query_uid_by_discord_username_sync(username: str):
    docs = fs_db.collection('profiles').where(filter=FieldFilter('discordId', '==', username)).limit(5).stream()
    return [d.id for d in docs]


async def relink_discord_id_on_join(member: discord.Member):
    """При входе участника на сервер сразу ищет анкету(ы) с совпадающим
    discordId и обновляет ссылку в анкете немедленно — не дожидаясь
    следующего изменения профиля на сайте (которое могло бы не произойти
    вообще, если боец больше ничего не редактирует после регистрации)."""
    if not fs_db:
        return
    loop = asyncio.get_running_loop()
    try:
        candidate_uids = await loop.run_in_executor(EXECUTOR, _query_uid_by_discord_username_sync, member.name)
    except Exception as e:
        print(f"⚠️ Ошибка поиска анкеты по discordId для присоединившегося {member}: {e}")
        return

    for uid in candidate_uids:
        async with _discord_link_cache_write_lock:
            cache = load_json(DISCORD_LINK_CACHE_FILE, {})
            if cache.get(uid) == member.id:
                continue
            cache[uid] = member.id
            save_json(DISCORD_LINK_CACHE_FILE, cache)

        anketa_info = get_anketa_message_info(uid)
        if not anketa_info or not anketa_info.get('channel_id') or not anketa_info.get('message_id'):
            continue
        try:
            fresh_data = await get_profile_data(uid)
            if not fresh_data:
                continue
            channel = await client.fetch_channel(anketa_info['channel_id'])
            message = await channel.fetch_message(anketa_info['message_id'])
            was_new = bool(message.embeds and message.embeds[0].title and message.embeds[0].title.startswith("Новая анкета"))
            embed = await build_anketa_embed(uid, fresh_data, is_new=was_new)
            await message.edit(embed=embed)
        except Exception as e:
            print(f"⚠️ Не удалось обновить ссылку на Discord-профиль в анкете uid={uid}: {e}")


def _safe_field_value(text: str, limit: int = 1024) -> str:
    text = text or "—"
    if len(text) > limit:
        return text[:limit - 3] + "..."
    return text


# --- Форматирование сообщений ---

async def build_anketa_embed(uid, data, is_new: bool = True) -> discord.Embed:
    """Формирует оформленную анкету кандидата. Без эмодзи (кроме заголовка).
    Поля модульны — 'Опыт'/'Состав и должность' появляются отдельно для
    каждой игры из gamesInterested. Ссылки пишутся полностью, в <...>.
    Необязательные поля (дата рождения, телефон, telegram, vk, другой
    контакт) показываются, только если реально заполнены.
    is_new=True -> заголовок 'Новая анкета: ...' (реальная новая регистрация)
    is_new=False -> заголовок 'Имеющаяся анкета: ...' (массовая публикация
                    уже существующих анкет через админ-кнопку)."""
    callsign = data.get('callsign', '?')
    title_prefix = "Новая анкета" if is_new else "Имеющаяся анкета"

    embed = discord.Embed(title=f"{title_prefix}: {callsign}", color=discord.Color.gold())

    created_at_dt = _parse_firestore_dt(data.get('createdAt'))
    registered_str = created_at_dt.astimezone(MSK).strftime('%d.%m.%Y %H:%M') if created_at_dt else "—"
    embed.add_field(name="Дата регистрации", value=registered_str, inline=False)

    embed.add_field(name="Электронная почта", value=_safe_field_value(data.get('email')), inline=False)

    embed.add_field(name="Имя и фамилия", value=_safe_field_value(data.get('fullName')), inline=True)
    embed.add_field(name="Возраст", value=_safe_field_value(str(data.get('age', '—'))), inline=True)
    embed.add_field(name="Часовой пояс", value=_safe_field_value(data.get('timezone')), inline=True)

    birth_date = data.get('birthDate') or ''
    if birth_date:
        embed.add_field(name="Дата рождения", value=_safe_field_value(birth_date), inline=True)

    discord_username = data.get('discordId') or ''
    discord_value = discord_username or "—"
    discord_user_id = await resolve_and_cache_discord_user_id(uid, discord_username)
    if discord_user_id:
        discord_value += f" (<https://discord.com/users/{discord_user_id}>)"
    embed.add_field(name="Имя в Discord", value=_safe_field_value(discord_value), inline=False)

    embed.add_field(name="Steam ID", value=_safe_field_value(data.get('steamId')), inline=True)
    steam_url = data.get('steamProfileUrl') or ''
    embed.add_field(name="Ссылка на Steam", value=f"<{steam_url}>" if steam_url else "—", inline=True)
    embed.add_field(name="Arma ID", value=_safe_field_value(data.get('armaId')), inline=True)

    extra = data.get('extraContacts', {}) or {}
    if extra.get('phone'):
        embed.add_field(name="Телефон", value=_safe_field_value(extra['phone']), inline=True)
    if data.get('telegramUrl'):
        embed.add_field(name="Ссылка на Telegram", value=f"<{data['telegramUrl']}>", inline=True)
    if data.get('vkUrl'):
        embed.add_field(name="Ссылка на ВКонтакте", value=f"<{data['vkUrl']}>", inline=True)
    if extra.get('other'):
        embed.add_field(name="Другой контакт", value=_safe_field_value(extra['other']), inline=False)

    referrer = data.get('referrerCallsign') or data.get('referredByText') or ''
    embed.add_field(name="Кем приглашён", value=_safe_field_value(referrer), inline=True)

    invited = await get_invited_by_uid(uid)
    embed.add_field(name="Кого пригласил", value=_safe_field_value(', '.join(invited) if invited else ''), inline=True)

    embed.add_field(name="Доступность для игр", value=_safe_field_value(data.get('availability')), inline=False)

    how_found = data.get('howFound') or ''
    if not how_found and referrer:
        how_found = "Приглашён бойцом (см. выше)"
    embed.add_field(name="Откуда узнали?", value=_safe_field_value(how_found), inline=False)
    embed.add_field(name="Почему хотите вступить?", value=_safe_field_value(data.get('whyJoin')), inline=False)

    games = data.get('gamesInterested', []) or []
    game_roles = data.get('gameRoles', {}) or {}
    exp_by_game = data.get('experienceByGame', {}) or {}
    hours_by_game = data.get('hoursByGame', {}) or {}

    for game in games:
        role = game_roles.get(game, {}) or {}
        composition = role.get('composition') or '—'
        position = role.get('position') or '—'
        embed.add_field(name=f"Состав и должность ({game})", value=f"{composition} — {position}", inline=True)

    for game in games:
        hours = hours_by_game.get(game)
        hours_str = f"{hours} ч." if hours is not None else "—"
        exp_text = exp_by_game.get(game, '')
        value = f"{hours_str} — {exp_text}" if exp_text else hours_str
        embed.add_field(name=f"Опыт в {game}", value=_safe_field_value(value), inline=False)

    embed.set_footer(text=f"UID: {uid}")
    return embed


async def build_changelog_message(uid, data):
    callsign = data.get('callsign', '?')
    changed_by = data.get('changedBy', '')
    changes = data.get('changes', []) or []
    lines = []
    for ch in changes:
        field = ch.get('field', '?')
        old_val = ch.get('oldValue', '')
        new_val = ch.get('newValue', '')
        old_display = old_val if old_val not in (None, '') else '—'
        new_display = new_val if new_val not in (None, '') else '—'
        lines.append(f"{field}: {old_display} → {new_display}")
    if not lines:
        lines.append("Изменения не содержат деталей.")
    body = "\n".join(f"> {line}" for line in lines)
    who = "администрацией" if changed_by == 'admin' else ("самим бойцом" if changed_by else "неизвестно кем")
    header = f"**📝 Боец {callsign} изменил данные в своём профиле ({who}):**"
    return header + "\n\n" + body


async def build_notification_message(uid, data):
    message_text = data.get('message') or '—'
    callsign = await get_uid_callsign(uid)
    nickname = f"{CLAN_TAG}{callsign}" if callsign else (uid or '?')
    header = f"**🔔 Новое уведомление для бойца {nickname}:**"
    return header + "\n\n" + f"> {message_text}"


# --- Обработчики новых документов ---

_watcher_dedup = {
    'profiles': MessageDeduplicator(maxlen=1000),
    'changeLog': MessageDeduplicator(maxlen=1000),
    'notifications': MessageDeduplicator(maxlen=1000),
}


async def handle_new_profile_watch(doc_id, data):
    """Публикует анкету нового бойца.

    Двухуровневая защита от дублей:
    1) get_anketa_message_info(doc_id) — надёжная, переживающая рестарт
       проверка ("анкета уже опубликована, есть сохранённый message_id").
       Это основная защита.
    2) _watcher_dedup — быстрый in-memory кэш поверх первой проверки,
       нужен только чтобы не тратить время на повторный анализ ТОГО ЖЕ
       события в рамках одного и того же запуска процесса.

    ВАЖНО: dedup.mark_processed() вызывается ПОСЛЕ успешной публикации,
    а не до неё — раньше, если channel.send() падал (сеть, права,
    превышение лимита упоминаний), doc_id всё равно считался бы
    обработанным дедупликатором, и при повторной доставке того же
    документа (например, при реконнекте листенера в рамках этого же
    запуска бота) попытка публикации даже не предпринималась бы —
    анкета терялась бы до следующего рестарта процесса."""
    if get_anketa_message_info(doc_id):
        return  # анкета уже опубликована ранее (проверка переживает рестарт)
    if _watcher_dedup['profiles'].is_processed(doc_id):
        return  # уже обработано в рамках текущего запуска процесса

    published = False
    try:
        channel = await client.fetch_channel(ANKETA_CHANNEL_ID)
        mention_block = get_anketa_leadership_mentions(channel.guild, data.get('gamesInterested', []))
        embed = await build_anketa_embed(doc_id, data, is_new=True)
        all_leadership_role_ids = [
            ROLE_IDS['kombat_arma'], ROLE_IDS['zam_kombat_arma'],
            ROLE_IDS['kombat_squad'], ROLE_IDS['zam_kombat_squad'],
        ]
        leadership_roles = [channel.guild.get_role(rid) for rid in all_leadership_role_ids]
        leadership_roles = [r for r in leadership_roles if r]
        allowed = discord.AllowedMentions(roles=leadership_roles, users=True, everyone=False)
        msg = await channel.send(content=mention_block if mention_block else None, embed=embed, allowed_mentions=allowed)
        await save_anketa_message_info(doc_id, msg.id, channel.id)
        published = True
    except Exception as e:
        print(f"❌ Ошибка публикации новой анкеты ({doc_id}): {e}")

    if published:
        _watcher_dedup['profiles'].mark_processed(doc_id)
        # Watermark продвигаем ТОЛЬКО при успехе — иначе при сбое публикации
        # анкета терялась бы навсегда (курсор уже прошёл бы её timestamp).
        await set_watcher_last_ts('profiles', _extract_timestamp(data.get('createdAt')))


async def get_or_create_anketa_thread(uid: str, anketa_info: dict, fresh_data: dict = None):
    """Возвращает (thread, message, channel) для ветки конкретной анкеты,
    создавая ветку при первой необходимости. Открывает ветку, если она
    оказалась заблокирована/заархивирована."""
    channel = await client.fetch_channel(anketa_info['channel_id'])
    message = await channel.fetch_message(anketa_info['message_id'])

    thread = None
    thread_id = anketa_info.get('thread_id')
    if thread_id:
        try:
            thread = await client.fetch_channel(thread_id)
        except Exception:
            thread = None

    if thread is None:
        callsign = (fresh_data or {}).get('callsign', uid)
        thread = await message.create_thread(name=es(f"💬 Изменения — {callsign}")[:100])
        anketa_info['thread_id'] = thread.id
        mapping = load_json(ANKETA_MESSAGES_FILE, {})
        mapping[uid] = anketa_info
        save_json(ANKETA_MESSAGES_FILE, mapping)
    elif getattr(thread, 'locked', False) or getattr(thread, 'archived', False):
        await unlock_and_unarchive_thread(thread)

    return thread, message, channel


async def handle_new_changelog_watch(doc_id, data):
    """Публикует запись changeLog ИСКЛЮЧИТЕЛЬНО в ветку анкеты (никогда не
    обновляет сам embed анкеты — это делает отдельный live-watcher профилей,
    см. handle_profile_modified_watch).

    ВАЖНО: mark_processed() вызывается ПОСЛЕ успешной публикации, а не до —
    раньше, если публикация падала (сеть, права), документ всё равно
    считался бы обработанным дедупликатором, и повторная доставка того же
    документа Firestore (например, при реконнекте листенера в рамках ЭТОГО
    ЖЕ запуска процесса) была бы молча проигнорирована, а запись потеряна
    до следующего рестарта бота."""
    if _watcher_dedup['changeLog'].is_processed(doc_id):
        return
    uid = data.get('uid', '')
    published = False
    try:
        anketa_info = get_anketa_message_info(uid) if uid else None
        if anketa_info and anketa_info.get('channel_id') and anketa_info.get('message_id'):
            fresh_data = await get_profile_data(uid)
            thread, _, _ = await get_or_create_anketa_thread(uid, anketa_info, fresh_data)
            text = await build_changelog_message(doc_id, data)
            await send_chunked(thread, text)
        else:
            channel = await client.fetch_channel(ANKETA_CHANNEL_ID)
            text = await build_changelog_message(doc_id, data)
            await send_chunked(channel, text)
        published = True
    except Exception as e:
        print(f"❌ Ошибка публикации записи changeLog ({doc_id}): {e}")
    if published:
        _watcher_dedup['changeLog'].mark_processed(doc_id)
        await set_watcher_last_ts('changeLog', _extract_timestamp(data.get('createdAt')))


_LAST_ANKETA_EMBED_SNAPSHOT = {}
_ANKETA_EDIT_LOCK = asyncio.Lock()
_ANKETA_EDIT_MIN_INTERVAL = 1.5  # секунд между последовательными правками анкет

# Только эти поля реально попадают в отображаемую анкету (build_anketa_embed).
# gameStats, disciplinaryActions и прочие поля меняются НАМНОГО чаще (при
# каждом отыгрыше/взыскании), но никак не влияют на текст анкеты — сравнение
# именно по этому короткому списку ДО построения embed'а позволяет пропускать
# 'пустые' MODIFIED-события без единого сетевого вызова (fetch_channel,
# fetch_message, поиск участника гильдии, запрос 'кого пригласил').
_ANKETA_RELEVANT_FIELDS = (
    'callsign', 'email', 'fullName', 'age', 'timezone', 'birthDate',
    'discordId', 'steamId', 'steamProfileUrl', 'armaId', 'extraContacts',
    'telegramUrl', 'vkUrl', 'referrerCallsign', 'referredByText',
    'availability', 'howFound', 'whyJoin', 'gamesInterested', 'gameRoles',
    'experienceByGame', 'hoursByGame',
)
_LAST_ANKETA_RAW_FINGERPRINT: dict[str, str] = {}


def _anketa_raw_fingerprint(data: dict) -> str:
    relevant = {k: data.get(k) for k in _ANKETA_RELEVANT_FIELDS}
    raw = json.dumps(relevant, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode('utf-8')).hexdigest()


async def handle_profile_modified_watch(uid, data):
    """Реагирует на MODIFIED-события коллекции 'profiles'. Если у этого uid
    есть опубликованная анкета — embed обновляется live.

    Двухуровневая защита от лишней работы:
    1) ДЕШЁВЫЙ fingerprint по сырым полям анкеты — считается ДО любых сетевых
       вызовов. Если ни одно отображаемое поле не изменилось (например,
       событие вызвано инкрементом gameStats после явки), выходим
       НЕМЕДЛЕННО — без fetch_channel, fetch_message, поиска участника
       гильдии и запроса 'кого пригласил'.
    2) Финальное сравнение уже построенного embed'а — страхует от редких
       случаев, когда сырые поля совпали, но итоговый рендер всё равно
       отличается (например, изменилось состояние поиска Discord-профиля)."""
    anketa_info = get_anketa_message_info(uid)
    if not anketa_info or not anketa_info.get('channel_id') or not anketa_info.get('message_id'):
        return

    raw_fp = _anketa_raw_fingerprint(data)
    if _LAST_ANKETA_RAW_FINGERPRINT.get(uid) == raw_fp:
        return
    # ВАЖНО: запись fingerprint'а перенесена НИЖЕ, после успешного edit.
    # Раньше отпечаток фиксировался ЗДЕСЬ, ДО сетевых вызовов — если
    # fetch_channel/fetch_message/edit падали из-за транзиентного сбоя сети,
    # отпечаток уже считался "актуальным", и анкета оставалась устаревшей
    # до СЛЕДУЮЩЕГО реального изменения данных профиля (что могло не
    # произойти долго).

    try:
        channel = await client.fetch_channel(anketa_info['channel_id'])
        message = await channel.fetch_message(anketa_info['message_id'])
        was_new = bool(message.embeds and message.embeds[0].title and message.embeds[0].title.startswith("Новая анкета"))
        embed = await build_anketa_embed(uid, data, is_new=was_new)
    except Exception as e:
        print(f"⚠️ Не удалось подготовить обновление анкеты для uid={uid}: {e}")
        return

    snapshot_key = json.dumps(embed.to_dict(), sort_keys=True, default=str)
    if _LAST_ANKETA_EMBED_SNAPSHOT.get(uid) == snapshot_key:
        _LAST_ANKETA_RAW_FINGERPRINT[uid] = raw_fp
        return

    async with _ANKETA_EDIT_LOCK:
        try:
            await message.edit(embed=embed)
            _LAST_ANKETA_EMBED_SNAPSHOT[uid] = snapshot_key
            _LAST_ANKETA_RAW_FINGERPRINT[uid] = raw_fp
        except Exception as e:
            print(f"⚠️ Не удалось live-обновить анкету для uid={uid}: {e}")
        finally:
            await asyncio.sleep(_ANKETA_EDIT_MIN_INTERVAL)

_LAST_KNOWN_ARMA_COMPOSITION: dict[str, str] = {}
# При старте загружается время предыдущего запуска из ADMIN_ANCHORS_FILE.
# Это позволяет отличить реально новые профили от полного ADDED-снимка Firestore.
_RESERVIST_PROFILE_CREATED_AFTER_TS = 0.0
_RESERVIST_ANNOUNCEMENT_CHANNEL_ID = 1284893354978709639
_BIRTHDAY_ADMIN_CHANNEL_ID = 1470352063824265279
_BIRTHDAY_CHECK_LOCK = asyncio.Lock()
_RESERVIST_ANNOUNCEMENT_LOCK = asyncio.Lock()


async def _handle_roster_membership_change(uid: str, composition: str):
    """Отслеживает переходы состава конкретного бойца между 'состоит в
    активном составе клана' (Офицерский состав/Личный состав) и 'не состоит' (Отбор/
    Отставка/что угодно ещё). При КАЖДОМ таком переходе (а также при первом
    обнаружении этого uid вообще — что произойдёт для ВСЕХ профилей сразу
    при запуске бота, так как watcher слушает всю коллекцию 'profiles' без
    фильтра по дате и получает ADDED по всем уже существующим документам):
      1) сбрасывает часовой кэш состава клана — иначе новый/выбывший боец
         не появлялся бы (не исчезал бы) из результатов
         load_clan_members_from_firebase() до целого часа;
      2) немедленно планирует пересборку embed'а ВСЕХ активных мероприятий —
         иначе даже после сброса кэша список 'Не отметились' на уже
         опубликованных сообщениях остаётся замороженным до следующего
         случайного клика любого бойца по любой кнопке этого мероприятия."""
    previous_composition = _LAST_KNOWN_ARMA_COMPOSITION.get(uid)
    _LAST_KNOWN_ARMA_COMPOSITION[uid] = composition
    if previous_composition == composition:
        return
    was_active = previous_composition in ACTIVE_CLAN_COMPOSITIONS
    is_active = composition in ACTIVE_CLAN_COMPOSITIONS
    if previous_composition is not None and was_active == is_active:
        return  # переход между двумя "активными" (или двумя "неактивными") — состав ростера не изменился
    invalidate_clan_members_cache()
    await refresh_all_active_event_embeds()

_player_dm_state_lock = asyncio.Lock()
_clan_entry_role_grant_lock = asyncio.Lock()


def _disc_word_verb_from_russian_type(type_str: str):
    """('замечание','вынесено') / ('выговор','вынесен') — по русской строке
    type из самого объекта взыскания ('Замечание'/'Выговор'), с правильным
    грамматическим согласованием рода."""
    if type_str == 'Выговор':
        return 'выговор', 'вынесен'
    return 'замечание', 'вынесено'


def build_exclusion_dm_text(position: str) -> str:
    """Текст ЛС в момент перехода состава в 'Отставка' — различается в
    зависимости от должности."""
    if position == 'Непринятый боец':
        return es("📋 Ваша заявка на вступление в клан была рассмотрена командованием и, к сожалению, "
                   "не была принята.")
    if position == 'Уволенный боец':
        return es("🚫 Вы исключены из клана.")
    return es("ℹ️ Ваш статус в клане изменён на 'Отставка'. Если это ошибка — "
              "обратитесь к командованию.")
    if position == 'Уволившийся боец (ПСЖ)':
        return es("👋 Вы покинули клан. Спасибо за время, проведённое с нами! Вы всегда можете вернуться — "
                   "для этого договоритесь с командованием.")
    if position == 'Дезертир':
        return es("🚫 Вы исключены из клана. Вы всегда можете вернуться — для этого договоритесь с командованием.")
    return es("ℹ️ Ваш статус в клане изменён на 'Отставка'. Если это ошибка или вы хотите вернуться — "
              "обратитесь к командованию.")

def compute_membership_change_dm(previous_composition: str, previous_position: str,
                                  composition: str, position: str):
    """Возвращает текст ЛС о повышении/понижении состава или должности, либо
    None, если это не один из специально отслеживаемых переходов. Переходы
    В 'Отставка' сюда не входят — их обрабатывает build_exclusion_dm_text
    (проверяется раньше, см. handle_player_dm_notifications)."""
    if previous_composition == composition and previous_position == position:
        return None

    # Отбор -> Личный состав: кандидат стал полноценным членом клана
    if previous_composition == 'Отбор' and composition == 'Личный состав':
        return es("🎉 Поздравляем! Вы стали полноценным членом клана — переведены в состав «Личный состав»!")

    # Внутри "Отбор": заявка успешно рассмотрена (Новобранец -> Принятый новобранец)
    if previous_composition == 'Отбор' and composition == 'Отбор':
        if previous_position == 'Новобранец' and position == 'Принятый новобранец':
            return es("🎉 Ваша заявка успешно рассмотрена командованием! Вы стали принятым новобранцем, осталось только завершить все процедуры регистрации!")
        return None

    # Личный состав <-> Офицерский состав
    if previous_composition == 'Личный состав' and composition == 'Офицерский состав':
        return es("🎉 Поздравляем с повышением! Вы переведены из «Личного состава» в «Офицерский состав».")
    if previous_composition == 'Офицерский состав' and composition == 'Личный состав':
        return es("📋 Вы переведены из «Офицерского состава» в «Личный состав».")

    # Внутри "Офицерский состав": изменение должности вверх/вниз
    if previous_composition == 'Офицерский состав' and composition == 'Офицерский состав' and previous_position != position:
        prev_rank = _OFITSERSKIY_SOSTAV_POSITION_RANK.get(_map_ofitserskiy_sostav_position(previous_position), 0)
        new_rank = _OFITSERSKIY_SOSTAV_POSITION_RANK.get(_map_ofitserskiy_sostav_position(position), 0)
        if new_rank > prev_rank:
            return es(f"🎉 Поздравляем с повышением в должности! Новая должность: **{position}**.")
        if new_rank < prev_rank:
            return es(f"📋 Вы понижены в должности. Новая должность: **{position}**.")

    return None

async def handle_player_dm_notifications(uid: str, member, composition: str, position: str,
                                          current_actions: list, data: dict):
    """Единая точка диффа персонального состояния бойца для точечных ЛС:
      - назначение/снятие дисциплинарных взысканий (Arma Reforger) —
        неважно, вынесено ботом или вручную на сайте, диффится по факту
        содержимого массива gameDisciplinaryActions;
      - исключение из клана (переход composition -> 'Отставка'), текст
        зависит от должности;
      - новые награды (gameAwards по каждой игре + globalAwards).

    При ПЕРВОЙ встрече с этим uid (первый запуск бота с этой фичей либо
    первая ADDED-доставка документа) состояние только 'сеется' молча — без
    единого уведомления, иначе включение фичи разослало бы ЛС всем бойцам
    про их уже существующую историю.

    Подавление (п.1): если боец УЖЕ был в составе 'Отставка' до этого вызова
    И остаётся в нём сейчас — уведомления о взысканиях не отправляются.
    Момент САМОГО перехода в 'Отставка' (например, взыскание, ставшее
    причиной исключения) под это ограничение не подпадает."""
    if not member:
        return None, False

    async with _player_dm_state_lock:
        state = load_json(PLAYER_DM_STATE_FILE, {})
        entry = state.get(uid)
        first_seen = entry is None
        entry = entry or {}
        previous_composition = entry.get('composition')
        previous_position = entry.get('position')
        previous_actions = entry.get('actions', {})
        prev_award_counts = entry.get('award_counts', {'game': {}, 'global': 0})

        current_position_is_reservist = 'боец запаса' in (position or '').strip().casefold()
        profile_created_at = _parse_firestore_dt(data.get('createdAt'))
        is_new_profile_since_previous_run = bool(
            first_seen and profile_created_at
            and profile_created_at.timestamp() >= _RESERVIST_PROFILE_CREATED_AFTER_TS
            and _RESERVIST_PROFILE_CREATED_AFTER_TS > 0
        )
        is_rank_transition = bool(
            not first_seen and previous_position is not None
            and not ('боец запаса' in (previous_position or '').strip().casefold())
        )
        if (current_position_is_reservist
                and composition in ACTIVE_CLAN_COMPOSITIONS
                and (is_rank_transition or is_new_profile_since_previous_run)):
            entry['reservist_announcement_pending'] = {
                'member_id': member.id,
                'nickname': member.display_name,
                'position': position,
            }

        # Одноразовая выдача всех проектных ролей и роли вылазок при вступлении
        # в клан: «Отбор» -> «Личный состав». Маркер сохраняется до успешного ответа
        # Discord API, поэтому временная ошибка выдачи не теряет назначение.
        if previous_composition == 'Отбор' and composition == 'Личный состав':
            entry['clan_entry_roles_pending'] = True
        elif composition != 'Личный состав':
            entry.pop('clan_entry_roles_pending', None)

        current_actions_map = {a['id']: a for a in current_actions if a.get('id')}
        game_awards = data.get('gameAwards', {}) or {}
        global_awards = data.get('globalAwards', []) or []
        new_game_counts = {game: len(awards or []) for game, awards in game_awards.items()}

        if not first_seen:
            # --- Дисциплина: назначение/снятие ---
            suppress_discipline = (previous_composition == 'Отставка' and composition == 'Отставка')
            if not suppress_discipline:
                added_ids = set(current_actions_map) - set(previous_actions)
                removed_ids = set(previous_actions) - set(current_actions_map)
                now_ms = int(datetime.now(MSK).timestamp() * 1000)

                for action_id in added_ids:
                    action = current_actions_map[action_id]
                    word, verb = _disc_word_verb_from_russian_type(action.get('type', 'Замечание'))
                    expires_ts = int(action.get('expiresAtMs', 0) / 1000)
                    text = (
                        es(f"⚠️ Вам {verb} {word}") + f" ({action.get('type', '?')}):\n\n" +
                        f"> {action.get('reason', '—')}\n\n" +
                        (f"Действует до: <t:{expires_ts}:D>." if expires_ts else "")
                    )
                    await try_dm_member(member, text, context="новое дисциплинарное взыскание")

                for action_id in removed_ids:
                    old_action = previous_actions[action_id]
                    word, _ = _disc_word_verb_from_russian_type(old_action.get('type', 'Замечание'))
                    expired_naturally = old_action.get('expiresAtMs', 0) <= now_ms
                    prefix = "истёк срок действия" if expired_naturally else "снято досрочно командованием"
                    text = es(f"✅ С вас снято {word} ({prefix}):\n\n") + f"> {old_action.get('reason', '—')}"
                    await try_dm_member(member, text, context="снятие дисциплинарного взыскания")

            # --- Исключение из клана: ровно в момент перехода в 'Отставка' ---
            if composition == 'Отставка' and previous_composition != 'Отставка':
                await try_dm_member(member, build_exclusion_dm_text(position), context="исключение из клана")
            elif previous_composition is not None and previous_position is not None:
                # previous_position is not None — защита от миграции: если это
                # первый прогон ПОСЛЕ добавления отслеживания должности, у
                # старых записей previous_position ещё отсутствует, и сравнение
                # с текущей должностью дало бы ложное "понижение" для ВСЕХ
                # бойцов разом. При первом прогоне после патча состояние
                # только доучивается (см. запись entry['position'] ниже),
                # без единого сообщения.
                membership_text = compute_membership_change_dm(previous_composition, previous_position, composition, position)
                if membership_text:
                    await try_dm_member(member, membership_text, context="изменение состава/должности")

            # --- Награды: новые элементы по каждой игре + глобальные ---
            for game, awards in game_awards.items():
                awards = awards or []
                old_count = prev_award_counts.get('game', {}).get(game, 0)
                if len(awards) > old_count:
                    for award in awards[old_count:]:
                        text = (es(f"🏆 Новая награда ({game}): {award.get('icon', '')} **{award.get('name', '?')}**\n\n") +
                                f"> {award.get('description', '—')}")
                        await try_dm_member(member, text, context="новая награда")
            old_global_count = prev_award_counts.get('global', 0)
            if len(global_awards) > old_global_count:
                for award in global_awards[old_global_count:]:
                    text = (es(f"🏆 Новая награда: {award.get('icon', '')} **{award.get('name', '?')}**\n\n") +
                            f"> {award.get('description', '—')}")
                    await try_dm_member(member, text, context="новая награда")

        entry['composition'] = composition
        entry['position'] = position
        entry['actions'] = {
            aid: {'type': a.get('type'), 'reason': a.get('reason'), 'expiresAtMs': a.get('expiresAtMs', 0)}
            for aid, a in current_actions_map.items()
        }
        entry['award_counts'] = {'game': new_game_counts, 'global': len(global_awards)}
        state[uid] = entry
        save_json(PLAYER_DM_STATE_FILE, state)
        reservist_pending = entry.get('reservist_announcement_pending')
        onboarding_roles_pending = bool(entry.get('clan_entry_roles_pending'))

    if reservist_pending:
        await _publish_pending_reservist_announcement(uid, reservist_pending)
    return previous_composition, onboarding_roles_pending


async def _publish_pending_reservist_announcement(uid: str, pending: dict) -> bool:
    """Публикует отложенное объявление и снимает маркер только после успеха."""
    async with _RESERVIST_ANNOUNCEMENT_LOCK:
        # Повторный Firestore callback может прийти, пока предыдущая публикация
        # уже выполняется. Проверяем маркер под общим lock, чтобы не отправить дубль.
        current_state = load_json(PLAYER_DM_STATE_FILE, {})
        current_entry = current_state.get(uid) or {}
        if current_entry.get('reservist_announcement_pending') != pending:
            return False
        try:
            channel = client.get_channel(_RESERVIST_ANNOUNCEMENT_CHANNEL_ID)
            if channel is None:
                channel = await client.fetch_channel(_RESERVIST_ANNOUNCEMENT_CHANNEL_ID)
            member_id = int(pending.get('member_id') or 0)
            nickname = pending.get('nickname') or 'Новый боец'
            if member_id:
                text = es(f"🎉 <@{member_id}> теперь с нами! Игрок вошёл в состав клана и получил звание «Боец запаса».")
                allowed_mentions = discord.AllowedMentions(users=True, roles=False, everyone=False)
            else:
                text = es(f"🎉 **{nickname}** теперь с нами! Игрок вошёл в состав клана и получил звание «Боец запаса».")
                allowed_mentions = discord.AllowedMentions.none()
            await channel.send(text, allowed_mentions=allowed_mentions)

            async with _player_dm_state_lock:
                state = load_json(PLAYER_DM_STATE_FILE, {})
                entry = state.get(uid) or {}
                current_pending = entry.get('reservist_announcement_pending')
                if current_pending == pending:
                    entry.pop('reservist_announcement_pending', None)
                    entry['reservist_announcement_sent_at'] = datetime.now(MSK).isoformat()
                    state[uid] = entry
                    save_json(PLAYER_DM_STATE_FILE, state)
            print(f"✅ Объявление о новом бойце запаса опубликовано: {nickname} (uid={uid})")
            return True
        except Exception as e:
            # Маркер оставляем: retry-задача повторит отправку после восстановления Discord.
            print(f"⚠️ Не удалось опубликовать объявление о бойце запаса (uid={uid}): {e}")
            return False


async def retry_pending_reservist_announcements():
    """Повторяет объявления, которые не удалось отправить из-за сетевой ошибки."""
    state = load_json(PLAYER_DM_STATE_FILE, {})
    for uid, entry in state.items():
        pending = (entry or {}).get('reservist_announcement_pending')
        if pending:
            await _publish_pending_reservist_announcement(uid, pending)
            await asyncio.sleep(0.25)


def _firebase_birthdays_today_sync(month: int, day: int):
    """Читает только поля, нужные для списка дней рождения, из profiles."""
    if not fs_db:
        return []
    docs = fs_db.collection('profiles').select(['callsign', 'fullName', 'birthDate', 'gameRoles']).stream()
    birthdays = []
    for doc in docs:
        data = doc.to_dict() or {}
        raw_birth_date = data.get('birthDate')
        month_day = _birth_month_day(raw_birth_date)
        if month_day != (month, day):
            continue
        game_role = (data.get('gameRoles') or {}).get(CLAN_ROSTER_GAME) or {}
        composition = (game_role.get('composition') or '').strip()
        if composition not in ACTIVE_CLAN_COMPOSITIONS:
            continue
        callsign = (data.get('callsign') or '').strip()
        full_name = (data.get('fullName') or '').strip()
        display = f"{CLAN_TAG}{callsign}" if callsign else (full_name or doc.id)
        birthdays.append({'uid': doc.id, 'name': display})
    birthdays.sort(key=lambda item: item['name'].casefold())
    return birthdays


def _birth_month_day(value):
    """Извлекает месяц/день из Firestore datetime или распространённых строк дат."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.month, value.day
    if hasattr(value, 'month') and hasattr(value, 'day'):
        try:
            return int(value.month), int(value.day)
        except Exception:
            return None
    if isinstance(value, (int, float)):
        try:
            stamp = float(value)
            if stamp > 10_000_000_000:
                stamp /= 1000.0
            dt = datetime.fromtimestamp(stamp, MSK)
            return dt.month, dt.day
        except Exception:
            return None
    text_value = str(value).strip()
    if not text_value:
        return None
    for fmt in ('%d.%m.%Y', '%d.%m.%y', '%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y', '%Y/%m/%d'):
        try:
            parsed = datetime.strptime(text_value[:10], fmt)
            return parsed.month, parsed.day
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text_value.replace('Z', '+00:00'))
        return parsed.month, parsed.day
    except ValueError:
        return None


async def check_birthdays_today():
    """Раз в день сообщает администраторам о днях рождения бойцов клана."""
    if not USE_FIREBASE_BACKEND or not fs_db:
        return
    async with _BIRTHDAY_CHECK_LOCK:
        today = datetime.now(MSK).date()
        date_key = today.isoformat()
        anchors = load_json(ADMIN_ANCHORS_FILE, {})
        if anchors.get('birthdays_last_sent_date') == date_key:
            return
        loop = asyncio.get_running_loop()
        try:
            birthdays = await loop.run_in_executor(
                EXECUTOR, _firebase_birthdays_today_sync, today.month, today.day
            )
        except Exception as e:
            print(f"⚠️ Не удалось проверить дни рождения в Firebase: {e}")
            return
        if not birthdays:
            print(f"ℹ️ Сегодня ({date_key}) дней рождения среди действующего состава нет.")
            return

        channel = client.get_channel(_BIRTHDAY_ADMIN_CHANNEL_ID)
        if channel is None:
            try:
                channel = await client.fetch_channel(_BIRTHDAY_ADMIN_CHANNEL_ID)
            except Exception as e:
                print(f"⚠️ Не удалось получить канал для поздравлений с днём рождения: {e}")
                return
        guild = getattr(channel, 'guild', None) or member_index.guild
        role_mentions = []
        if guild:
            for role_key in ('kombat_arma', 'zam_kombat_arma'):
                mention = get_role_mention_by_id(guild, role_key)
                if mention:
                    role_mentions.append(mention)
        header = ' '.join(role_mentions)
        lines = [f"🎂 **Сегодня день рождения у бойца:**\n{item['name']}" for item in birthdays]
        chunks = []
        current = header
        for line in lines:
            candidate = (current + '\n\n' + line) if current else line
            if len(candidate) > 1800 and current:
                chunks.append(current)
                current = line
            else:
                current = candidate
        if current:
            chunks.append(current)
        try:
            for index, chunk in enumerate(chunks):
                await channel.send(
                    chunk,
                    allowed_mentions=discord.AllowedMentions(
                        roles=True if index == 0 else False,
                        users=False, everyone=False
                    )
                )
                if index + 1 < len(chunks):
                    await asyncio.sleep(0.5)
            anchors['birthdays_last_sent_date'] = date_key
            anchors['birthdays_last_sent_count'] = len(birthdays)
            save_json(ADMIN_ANCHORS_FILE, anchors)
            print(f"✅ Уведомления о днях рождения отправлены: {len(birthdays)}; дата={date_key}")
        except Exception as e:
            # Не записываем дату при частичной отправке: следующий запуск повторит попытку.
            print(f"⚠️ Не удалось полностью отправить поздравления с днём рождения: {e}")


async def _grant_clan_entry_optional_roles(member, uid: str) -> bool:
    """Выдаёт полный набор проектных ролей и «Вылазки ArmA» при вступлении.
    Возвращает True только если все требуемые роли найдены и Discord подтвердил
    добавление. Отсутствующая роль/ошибка оставляет onboarding-маркер для повтора."""
    roles_by_id = {role.id: role for role in member.roles}
    roles_to_add = []
    missing_names = []

    for role_key in CLAN_ENTRY_OPTIONAL_ROLE_KEYS:
        role_id = ROLE_IDS.get(role_key)
        role = member.guild.get_role(role_id) if role_id else None
        if role is None:
            missing_names.append(role_key)
        elif role.id not in roles_by_id:
            roles_to_add.append(role)

    if missing_names:
        print(
            f"⚠️ Не удалось полностью выдать роли при вступлении {member.display_name} (uid={uid}): "
            f"на сервере отсутствуют роли/ID: {', '.join(sorted(set(missing_names)))}. Повтор будет выполнен при следующем обновлении профиля."
        )
        return False

    try:
        if roles_to_add:
            await member.add_roles(
                *roles_to_add,
                reason="Вступление в клан: выдача ролей всех проектов и «Вылазки ArmA»"
            )
        return True
    except Exception as e:
        print(
            f"⚠️ Не удалось выдать проектные роли и «Вылазки ArmA» при вступлении "
            f"{member.display_name} (uid={uid}): {e}. Повтор будет выполнен при следующем обновлении профиля."
        )
        return False


async def _clear_clan_entry_roles_pending(uid: str):
    """Снимает retry-маркер только после успешной выдачи всех ролей."""
    async with _player_dm_state_lock:
        state = load_json(PLAYER_DM_STATE_FILE, {})
        entry = state.get(uid)
        if not entry:
            return
        entry.pop('clan_entry_roles_pending', None)
        entry['clan_entry_roles_granted_at'] = datetime.now(MSK).isoformat()
        save_json(PLAYER_DM_STATE_FILE, state)


async def sync_arma_member_state(uid: str, data: dict):
    """Синхронизирует роли Discord и никнейм бойца с составом/должностью
    в Firebase (направление Arma Reforger). Вызывается watcher'ом на КАЖДОЕ
    ADDED/MODIFIED событие коллекции 'profiles' — благодаря тому, что
    Firestore при первом подключении слушателя присылает ADDED для ВСЕХ уже
    существующих документов, эта же функция автоматически выполняет полную
    сверку ролей/никнеймов при каждом старте бота, без отдельного кода."""
    games_interested = data.get('gamesInterested', []) or []
    if CLAN_ROSTER_GAME not in games_interested:
        return

    discord_username = data.get('discordId') or ''
    if not discord_username:
        return
    member = await find_member_by_discord_username(discord_username)
    if not member:
        # Не засоряем Discord-логи, файловый лог и консоль повторяющимися
        # сообщениями о несовпадении discordId/username в профиле.
        return
    guild = member.guild

    # Если для этого Discord-аккаунта накоплены discord-only взыскания
    # 'ignoring_command' (боец получал их ДО регистрации на сайте) —
    # переносим их на сайт прямо сейчас, с сохранением исходных дат.
    await apply_pending_discipline_on_registration(uid, member)

    game_role = (data.get('gameRoles') or {}).get(CLAN_ROSTER_GAME) or {}
    composition = (game_role.get('composition') or '').strip()
    position = (game_role.get('position') or '').strip()

    runtime_previous_composition = _LAST_KNOWN_ARMA_COMPOSITION.get(uid)
    await _handle_roster_membership_change(uid, composition)

    now_ms = int(datetime.now(MSK).timestamp() * 1000)
    game_da = (data.get('gameDisciplinaryActions') or {}).get(CLAN_ROSTER_GAME, []) or []
    active_warnings = len([a for a in game_da if a.get('type') == 'Замечание' and a.get('expiresAtMs', 0) > now_ms])
    active_reprimands = len([a for a in game_da if a.get('type') == 'Выговор' and a.get('expiresAtMs', 0) > now_ms])

    previous_composition, onboarding_roles_pending = await handle_player_dm_notifications(
        uid, member, composition, position, game_da, data
    )

    # Резервный источник перехода — in-memory история, если постоянная запись
    # PLAYER_DM_STATE_FILE отсутствовала/ещё не была создана до этого события.
    if (previous_composition is None and runtime_previous_composition == 'Отбор'
            and composition == 'Личный состав' and not onboarding_roles_pending):
        async with _player_dm_state_lock:
            state = load_json(PLAYER_DM_STATE_FILE, {})
            entry = state.setdefault(uid, {})
            if entry.get('composition') == 'Личный состав':
                entry['clan_entry_roles_pending'] = True
                save_json(PLAYER_DM_STATE_FILE, state)
                onboarding_roles_pending = True

    result = compute_arma_role_keys(composition, position, active_warnings, active_reprimands)
    if result is None:
        return  # состав неизвестен/не заполнен — роли не трогаем
    desired_keys, guest_action = result

    desired_role_ids = {ROLE_IDS[k] for k in desired_keys if ROLE_IDS.get(k)}
    managed_role_keys = set(ARMA_MANAGED_ROLE_KEYS)
    # Проектные роли выбираются игроком самостоятельно: не трогаем их
    # при обычной синхронизации активного состава, но снимаем при 'Отставке'
    # и при достижении порога 3 замечания + 3 выговора.
    is_expelled_by_discipline = (
        active_warnings >= MAX_ACTIVE_WARNINGS
        and active_reprimands >= MAX_ACTIVE_REPRIMANDS
    )
    if composition == 'Отставка' or is_expelled_by_discipline:
        managed_role_keys.update(PROJECT_ROLE_KEYS)
        managed_role_keys.add('outings_arma')
    managed_role_ids = {ROLE_IDS[k] for k in managed_role_keys if ROLE_IDS.get(k)}
    current_managed_roles = {r for r in member.roles if r.id in managed_role_ids}
    desired_roles = {guild.get_role(rid) for rid in desired_role_ids}
    desired_roles.discard(None)

    to_add = desired_roles - current_managed_roles
    to_remove = current_managed_roles - desired_roles

    try:
        if to_add:
            await member.add_roles(*to_add, reason="Синхронизация состава/должности ArmA с сайтом")
        if to_remove:
            await member.remove_roles(*to_remove, reason="Синхронизация состава/должности ArmA с сайтом")
    except Exception as e:
        print(f"⚠️ Не удалось синхронизировать роли ArmA для {member.display_name} (uid={uid}): {e}")

    if onboarding_roles_pending and composition == 'Личный состав' and not is_expelled_by_discipline:
        async with _clan_entry_role_grant_lock:
            # Повторный watcher мог уже обработать этот переход параллельно.
            # Перед API-вызовом перечитываем pending-флаг, чтобы не слать
            # несколько одинаковых запросов на выдачу одной группы ролей.
            latest_state = load_json(PLAYER_DM_STATE_FILE, {})
            latest_entry = latest_state.get(uid, {})
            if latest_entry.get('composition') == 'Личный состав' and latest_entry.get('clan_entry_roles_pending'):
                if await _grant_clan_entry_optional_roles(member, uid):
                    await _clear_clan_entry_roles_pending(uid)

    guest_role_id = ROLE_IDS.get(ARMA_GUEST_ROLE_KEY)
    guest_role = guild.get_role(guest_role_id) if guest_role_id else None
    if guest_role:
        try:
            if guest_action == 'add' and guest_role not in member.roles:
                await member.add_roles(guest_role, reason="Автовыдача 'Гость ArmA' — состав 'Отбор'")
            elif guest_action == 'remove' and guest_role in member.roles:
                await member.remove_roles(guest_role, reason="Снятие 'Гость ArmA' — исключение/дисциплина")
        except Exception as e:
            print(f"⚠️ Не удалось обновить роль 'Гость ArmA' для {member.display_name} (uid={uid}): {e}")

    # === Никнейм: с клантегом для "Личный состав"/"Офицерский состав", без тега для
    # "Отбор" (только позывной) и "Отставка" (тег снимается, остаётся
    # только позывной) — см. compute_desired_nickname().
    callsign = (data.get('callsign') or '').strip()
    desired_nick = compute_desired_nickname(composition, callsign)
    if desired_nick:
        desired_nick = desired_nick[:32]  # лимит Discord на никнейм
        if member.display_name != desired_nick:
            try:
                await member.edit(nick=desired_nick, reason="Синхронизация позывного/клантега с сайтом")
            except discord.Forbidden:
                print(f"⚠️ Недостаточно прав для смены ника {member.display_name} "
                      f"(возможно, участник выше бота по иерархии ролей)")
            except Exception as e:
                print(f"⚠️ Не удалось изменить никнейм для {member.display_name} (uid={uid}): {e}")


async def handle_new_notification_watch(doc_id, data):
    if _watcher_dedup['notifications'].is_processed(doc_id):
        return
    published = False
    try:
        thread_id = await get_notifications_thread_id()
        if thread_id:
            thread = await client.fetch_channel(thread_id)
            text = await build_notification_message(data.get('uid', ''), data)
            await send_chunked(thread, text)
            published = True
        # Если якорь 'ℹ️ Уведомления' ещё не создан — published остаётся False,
        # watermark НЕ продвигается, и уведомление будет повторно предложено
        # к обработке позже (когда якорь появится), а не потеряно навсегда.
    except Exception as e:
        print(f"❌ Ошибка публикации уведомления ({doc_id}): {e}")
    if published:
        _watcher_dedup['notifications'].mark_processed(doc_id)
        await set_watcher_last_ts('notifications', _extract_timestamp(data.get('createdAt')))


def _log_watch_task_exception(doc_id, collection_hint: str = ""):
    """Callback для future от run_coroutine_threadsafe — БЕЗ него необработанное
    исключение внутри асинхронного обработчика (handle_new_profile_watch,
    sync_arma_member_state и т.д.) улетало в никуда: run_coroutine_threadsafe
    возвращает concurrent.futures.Future, результат которого никто не проверял,
    поэтому любая ошибка внутри обработчика (например, KeyError из-за
    неожиданного формата данных) была НЕВИДИМА ни в консоли, ни в Discord-логах."""
    def _cb(future):
        try:
            exc = future.exception()
        except Exception:
            return
        if exc:
            print(f"❌ Необработанная ошибка в обработчике watcher'а{f' ({collection_hint})' if collection_hint else ''} "
                  f"для документа {doc_id}: {exc}")
    return _cb


def _make_on_added_callback(handler_coro, watch_types=('ADDED',)):
    """Обёртка над Firestore watch-колбэком (выполняется в отдельном grpc-потоке).
    Передаёт обработку в основной event loop бота через run_coroutine_threadsafe.
    watch_types позволяет реагировать не только на новые документы (ADDED),
    но и на изменения существующих (MODIFIED) — нужно для live-обновления
    embed'а анкеты при изменении состава/должности бойца."""
    def _callback(col_snapshot, changes, read_time):
        for change in changes:
            if change.type.name not in watch_types:
                continue
            doc = change.document
            data = doc.to_dict() or {}
            if MAIN_EVENT_LOOP:
                try:
                    future = asyncio.run_coroutine_threadsafe(handler_coro(doc.id, data), MAIN_EVENT_LOOP)
                    future.add_done_callback(_log_watch_task_exception(doc.id, getattr(handler_coro, '__name__', '')))
                except Exception as e:
                    print(f"❌ Ошибка планирования обработки документа {doc.id}: {e}")
    return _callback


async def setup_firestore_watchers():
    """Запускает realtime-слежение (push, без задержки) за новыми анкетами,
    записями changeLog и уведомлениями. При первом включении фичи не постит
    историю — точка отсчёта ставится на текущий момент."""
    global FIRESTORE_WATCHERS_STARTED, MAIN_EVENT_LOOP
    if FIRESTORE_WATCHERS_STARTED:
        return
    FIRESTORE_WATCHERS_STARTED = True

    if not fs_db:
        print("⚠️ Firebase не инициализирован — realtime-уведомления не будут работать")
        return

    MAIN_EVENT_LOOP = asyncio.get_running_loop()

    watch_configs = [
        ('profiles', handle_new_profile_watch),
        ('changeLog', handle_new_changelog_watch),
        ('notifications', handle_new_notification_watch),
    ]

    for collection_name, handler in watch_configs:
        try:
            last_ts_epoch = await get_watcher_last_ts(collection_name)
            if last_ts_epoch is None:
                threshold = datetime.now(pytz.UTC)
                await set_watcher_last_ts(collection_name, threshold)
            else:
                threshold = datetime.fromtimestamp(last_ts_epoch, tz=pytz.UTC)

            query = fs_db.collection(collection_name).where(filter=FieldFilter('createdAt', '>', threshold))
            watch = query.on_snapshot(_make_on_added_callback(handler))
            FIRESTORE_WATCH_HANDLES.append(watch)
            print(f"✅ Запущено realtime-слежение за коллекцией '{collection_name}'")
        except Exception as e:
            print(f"❌ Не удалось запустить слежение за '{collection_name}': {e}")

    # Отдельный watcher: live-обновление embed'а анкеты при ЛЮБОМ изменении
    # документа в 'profiles' (включая состав/должность, которые НЕ проходят
    # через changeLog). Слушаем ВСЮ коллекцию без фильтра по createdAt, так как
    # интересуют именно MODIFIED-события уже существующих документов.
    try:
        watch = fs_db.collection('profiles').on_snapshot(
            _make_on_added_callback(handle_profile_modified_watch, watch_types=('MODIFIED',))
        )
        FIRESTORE_WATCH_HANDLES.append(watch)
        print("✅ Запущено live-слежение за изменениями профилей (для обновления анкет)")
    except Exception as e:
        print(f"❌ Не удалось запустить live-слежение за изменениями профилей: {e}")
        
    # Отдельный watcher: синхронизация ролей/никнейма ArmA (состав, должность,
    # дисциплина). Слушает ВСЮ коллекцию 'profiles' БЕЗ фильтра по createdAt и
    # реагирует на ADDED+MODIFIED — благодаря семантике Firestore, при первом
    # подключении слушателя ВСЕ уже существующие документы придут как ADDED,
    # то есть эта строчка одновременно даёт полную сверку ролей/никнеймов при
    # каждом старте бота (устраняет рассинхронизацию, накопившуюся, пока бот
    # был выключен) — без отдельной функции стартовой синхронизации.
    try:
        watch = fs_db.collection('profiles').on_snapshot(
            _make_on_added_callback(sync_arma_member_state, watch_types=('ADDED', 'MODIFIED'))
        )
        FIRESTORE_WATCH_HANDLES.append(watch)
        print("✅ Запущено live-слежение за составом/должностью бойцов ArmA (роли и никнейм)")
    except Exception as e:
        print(f"❌ Не удалось запустить слежение за составом/должностью ArmA: {e}")


# ============== УЧЁТ ОТЫГРЫШЕЙ (GAMESTATS) ==============

GAMESTATS_GAME_NAME = "Arma Reforger"

CALLSIGN_UID_CACHE = {}
CALLSIGN_UID_CACHE_TIME = {}
CALLSIGN_UID_CACHE_TTL = 3600
CALLSIGN_UID_NEGATIVE_TTL = 60

def _normalize_callsign_for_lookup(nickname_with_tag: str) -> str:
    name = nickname_with_tag
    if name.startswith(CLAN_TAG):
        name = name[len(CLAN_TAG):]
    return name.strip().lower()


def _firebase_lookup_uid_by_callsign_sync(callsign_lower):
    doc = fs_db.collection('callsigns').document(callsign_lower).get()
    if doc.exists:
        return (doc.to_dict() or {}).get('uid')
    return None


async def get_uid_by_nickname(nickname: str):
    key = _normalize_callsign_for_lookup(nickname)
    now = datetime.now().timestamp()
    cached_time = CALLSIGN_UID_CACHE_TIME.get(key, 0)
    cached_value = CALLSIGN_UID_CACHE.get(key)
    ttl = CALLSIGN_UID_NEGATIVE_TTL if (key in CALLSIGN_UID_CACHE and cached_value is None) else CALLSIGN_UID_CACHE_TTL
    if key in CALLSIGN_UID_CACHE and (now - cached_time) < ttl:
        return cached_value
    if not fs_db:
        return CALLSIGN_UID_CACHE.get(key)
    try:
        loop = asyncio.get_event_loop()
        uid = await loop.run_in_executor(EXECUTOR, _firebase_lookup_uid_by_callsign_sync, key)
        CALLSIGN_UID_CACHE[key] = uid
        CALLSIGN_UID_CACHE_TIME[key] = now
        return uid
    except Exception as e:
        print(f"⚠️ Не удалось найти uid для позывного '{nickname}': {e}")
        return CALLSIGN_UID_CACHE.get(key)


def _apply_gamestats_increment_sync(uid, ko_delta, ks_delta, soldier_delta):
    """Инкрементирует gameStats бойца. При отсутствии ДОКУМЕНТА профиля —
    создаёт структуру с нуля (это единственный безопасный случай перезаписи,
    так как реальной статистики физически нет). При ЛЮБОЙ ДРУГОЙ ошибке
    (сеть, permission, timeout) — НЕ пытается 'восстановиться' перезаписью:
    это раньше могло затереть уже накопленную статистику дельтой вместо
    инкремента. Вместо этого исключение пробрасывается выше — вызывающий
    код (apply_attendance_to_gamestats) узнаёт о неудаче и не считает
    начисление применённым (важно для идемпотентности при повторной явке)."""
    doc_ref = fs_db.collection('profiles').document(uid)
    updates = {}
    if ko_delta:
        updates[f'gameStats.{GAMESTATS_GAME_NAME}.koCount'] = firestore.Increment(ko_delta)
    if ks_delta:
        updates[f'gameStats.{GAMESTATS_GAME_NAME}.ksCount'] = firestore.Increment(ks_delta)
    if soldier_delta:
        updates[f'gameStats.{GAMESTATS_GAME_NAME}.playedAsSoldierCount'] = firestore.Increment(soldier_delta)
    if not updates:
        return
    try:
        doc_ref.update(updates)
    except google_exceptions.NotFound:
        # Документа профиля физически не существует — единственный случай,
        # когда 'начать с нуля' безопасен (существующей статистики нет).
        doc_ref.set({
            'gameStats': {
                GAMESTATS_GAME_NAME: {
                    'koCount': max(ko_delta, 0),
                    'ksCount': max(ks_delta, 0),
                    'playedAsSoldierCount': max(soldier_delta, 0),
                }
            }
        }, merge=True)


def _create_notification_sync(uid, message):
    fs_db.collection('notifications').add({
        'uid': uid,
        'message': message,
        'read': False,
        'createdAt': firestore.SERVER_TIMESTAMP,
    })


async def create_gamestats_notification(uid, message):
    if not fs_db or not message:
        return
    loop = asyncio.get_event_loop()
    try:
        await loop.run_in_executor(EXECUTOR, _create_notification_sync, uid, message)
    except Exception as e:
        print(f"⚠️ Не удалось создать уведомление для {uid}: {e}")


def build_gamestats_notification_message(ko_delta, ks_delta, soldier_delta):
    parts = []
    if soldier_delta > 0:
        parts.append(("бойца", soldier_delta))
    if ko_delta > 0:
        parts.append(("командира отделения", ko_delta))
    if ks_delta > 0:
        parts.append(("командира стороны", ks_delta))
    if not parts:
        return None
    if len(parts) == 1:
        label, count = parts[0]
        return f"{GAMESTATS_GAME_NAME}: зачтён отыгрыш за {label} (+{count})."
    joined = ", ".join(f"за {label} (+{count})" for label, count in parts)
    return f"{GAMESTATS_GAME_NAME}: зачтены отыгрыши: {joined}."


def _extract_game_triples_from_wizard(wizard):
    """[(players, squad_commanders_list, side_commander), ...] — один элемент на игру."""
    if wizard.num_games == 0:
        return [(wizard.data.get('overall', []), wizard.commanders.get('overall') or [], wizard.side_commanders.get('overall'))]
    return [
        (wizard.data.get(i, []), wizard.commanders.get(i) or [], wizard.side_commanders.get(i))
        for i in range(wizard.num_games)
    ]


def _normalize_commanders_field(record_part, singular_key, plural_key):
    """Обратная совместимость: старые записи хранили ОДНОГО командира
    в поле singular_key (строка), новые — список в plural_key."""
    if plural_key in record_part:
        val = record_part.get(plural_key) or []
        return val if isinstance(val, list) else ([val] if val else [])
    val = record_part.get(singular_key)
    return [val] if val else []


def _extract_game_triples_from_record(record):
    """То же самое, но из уже сохранённой в Firebase записи явки
    (нужно для вычисления 'старых' отыгрышей и 'старых' командиров
    при повторной подаче явки — чтобы не задваивать инкременты и сдвиги очереди)."""
    if not record:
        return []
    if 'overall_players' in record:
        commanders = _normalize_commanders_field(record, 'overall_commander', 'overall_commanders')
        return [(record.get('overall_players', []), commanders, record.get('overall_side_commander'))]
    games = record.get('games', {}) or {}
    triples = []
    for key in sorted(games.keys(), key=lambda k: int(k) if k.isdigit() else 0):
        g = games[key]
        commanders = _normalize_commanders_field(g, 'commander', 'commanders')
        triples.append((g.get('players', []), commanders, g.get('side_commander')))
    return triples


def _tally_from_triples(triples):
    """Считает отыгрыши по ролям. Поддерживает НЕСКОЛЬКО командиров отделения
    на одну игру — каждый из них корректно получает +1 к koCount."""
    per_player = {}

    def bump(nickname, field):
        per_player.setdefault(nickname, {'ko': 0, 'ks': 0, 'soldier': 0})[field] += 1

    for players, squad_commanders, side_commander in triples:
        squad_commanders = squad_commanders or []
        for player in (players or []):
            is_ko = player in squad_commanders
            is_ks = (player == side_commander)
            if is_ko:
                bump(player, 'ko')
            if is_ks:
                bump(player, 'ks')
            if not is_ko and not is_ks:
                bump(player, 'soldier')
    return per_player

def _move_uid_to_queue_back_sync(uid):
    """Атомарно (в транзакции Firestore) перемещает uid в конец очереди
    /queue/state.current, если он там присутствует. Если uid не найден —
    ничего не делает: самовольно добавлять кого-либо в очередь — не задача
    бота, это прерогатива администрации/сайта."""
    doc_ref = fs_db.collection('queue').document('state')
    transaction = fs_db.transaction()

    @firestore.transactional
    def _txn(transaction, doc_ref, uid):
        snapshot = doc_ref.get(transaction=transaction)
        data = snapshot.to_dict() if snapshot.exists else {}
        current = list(data.get('current', []) or [])
        idx = None
        for i, entry in enumerate(current):
            if isinstance(entry, dict) and entry.get('uid') == uid:
                idx = i
                break
        if idx is None:
            return False
        entry = current.pop(idx)
        current.append(entry)
        transaction.set(doc_ref, {'current': current}, merge=True)
        return True

    return _txn(transaction, doc_ref, uid)


async def move_squad_commander_to_queue_back(nickname: str):
    uid = await get_uid_by_nickname(nickname)
    if not uid:
        print(f"⚠️ Не удалось найти uid для '{nickname}' — сдвиг очереди пропущен")
        return
    loop = asyncio.get_event_loop()
    try:
        moved = await loop.run_in_executor(EXECUTOR, _move_uid_to_queue_back_sync, uid)
        if moved:
            print(f"🔁 '{nickname}' сдвинут в конец очереди на командование отделением")
    except Exception as e:
        print(f"❌ Ошибка сдвига очереди для '{nickname}': {e}")
    # Инвалидируем локальный кэш очереди, чтобы embed сразу показал актуальные данные
    QUEUE_CACHE['current'] = None
    QUEUE_CACHE['time'] = 0


async def apply_squad_commander_queue_promotion(wizard, old_record=None):
    """Сдвигает в конец очереди на командование отделением ВСЕХ НОВЫХ
    (не назначавшихся ранее в этой же явке — важно при повторном редактировании)
    командиров отделения, по одному, СТРОГО в порядке игр: сначала командир(ы)
    первой игры, затем второй, и т.д. Если на одной игре несколько командиров —
    порядок между ними не критичен (двигаются последовательно друг за другом).
    Возвращает True, если была хотя бы одна фактическая перестановка."""
    new_triples = _extract_game_triples_from_wizard(wizard)
    old_triples = _extract_game_triples_from_record(old_record) if old_record else []

    ordered_new_commanders = []
    for game_idx, (_, new_commanders, _) in enumerate(new_triples):
        old_commanders = old_triples[game_idx][1] if game_idx < len(old_triples) else []
        for nickname in (new_commanders or []):
            if nickname not in old_commanders:
                ordered_new_commanders.append(nickname)

    for nickname in ordered_new_commanders:
        await move_squad_commander_to_queue_back(nickname)

    return len(ordered_new_commanders) > 0


async def refresh_all_active_event_embeds():
    """Обновляет embed всех активных (ещё не начавшихся/идущих) мероприятий —
    вызывается после сдвига очереди, чтобы поле 'Ожидаемый командир отделения'
    сразу отражало актуальное состояние во всех будущих мероприятиях.

    Использует read_json (без deepcopy — только чтение статуса) и планирует
    обновление через уже существующий embed_refresher (коалесирующий батч
    с debounce 1.5с) вместо прямого await refresh_event_message() + sleep(1)
    на каждое мероприятие — раньше это давало секунды простоя на каждый
    сдвиг очереди, пропорционально числу активных мероприятий."""
    events = read_json(EVENTS_FILE, {})
    for event_id, event in events.items():
        if event.get('status', 'active') != 'active':
            continue
        embed_refresher.schedule(event_id)

async def refresh_event_embeds_overlapping_period(start_iso: str, end_iso: str):
    """Планирует обновление embed'а КАЖДОГО мероприятия (независимо от
    текущего статуса — active/cancelled/completed), чья дата начала попадает
    в период [start_iso; end_iso]. Вызывается при ЛЮБОМ изменении статуса
    отпуска (оформление, утверждение, закрытие досрочно/по расписанию) —
    иначе список 'Не отметились' на уже опубликованных сообщениях (как
    активных, так и уже завершённых мероприятий) остаётся замороженным на
    момент последнего рендера и не отражает актуальный статус отпуска бойца."""
    try:
        start_date = datetime.fromisoformat(start_iso).date()
        end_date = datetime.fromisoformat(end_iso).date()
    except Exception:
        return
    events = read_json(EVENTS_FILE, {})
    for event_id, event in events.items():
        try:
            event_date = datetime.fromtimestamp(event['start_time'], MSK).date()
        except Exception:
            continue
        if start_date <= event_date <= end_date:
            embed_refresher.schedule(event_id)

async def apply_attendance_to_gamestats(wizard, old_tally: dict = None):
    """Считает НЕТТО-изменение отыгрышей (новая явка минус старая) и
    инкрементит gameStats в Firebase + создаёт уведомление игроку при
    положительном приросте.

    old_tally — словарь {nickname: {'ko':x,'ks':y,'soldier':z}}, отражающий
    статистику, УЖЕ ПРИМЕНЁННУЮ к Firebase на момент предыдущей подачи явки
    (а не весь старый снимок отчёта, как было раньше) — это позволяет точно
    посчитать дельту по каждому бойцу отдельно.

    Возвращает dict {nickname: new_tally_value} ТОЛЬКО для тех бойцов, чья
    дельта была успешно применена (или была нулевой). Раньше при частичном
    сбое (например, 1 из 26 бойцов не прошёл) весь батч считался либо
    полностью успешным, либо полностью неуспешным — и при повторной подаче
    той же явки ВСЕ 25 успешных бойцов получали ПОВТОРНОЕ начисление,
    потому что базой для дельты оставался старый, полностью неприменённый
    снимок. Теперь вызывающий код (finalize_attendance) мержит успешные
    результаты точечно, оставляя неуспешных на следующую попытку."""
    old_tally = old_tally or {}
    new_tally = _tally_from_triples(_extract_game_triples_from_wizard(wizard))

    succeeded = {}

    for nickname in set(new_tally) | set(old_tally):
        new_c = new_tally.get(nickname, {'ko': 0, 'ks': 0, 'soldier': 0})
        old_c = old_tally.get(nickname, {'ko': 0, 'ks': 0, 'soldier': 0})
        ko_delta = new_c['ko'] - old_c['ko']
        ks_delta = new_c['ks'] - old_c['ks']
        soldier_delta = new_c['soldier'] - old_c['soldier']

        if ko_delta == 0 and ks_delta == 0 and soldier_delta == 0:
            # Уже в синхронизированном состоянии — применять нечего,
            # но фиксируем как "успешно обработанного" для merge.
            succeeded[nickname] = new_c
            continue

        uid = await get_uid_by_nickname(nickname)
        if not uid:
            print(f"⚠️ Не удалось найти uid для '{nickname}' — отыгрыши не зачтены в Firebase")
            continue

        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(EXECUTOR, _apply_gamestats_increment_sync, uid, ko_delta, ks_delta, soldier_delta)
        except Exception as e:
            print(f"❌ Ошибка обновления gameStats для {nickname} ({uid}): {e}")
            continue

        succeeded[nickname] = new_c

        message = build_gamestats_notification_message(max(ko_delta, 0), max(ks_delta, 0), max(soldier_delta, 0))
        if message:
            await create_gamestats_notification(uid, message)
            member_for_dm = await find_member_by_nickname(nickname)
            await try_dm_member(member_for_dm, es("🏆 ") + message, context="зачтённый отыгрыш")

    return succeeded

def _is_active_entry(entry, now_ms):
    return entry.get('expiresAtMs', 0) > now_ms


def _disc_reason_tier(number: int, tier1: str, tier2: str, tier3_plus: str) -> str:
    """Общая 3-уровневая эскалация формулировки: #1 (первый раз), #2
    (повторно), #3+ (систематическое игнорирование). number считается
    ОТДЕЛЬНО для каждого источника нарушения (см. _apply_disciplinary_action_sync),
    поэтому несвязанные друг с другом нарушения не влияют на формулировку."""
    if number <= 1:
        return tier1
    if number == 2:
        return tier2
    return tier3_plus


def _disc_action_word_and_verb(action: str):
    """('замечание', 'вынесено') или ('выговор', 'вынесен') — с ПРАВИЛЬНЫМ
    грамматическим согласованием ('вынесено замечание' — средний род, но
    'вынесен выговор' — мужской род; раньше использовалась одна форма
    'вынесено' для обоих случаев, что грамматически неверно)."""
    if action == 'warning':
        return "замечание", "вынесено"
    return "выговор", "вынесен"


def _build_inactivity_reason(action_type: str, display_number: int, tier_count: int) -> str:
    """display_number — ГЛОБАЛЬНЫЙ порядковый номер (с учётом АБСОЛЮТНО
    всех действующих записей этого типа, независимо от причины и от того,
    кто их выдал — бот или сайт) — именно он показывается в тексте как '#N'.

    tier_count — количество ДЕЙСТВУЮЩИХ записей ЭТОГО ЖЕ ТИПА и ИМЕННО
    ЭТОЙ причины ('auto_inactivity') — используется ТОЛЬКО для выбора
    формулировки (первый раз / повторно / систематическое игнорирование),
    сам по себе нигде не отображается."""
    tier1 = (f"Неактивность. {action_type} #{display_number}. Боец не отметился на мероприятии с обязательной "
             "записью и не находился в отпуске. Нарушение п. 9 Устава")
    tier2 = (f"Неактивность. {action_type} #{display_number}. Боец повторно не отметился на мероприятии с "
             "обязательной записью для всех бойцов и не находился в отпуске. Нарушение п. 9 Устава")
    tier3 = (f"Неактивность. {action_type} #{display_number}. Боец игнорирует неоднократные замечания о "
             "необходимости отметок на мероприятия с обязательной записью и не находится в отпуске. "
             "Нарушение п. 9 Устава")
    return _disc_reason_tier(tier_count, tier1, tier2, tier3)


def _build_false_acceptance_reason(action_type: str, display_number: int, tier_count: int) -> str:
    """Та же логика display_number/tier_count, что и в _build_inactivity_reason —
    см. её docstring. Источник: боец отметился 'Приду' на мероприятии, но не
    явился и не предупредил командование."""
    tier1 = (f"Неявка при запланированной явке. {action_type} #{display_number}. Боец не явился на мероприятие, "
             "хотя поставил отметку, что придёт, и не предупредил командование. Нарушение п. 9.2 и 9.4 Устава")
    tier2 = (f"Неявка при запланированной явке. {action_type} #{display_number}. Боец повторно не явился на "
             "мероприятие, хотя поставил отметку, что придёт, и не предупредил командование. "
             "Нарушение п. 9.2 и 9.4 Устава")
    tier3 = (f"Неявка при запланированной явке. {action_type} #{display_number}. Боец игнорирует неоднократные "
             "замечания о необходимости предупреждать командование о невозможности явиться на мероприятие, "
             "хотя ставит отметки, что придёт. Нарушение п. 9.2 и 9.4 Устава")
    return _disc_reason_tier(tier_count, tier1, tier2, tier3)


def _build_ignoring_command_reason(action_type: str, display_number: int, tier_count: int = None) -> str:
    """display_number — глобальный номер (см. docstring _build_inactivity_reason).
    tier_count не используется — текст этого источника не эскалируется по
    формулировке; параметр принимается только для единообразия сигнатуры
    reason_builder со всеми остальными построителями."""
    return (f"Игнорирование командования. {action_type} #{display_number}. Боец игнорировал неоднократные "
            "указания исправить проблемы с регистрацией и не находился в отпуске. Нарушение п. 1 и 3 Устава")

def _build_disc_entry(entry_type: str, reason: str, duration: timedelta, now_ms: int, source: str = 'auto_inactivity') -> dict:
    return {
        'id': f"{now_ms}-{uuid.uuid4().hex[:6]}",
        'type': entry_type,
        'reason': reason,
        'scope': GAMESTATS_GAME_NAME,
        'issuedAtMs': now_ms,
        'expiresAtMs': now_ms + int(duration.total_seconds() * 1000),
        'source': source,
    }


def _apply_disciplinary_action_sync(uid, source='auto_inactivity', reason_builder=None):
    """Транзакционно выносит замечание ИЛИ выговор (в зависимости от того,
    что ещё не исчерпано из ГЛОБАЛЬНОГО максимума 3/3 — считается по ВСЕМ
    действующим записям, любого источника). Нумерация #1/#2/#3+ в тексте
    причины — ОТДЕЛЬНЫЙ счётчик, считающий ТОЛЬКО действующие записи
    ИМЕННО ЭТОГО источника (source), причём ОБЩИЙ между замечаниями и
    выговорами этого источника — иначе номер сбрасывался бы при переходе
    от замечания к выговору за один и тот же повторяющийся проступок.
    Используемые сейчас источники: 'auto_inactivity' (не отметился на
    мероприятии) и 'false_acceptance' (отметился 'Приду', но не пришёл) —
    независимы друг от друга, не влияют на нумерацию друг друга.
    При достижении 3 действующих выговоров (любого происхождения) —
    переводит в 'Отставка'/'Дезертир' и в profiles, и в rosterPublic."""
    reason_builder = reason_builder or _build_inactivity_reason
    profile_ref = fs_db.collection('profiles').document(uid)
    roster_ref = fs_db.collection('rosterPublic').document(uid)
    transaction = fs_db.transaction()

    @firestore.transactional
    def _txn(transaction):
        snap = profile_ref.get(transaction=transaction)
        if not snap.exists:
            return {'action': None, 'status': 'profile_not_found'}
        data = snap.to_dict() or {}
        game_da = data.get('gameDisciplinaryActions', {}) or {}
        actions = list(game_da.get(GAMESTATS_GAME_NAME, []) or [])
        now_ms = int(datetime.now(MSK).timestamp() * 1000)

        def active(a, t):
            return _is_active_entry(a, now_ms) and a.get('type') == t

        active_warnings = [a for a in actions if active(a, 'Замечание')]
        active_reprimands = [a for a in actions if active(a, 'Выговор')]

        result = {'action': None, 'expelled': False}

        # ГЛАВНОЕ ПРАВИЛО: "Может быть вынесено не более 3 [замечаний],
        # далее — только выговоры" + "Может быть вынесено не более 3
        # [выговоров], далее — только исключение". Свободные слоты
        # ЗАМЕЧАНИЙ заполняются В ПЕРВУЮ ОЧЕРЕДЬ, даже если у бойца уже
        # есть выговоры, выданные В ОБХОД замечаний вручную (например,
        # 0 активных замечаний + 2 активных выговора — следующее
        # автоматическое взыскание ВСЁ РАВНО будет замечанием, а не
        # третьим выговором).
        if len(active_warnings) < MAX_ACTIVE_WARNINGS:
            # display_number — ГЛОБАЛЬНЫЙ номер, независимо от причины и от
            # того, кем выдано (ботом или вручную на сайте). Именно он
            # показывается бойцу как "#N".
            display_number = len(active_warnings) + 1
            # tier_count — только для выбора формулировки (см. docstring
            # построителей текста), считает ТОЛЬКО записи ЭТОЙ ЖЕ причины.
            tier_count = len([a for a in active_warnings if a.get('source') == source]) + 1
            reason = reason_builder('Замечание', display_number, tier_count)
            actions.append(_build_disc_entry('Замечание', reason, WARNING_DURATION, now_ms, source))
            result['action'] = 'warning'
            result['reason'] = reason
        elif len(active_reprimands) < MAX_ACTIVE_REPRIMANDS:
            display_number = len(active_reprimands) + 1
            tier_count = len([a for a in active_reprimands if a.get('source') == source]) + 1
            reason = reason_builder('Выговор', display_number, tier_count)
            actions.append(_build_disc_entry('Выговор', reason, REPRIMAND_DURATION, now_ms, source))
            result['action'] = 'reprimand'
            result['reason'] = reason
        # иначе: оба типа уже заполнены (по 3) — ничего не добавляем, но
        # ниже всё равно проверяем порог исключения (например, если 3
        # выговора набрались ранее вручную, без участия бота, — бот всё
        # равно корректно переведёт в "Отставка" при следующем обращении).

        current_composition = ((data.get('gameRoles') or {}).get(GAMESTATS_GAME_NAME) or {}).get('composition', '')
        final_active_reprimands = [a for a in actions if active(a, 'Выговор')]
        should_expel = len(final_active_reprimands) >= MAX_ACTIVE_REPRIMANDS and current_composition != 'Отставка'

        updates = {f'gameDisciplinaryActions.{GAMESTATS_GAME_NAME}': actions}
        roster_updates = {'gameDisciplinaryActions': {GAMESTATS_GAME_NAME: actions}}

        if should_expel:
            updates[f'gameRoles.{GAMESTATS_GAME_NAME}.composition'] = 'Отставка'
            updates[f'gameRoles.{GAMESTATS_GAME_NAME}.position'] = 'Дезертир'
            roster_updates['gameRoles'] = {
                GAMESTATS_GAME_NAME: {'composition': 'Отставка', 'position': 'Дезертир'}
            }
            result['expelled'] = True

        result['status'] = 'success'
        transaction.update(profile_ref, updates)
        transaction.set(roster_ref, roster_updates, merge=True)
        return result

    return _txn(transaction)


async def apply_inactivity_discipline(uid):
    """Возвращает dict с ключом 'status':
      'success'           — взыскание реально применено (или явно не
                             требовалось при уже существующем max) —
                             ВСЕГДА безопасно помечать бойца как обработанного.
      'profile_not_found' — постоянная причина, профиля не существует —
                             тоже безопасно помечать (retry не поможет).
      'retryable_error'   — ВРЕМЕННЫЙ сбой (сеть/Firestore) — боец НЕ должен
                             помечаться обработанным, чтобы recovery-задача
                             попыталась снова позже."""
    if not fs_db:
        return {'action': None, 'status': 'retryable_error'}
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            EXECUTOR, _apply_disciplinary_action_sync, uid, 'auto_inactivity', _build_inactivity_reason
        )
        if 'status' not in result:
            result['status'] = 'success'
        return result
    except Exception as e:
        print(f"❌ Ошибка применения дисциплинарного взыскания (uid={uid}): {e}")
        return {'action': None, 'status': 'retryable_error'}


async def apply_false_acceptance_discipline(uid):
    """То же самое, но для источника 'false_acceptance' — боец отметился
    'Приду', но не пришёл и не предупредил командование (см. п.3, финальный
    шаг мастера явки: FalseAcceptanceSelectView)."""
    if not fs_db:
        return {'action': None, 'status': 'retryable_error'}
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            EXECUTOR, _apply_disciplinary_action_sync, uid, 'false_acceptance', _build_false_acceptance_reason
        )
        if 'status' not in result:
            result['status'] = 'success'
        return result
    except Exception as e:
        print(f"❌ Ошибка применения дисциплинарного взыскания за ложную отметку (uid={uid}): {e}")
        return {'action': None, 'status': 'retryable_error'}

async def apply_ignoring_command_discipline(uid):
    """То же самое, но для источника 'ignoring_command' — боец (уже
    зарегистрированный на сайте) игнорирует неоднократные указания
    исправить проблемы регистрации (кнопка 'Подтвердить неоднократное
    нарушение' на еженедельной проверке)."""
    if not fs_db:
        return {'action': None, 'status': 'retryable_error'}
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            EXECUTOR, _apply_disciplinary_action_sync, uid, 'ignoring_command', _build_ignoring_command_reason
        )
        if 'status' not in result:
            result['status'] = 'success'
        return result
    except Exception as e:
        print(f"❌ Ошибка применения дисциплинарного взыскания за игнорирование командования (uid={uid}): {e}")
        return {'action': None, 'status': 'retryable_error'}


async def announce_and_apply_expulsion_effects(member, nickname, thread, context_label: str):
    """Общая часть логики при достижении 3 действующих выговоров (любого
    источника): снимает управляемые роли Discord и уведомляет бойца в
    ветке. context_label — уточнение причины в тексте ('за неактивность',
    'за ложные отметки о явке' и т.д.). Используется и после взыскания за
    неактивность, и после взыскания за ложную отметку явки."""
    if member:
        guild = member.guild
        roles_to_check = [guild.get_role(ROLE_IDS[key]) for key in EXPULSION_ROLE_KEYS]
        present_roles = [r for r in roles_to_check if r and r in member.roles]
        if present_roles:
            try:
                await member.remove_roles(*present_roles, reason=f"3 действующих выговора {context_label}")
            except Exception as e:
                print(f"⚠️ Не удалось снять роли у {nickname}: {e}")
    if thread:
        mention = member.mention if member else f"**{nickname}**"
        try:
            await thread.send(
                f"{mention}\n\n" +
                es(f"🚫 Вы достигли 3 действующих выговоров {context_label}. Статус на сайте изменён на "
                   "'Отставка', соответствующие роли на сервере сняты. Если хотите вернуться в клан — "
                   "обратитесь к командованию.")
            )
        except Exception:
            pass

async def strip_roles_for_unregistered_exclusion(member, nickname, thread):
    """Discord-only исключение: боец ещё НЕ зарегистрирован на сайте
    (профиля в Firebase физически не существует), поэтому composition/
    position НИГДЕ не меняются — снимаются ТОЛЬКО роли Discord. Как только
    боец зарегистрируется, все накопленные (ещё не истёкшие) взыскания
    будут перенесены на сайт автоматически, см. apply_pending_discipline_on_registration."""
    if member:
        guild = member.guild
        roles_to_check = [guild.get_role(ROLE_IDS[key]) for key in EXPULSION_ROLE_KEYS]
        present_roles = [r for r in roles_to_check if r and r in member.roles]
        if present_roles:
            try:
                await member.remove_roles(
                    *present_roles,
                    reason="3 действующих выговора за игнорирование командования (боец не зарегистрирован на сайте)"
                )
            except Exception as e:
                print(f"⚠️ Не удалось снять роли у {nickname}: {e}")
    if thread:
        mention = member.mention if member else f"**{nickname}**"
        try:
            await thread.send(
                f"{mention}\n\n" +
                es("🚫 Вы достигли 3 действующих выговоров за игнорирование командования. Поскольку вы ещё не "
                   "зарегистрированы на сайте клана, соответствующие роли на сервере сняты (статус на сайте не "
                   "менялся — профиля пока не существует). Все накопленные взыскания будут перенесены на сайт "
                   "автоматически сразу после регистрации. Если хотите вернуться в клан — обратитесь к командованию.")
            )
        except Exception:
            pass


def _active_pending_violations(entry: dict, now_ms: int) -> list:
    return [v for v in entry.get('violations', []) if v.get('expiresAtMs', 0) > now_ms]


async def apply_pending_ignoring_command_violation(discord_user_id: int, nickname: str) -> dict:
    """Discord-only накопление взыскания 'ignoring_command' для бойца, ещё
    НЕ зарегистрированного на сайте (get_uid_by_nickname не находит uid).
    Хранится в PENDING_DISCIPLINE_FILE до момента регистрации, после чего
    переносится на сайт целиком (см. apply_pending_discipline_on_registration).

    Возвращает {'action_word': 'замечание'/'выговор'/None, 'expelled': bool}."""
    now_ms = int(datetime.now(MSK).timestamp() * 1000)
    result = {'action_word': None, 'expelled': False}
    should_strip = False

    async with _pending_discipline_lock:
        state = load_json(PENDING_DISCIPLINE_FILE, {})
        key = str(discord_user_id)
        entry = state.get(key) or {'nickname': nickname, 'violations': [], 'roles_stripped': False}
        entry['nickname'] = nickname  # на случай смены ника с прошлого раза

        active = _active_pending_violations(entry, now_ms)
        active_warnings = [v for v in active if v['type'] == 'Замечание']
        active_reprimands = [v for v in active if v['type'] == 'Выговор']

        if len(active_warnings) < MAX_ACTIVE_WARNINGS:
            action_type, duration = 'Замечание', WARNING_DURATION
            display_number = len(active_warnings) + 1  # глобальный номер ПО ТИПУ, не смешанный с выговорами
        elif len(active_reprimands) < MAX_ACTIVE_REPRIMANDS:
            action_type, duration = 'Выговор', REPRIMAND_DURATION
            display_number = len(active_reprimands) + 1
        else:
            action_type, duration, display_number = None, None, None

        if action_type:
            reason = _build_ignoring_command_reason(action_type, display_number)
            entry['violations'].append({
                'type': action_type,
                'number': number,
                'issuedAtMs': now_ms,
                'expiresAtMs': now_ms + int(duration.total_seconds() * 1000),
                'reason': reason,
            })
            result['action_word'] = 'замечание' if action_type == 'Замечание' else 'выговор'

        active_after = _active_pending_violations(entry, now_ms)
        warnings_after = [v for v in active_after if v['type'] == 'Замечание']
        reprimands_after = [v for v in active_after if v['type'] == 'Выговор']
        should_strip = (
            len(warnings_after) >= MAX_ACTIVE_WARNINGS
            and len(reprimands_after) >= MAX_ACTIVE_REPRIMANDS
            and not entry.get('roles_stripped')
        )
        if should_strip:
            entry['roles_stripped'] = True

        state[key] = entry
        save_json(PENDING_DISCIPLINE_FILE, state)

    if should_strip:
        member = await find_member_by_nickname(nickname)
        thread = None
        try:
            thread = await client.fetch_channel(THREAD_ID)
        except Exception:
            pass
        await strip_roles_for_unregistered_exclusion(member, nickname, thread)
        result['expelled'] = True

    return result


def _apply_backdated_disciplinary_records_sync(uid: str, records: list):
    """Переносит ранее накопленные (в discord-only режиме) записи взысканий
    на сайт — С СОХРАНЕНИЕМ исходных дат вынесения/истечения (а не 'сейчас'),
    чтобы срок действия отсчитывался от РЕАЛЬНОГО момента нарушения. Если
    итоговое количество действующих выговоров достигает 3 — переводит
    в 'Отставка'/'Дезертир' (та же логика, что и в _apply_disciplinary_action_sync)."""
    profile_ref = fs_db.collection('profiles').document(uid)
    roster_ref = fs_db.collection('rosterPublic').document(uid)
    transaction = fs_db.transaction()

    @firestore.transactional
    def _txn(transaction):
        snap = profile_ref.get(transaction=transaction)
        if not snap.exists:
            return
        data = snap.to_dict() or {}
        game_da = data.get('gameDisciplinaryActions', {}) or {}
        actions = list(game_da.get(GAMESTATS_GAME_NAME, []) or [])

        for rec in records:
            actions.append({
                'id': f"{rec['issuedAtMs']}-{uuid.uuid4().hex[:6]}",
                'type': rec['type'],
                'reason': rec['reason'],
                'scope': GAMESTATS_GAME_NAME,
                'issuedAtMs': rec['issuedAtMs'],
                'expiresAtMs': rec['expiresAtMs'],
                'source': 'ignoring_command',
            })

        now_ms = int(datetime.now(MSK).timestamp() * 1000)

        def active(a, t):
            return a.get('expiresAtMs', 0) > now_ms and a.get('type') == t

        current_composition = ((data.get('gameRoles') or {}).get(GAMESTATS_GAME_NAME) or {}).get('composition', '')
        final_active_reprimands = [a for a in actions if active(a, 'Выговор')]
        should_expel = len(final_active_reprimands) >= MAX_ACTIVE_REPRIMANDS and current_composition != 'Отставка'

        updates = {f'gameDisciplinaryActions.{GAMESTATS_GAME_NAME}': actions}
        roster_updates = {'gameDisciplinaryActions': {GAMESTATS_GAME_NAME: actions}}
        if should_expel:
            updates[f'gameRoles.{GAMESTATS_GAME_NAME}.composition'] = 'Отставка'
            updates[f'gameRoles.{GAMESTATS_GAME_NAME}.position'] = 'Дезертир'
            roster_updates['gameRoles'] = {GAMESTATS_GAME_NAME: {'composition': 'Отставка', 'position': 'Дезертир'}}

        transaction.update(profile_ref, updates)
        transaction.set(roster_ref, roster_updates, merge=True)

    _txn(transaction)


async def apply_pending_discipline_on_registration(uid: str, member):
    """Вызывается при обнаружении/изменении профиля (см. sync_arma_member_state).
    Если для этого Discord-участника накоплены discord-only взыскания
    'ignoring_command' — переносит их на сайт одним пакетом, ПРОПУСКАЯ уже
    истёкшие (если 1/3-месячный срок действия уже прошёл — такое взыскание
    выдавать не нужно). Идемпотентно: очередь потребляется (pop) сразу же,
    повторный вызов для того же uid не найдёт уже ничего."""
    if not member:
        return
    async with _pending_discipline_lock:
        state = load_json(PENDING_DISCIPLINE_FILE, {})
        key = str(member.id)
        entry = state.get(key)
        if not entry or not entry.get('violations'):
            return
        violations = entry['violations']
        state.pop(key, None)
        save_json(PENDING_DISCIPLINE_FILE, state)

    now_ms = int(datetime.now(MSK).timestamp() * 1000)
    still_valid = [v for v in violations if v.get('expiresAtMs', 0) > now_ms]
    if not still_valid:
        return

    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(EXECUTOR, _apply_backdated_disciplinary_records_sync, uid, still_valid)
        print(f"✅ Перенесено {len(still_valid)} отложенных (discord-only) взысканий 'ignoring_command' "
              f"на сайт для uid={uid} после регистрации")
    except Exception as e:
        print(f"❌ Не удалось перенести отложенные взыскания на сайт для uid={uid}: {e}")


async def apply_false_acceptance_punishments(wizard, thread):
    """Выносит дисциплинарные взыскания бойцам, отмеченным на финальном шаге
    мастера явки как 'поставил Приду, но не пришёл и не предупредил'."""
    any_expelled = False
    event = load_json(EVENTS_FILE, {}).get(wizard.event_id, {})
    for nickname in (wizard.false_acceptance_punish or []):
        member = await find_member_by_nickname(nickname)
        if not member_has_event_required_role(member, event):
            print(f"ℹ️ Взыскание за ложную отметку для '{nickname}' пропущено: нет обязательной роли мероприятия.")
            continue
        uid = await get_uid_by_nickname(nickname)
        if not uid:
            print(f"⚠️ Не удалось найти uid для '{nickname}' — взыскание за ложную отметку не вынесено")
            continue

        result = await apply_false_acceptance_discipline(uid)
        status = result.get('status') if result else 'retryable_error'
        if status == 'retryable_error':
            print(f"⚠️ Временный сбой при вынесении взыскания за ложную отметку '{nickname}'.")
            continue
        if not result or not result.get('action'):
            continue

        member = await find_member_by_nickname(nickname)
        mention = member.mention if member else f"**{nickname}**"
        action_word, verb = _disc_action_word_and_verb(result['action'])

        if thread:
            text = (
                f"{mention}\n\n" +
                es(f"⚠️ Вам {verb} {action_word} за ложную отметку о явке:\n\n") +
                f"> {result['reason']}\n\n" +
                "Пожалуйста, предупреждайте командование заранее, если не сможете явиться на мероприятие, "
                "если заранее указывали «Приду». Подробности — в вашем личном деле на сайте клана."
            )
            try:
                await thread.send(text)
            except Exception as e:
                print(f"⚠️ Не удалось отправить уведомление о взыскании за ложную отметку для {nickname}: {e}")

        if result.get('expelled'):
            any_expelled = True
            await announce_and_apply_expulsion_effects(member, nickname, thread, "за ложные отметки о явке")

        await asyncio.sleep(1)

    if any_expelled:
        invalidate_clan_members_cache()
        await refresh_all_active_event_embeds()

async def _mark_discipline_processed(event_id: str):
    """Единая точка для пометки event['discipline_processed'] = True —
    всегда под локом, с перечитыванием актуального снимка, а не
    сохранением устаревшего 'events' целиком. Используется во всех трёх
    ранних выходах process_inactivity_discipline_for_event, где раньше
    были отдельные небезопасные save_json(EVENTS_FILE, events) без лока."""
    async with _events_write_lock:
        events = load_json(EVENTS_FILE, {})
        target = events.get(event_id)
        if target is not None:
            target['discipline_processed'] = True
            save_json(EVENTS_FILE, events)

async def process_inactivity_discipline_for_event(event_id):
    """Выносит замечания/выговоры за неактивность всем, кто не отметился на
    ОБЯЗАТЕЛЬНОМ мероприятии (и не был в отпуске), начиная с DISCIPLINE_CUTOFF.

    Идемпотентность: 'discipline_processed=True' ставится ТОЛЬКО после того,
    как обработка ВСЕХ неотметившихся действительно завершилась (а не до
    цикла, как было раньше) — иначе падение бота посередине цикла навсегда
    'хоронило' необработанных бойцов. Каждый уже обработанный боец
    фиксируется в event['discipline_applied'], поэтому повторный вызов
    (например, из recovery-задачи после сбоя) безопасно пропускает тех,
    кому взыскание уже вынесено, и не выносит его дважды."""
    events = load_json(EVENTS_FILE, {})
    event = events.get(event_id)
    if not event or event.get('discipline_processed'):
        return

    if not event.get('mandatory', True):
        await _mark_discipline_processed(event_id)
        return

    event_start_dt = datetime.fromtimestamp(event['start_time'], MSK)
    if event_start_dt < DISCIPLINE_CUTOFF:
        await _mark_discipline_processed(event_id)
        return

    # Взыскание выносится за отсутствие НА МЕРОПРИЯТИИ — значит и отпуска
    # надо проверять на дату мероприятия, а не на момент запуска обработки.
    # Иначе сценарий: мероприятие прошло, пока боец был в отпуске; отпуск
    # закончился; бот перезапустился, recover_incomplete_discipline
    # доработала событие уже «сегодняшней» датой — и боец получил взыскание
    # за мероприятие, на котором отсутствовал законно.
    active_members = await get_active_members(
        event_start_dt, registered_before=event_start_dt, event=event
    )

    accepted = set(event.get('accepted', {}).keys())
    declined = set(event.get('declined', {}).keys())
    unmarked = [m for m in active_members if m not in accepted and m not in declined]

    already_applied = set(event.get('discipline_applied', {}).keys())
    to_process = [m for m in unmarked if m not in already_applied]

    if not to_process:
        await _mark_discipline_processed(event_id)
        return

    thread = await get_or_create_thread(event, event_id, event['title'])
    any_expelled = False

    for nickname in to_process:
        uid = await get_uid_by_nickname(nickname)
        if not uid:
            # Позывной не резолвится в uid — это может быть временной
            # ситуацией (callsign ещё не проиндексирован в Firebase),
            # поэтому НЕ помечаем — recover_incomplete_discipline попробует
            # снова через 15 минут.
            continue

        result = await apply_inactivity_discipline(uid)
        status = result.get('status') if result else 'retryable_error'

        if status == 'retryable_error':
            # Временный сбой (сеть/Firestore) — НЕ помечаем обработанным,
            # чтобы recovery-задача повторила попытку позже. Раньше боец
            # помечался в любом случае, из-за чего транзиентная ошибка
            # безвозвратно "прощала" взыскание.
            print(f"⚠️ Временный сбой при вынесении взыскания '{nickname}' — попытка будет повторена позже.")
            continue

        # status == 'success' или 'profile_not_found' — оба случая означают,
        # что дальнейшие попытки либо не нужны, либо бессмысленны, поэтому
        # помечаем бойца обработанным.
        events_now = load_json(EVENTS_FILE, {})
        fresh_event = events_now.get(event_id)
        if fresh_event is not None:
            fresh_event.setdefault('discipline_applied', {})[nickname] = True
            save_json(EVENTS_FILE, events_now)

        if not result or not result.get('action'):
            continue

        member = await find_member_by_nickname(nickname)
        mention = member.mention if member else f"**{nickname}**"
        action_word, verb = _disc_action_word_and_verb(result['action'])

        if thread:
            text = (
                f"{mention}\n\n" +
                es(f"⚠️ Вам {verb} {action_word} за неактивность:\n\n") +
                f"> {result['reason']}\n\n" +
                "Пожалуйста, не забывайте отмечаться на мероприятиях с обязательной записью, если вы не находитесь "
                "в отпуске. Подробности — в вашем личном деле на сайте клана."
            )
            try:
                await thread.send(text)
            except Exception as e:
                print(f"⚠️ Не удалось отправить уведомление о взыскании для {nickname}: {e}")

        if result.get('expelled'):
            any_expelled = True
            await announce_and_apply_expulsion_effects(member, nickname, thread, "за неактивность")

        await asyncio.sleep(1)

    # Проверяем, действительно ли ВСЕ неотметившиеся оказались обработаны
    # (учитывая, что часть могла быть пропущена из-за retryable_error выше) —
    # ставим 'discipline_processed' только если очередь пуста. Иначе
    # recover_incomplete_discipline (каждые 15 минут) не увидит смысла
    # повторить попытку для оставшихся, так как флаг уже сказал бы "готово".
    async with _events_write_lock:
        events_final = load_json(EVENTS_FILE, {})
        fresh_event_final = events_final.get(event_id)
        if fresh_event_final is not None:
            applied_now = set(fresh_event_final.get('discipline_applied', {}).keys())
            still_unprocessed = [m for m in to_process if m not in applied_now]
            if not still_unprocessed:
                fresh_event_final['discipline_processed'] = True
                save_json(EVENTS_FILE, events_final)
            else:
                print(f"ℹ️ Дисциплина для мероприятия {event_id}: {len(still_unprocessed)} боец(цов) "
                      f"не обработаны из-за временных сбоев, будут повторены recovery-задачей.")

    if any_expelled:
        invalidate_clan_members_cache()
        await refresh_all_active_event_embeds()


async def recover_incomplete_discipline():
    """Защитная периодическая задача: находит завершённые обязательные
    мероприятия (начиная с DISCIPLINE_CUTOFF), для которых обработка
    дисциплины не была доведена до конца (например, бот упал посередине
    process_inactivity_discipline_for_event), и повторно запускает обработку —
    уже обработанные бойцы будут пропущены благодаря event['discipline_applied']."""
    events = read_json(EVENTS_FILE, {})
    for event_id, event in events.items():
        if event.get('status') != 'completed':
            continue
        if event.get('discipline_processed'):
            continue
        await process_inactivity_discipline_for_event(event_id)



def _cleanup_expired_disciplinary_actions_sync():
    """Убирает ИСТЁКШИЕ записи (любого происхождения) из gameDisciplinaryActions
    в profiles и rosterPublic. НИКОГДА не трогает composition/position/роли —
    исключение необратимо без ручного вмешательства администрации."""
    now_ms = int(datetime.now(MSK).timestamp() * 1000)
    docs = fs_db.collection('profiles').stream()
    cleaned = 0
    errors = 0
    for doc in docs:
        data = doc.to_dict() or {}
        game_da = (data.get('gameDisciplinaryActions') or {}).get(GAMESTATS_GAME_NAME, [])
        if not game_da:
            continue
        filtered = [a for a in game_da if a.get('expiresAtMs', 0) > now_ms]
        if len(filtered) != len(game_da):
            uid = doc.id
            update_payload = {f'gameDisciplinaryActions.{GAMESTATS_GAME_NAME}': filtered}
            # Для set(merge=True) — только вложенный словарь (см. коммент выше).
            roster_payload = {'gameDisciplinaryActions': {GAMESTATS_GAME_NAME: filtered}}
            try:
                fs_db.collection('profiles').document(uid).update(update_payload)
                # set(merge=True) вместо update(): если документа в rosterPublic
                # нет (например, боец ещё не синхронизирован туда), update()
                # бросил бы NotFound и ОБРЫВАЛ БЫ ВЕСЬ ЦИКЛ ПО КОЛЛЕКЦИИ —
                # то есть один "плохой" боец останавливал очистку для ВСЕХ
                # остальных на все следующие 6 часов, пока цикл не дойдёт
                # до этого же документа снова.
                fs_db.collection('rosterPublic').document(uid).set(roster_payload, merge=True)
                cleaned += 1
            except Exception as e:
                # Изолируем ошибку одного документа — остальные бойцы должны
                # быть очищены независимо от того, что случилось с этим.
                print(f"⚠️ Не удалось очистить просроченные взыскания для uid={uid}: {e}")
                errors += 1
    if errors:
        print(f"⚠️ Очистка взысканий завершена с ошибками: {errors} документ(ов) пропущено.")
    return cleaned


async def cleanup_expired_disciplinary_actions():
    if not fs_db:
        return
    loop = asyncio.get_event_loop()
    try:
        cleaned = await loop.run_in_executor(EXECUTOR, _cleanup_expired_disciplinary_actions_sync)
        if cleaned:
            print(f"🧹 Удалено просроченных замечаний/выговоров у {cleaned} бойцов")
    except Exception as e:
        print(f"❌ Ошибка очистки просроченных взысканий: {e}")


# ============== МАСТЕР УЧЁТА ЯВКИ (с командирами отделений) ==============

def build_attendance_report_text(record: dict) -> str:
    """Единая точка генерации текста отчёта о явке — используется и при
    первом создании отчёта, и при повторной синхронизации оформления."""
    title = record.get('title', '')
    report_text = es(f"🏆 **Отчёт о явке: {title}**\n\n")
    report_text += es(f"📋 Составил: **{record.get('reported_by', '?')}**\n\n")

    def _format_commanders(commanders_list):
        return "\n".join(commanders_list) if commanders_list else es("*Не назначен*")

    num_games = record.get('num_games', 0)
    if num_games == 0:
        players = record.get('overall_players', [])
        commanders = _normalize_commanders_field(record, 'overall_commander', 'overall_commanders')
        side_commander = record.get('overall_side_commander')

        report_text += es(f"👥 **Явились на мероприятие ({len(players)}):**\n")
        report_text += "\n".join(players) if players else es("*Никто не явился*")
        report_text += "\n\n" + es("🪖 **Командир(ы) отделения:**\n") + _format_commanders(commanders)
        report_text += "\n\n" + es("🎖️ **Командир стороны:**\n")
        report_text += side_commander if side_commander else es("*Не назначен*")
    else:
        games = record.get('games', {}) or {}
        for i in range(num_games):
            g = games.get(str(i + 1), {})
            players = g.get('players', [])
            commanders = _normalize_commanders_field(g, 'commander', 'commanders')
            side_commander = g.get('side_commander')

            report_text += es(f"🎮 **Игра {i+1}**\n\n")
            report_text += es(f"👥 Явились ({len(players)}):\n")
            report_text += "\n".join(players) if players else es("*Никто не явился*")
            report_text += "\n\n" + es(f"🪖 Командир(ы) отделения:\n") + _format_commanders(commanders)
            report_text += "\n\n" + es(f"🎖️ Командир стороны:\n")
            report_text += side_commander if side_commander else es("*Не назначен*")
            if i < num_games - 1:
                report_text += "\n\n"
    return report_text

async def rename_thread_if_needed(thread, desired_name: str):
    """Переименовывает ветку ТОЛЬКО если имя реально отличается от текущего.
    Discord жёстко лимитирует переименование ветки — не более 2 раз за
    10 минут; без этой проверки повторные вызовы desired_thread_name()
    с уже актуальным именем впустую расходовали этот лимит и рисковали
    надолго заблокировать bucket для соседних операций с той же веткой."""
    if not thread:
        return
    if thread.name == desired_name:
        return
    try:
        await thread.edit(name=desired_name)
    except Exception as e:
        print(f"⚠️ Не удалось переименовать ветку {thread.id}: {e}")

async def lock_and_archive_thread(thread):
    """Закрывает и блокирует ветку обсуждения (locked+archived)."""
    if not thread:
        return
    try:
        await thread.edit(locked=True, archived=True)
    except Exception as e:
        print(f"⚠️ Не удалось закрыть/заблокировать ветку {thread.id}: {e}")


async def unlock_and_unarchive_thread(thread):
    """Открывает ветку перед публикацией сообщения, если она была
    заблокирована/заархивирована ранее (например, отчёт о явке подаётся
    повторно уже после автоматического завершения мероприятия)."""
    if not thread:
        return
    try:
        if getattr(thread, 'locked', False) or getattr(thread, 'archived', False):
            await thread.edit(locked=False, archived=False)
    except Exception as e:
        print(f"⚠️ Не удалось открыть ветку {thread.id}: {e}")


def record_thread_message(event: dict, message_id: int, kind: str, mention_block: str = "", extra: dict = None):
    """Регистрирует сообщение, отправленное ботом в ветку мероприятия, чтобы
    функция синхронизации могла впоследствии найти и переформатировать его."""
    event.setdefault('thread_messages', [])
    event['thread_messages'].append({
        'id': message_id, 'kind': kind,
        'mention_block': mention_block, 'extra': extra or {}
    })


# --- Единые шаблоны сообщений (используются и при отправке, и при синхронизации) ---

def render_announcement_message(mention_block: str) -> str:
    return f"{mention_block}\n\n" + es("📢 Бойцы, запланировано мероприятие! Ждем ваших отметок!")

def render_completion_message(event: dict) -> str:
    return es(f"🏁 Мероприятие «{clean_event_title(event['title'])}» автоматически помечено как завершённое.")

def render_early_completion_message(event: dict) -> str:
    return es(f"🏁 Мероприятие «{clean_event_title(event['title'])}» завершено досрочно после публикации отчёта о явке.")

def render_cancel_message(event: dict, by_user) -> str:
    if by_user is None:
        suffix = (" (кроме ответственного за мероприятие)"
                  if event.get('created_by_discord_id') is not None else "")
        return es(f"🚫 Мероприятие «{clean_event_title(event['title'])}» автоматически отменено: "
                  f"к моменту начала никто{suffix} не отметился, что придёт.")
    return es(f"🚫 Мероприятие «{clean_event_title(event['title'])}» отменено командованием ({by_user}).")

def render_reactivate_message(event: dict) -> str:
    return es(f"🔄 Мероприятие «{clean_event_title(event['title'])}» снова активно.")

# Правила подачи списка — ТОЛЬКО для echo / asvdv / tt. У остальных мероприятий
# списка нет и напоминаний за 2 суток / 1 сутки тоже нет.
#   offset_days / hour / minute — когда подаётся список (смещение от даты игры, время МСК)
#   first_hours / second_hours  — за сколько часов до начала игры идут рассылки 1 и 2
LIST_SUBMISSION_RULES = {
    'echo':  {'offset_days': 0,  'hour': 10, 'minute': 0, 'first_hours': 48, 'second_hours': 24},
    'asvdv': {'offset_days': 0,  'hour': 10, 'minute': 0, 'first_hours': 48, 'second_hours': 24},
    'tt':    {'offset_days': -1, 'hour': 13, 'minute': 0, 'first_hours': 72, 'second_hours': 48},
}

def get_list_submission_deadline(event: dict):
    """Момент подачи списка (datetime МСК) либо None, если у типа нет правила."""
    rule_key = get_event_list_rule_key(event)
    rule = LIST_SUBMISSION_RULES.get(rule_key) if rule_key else None
    if not rule or 'start_time' not in event:
        return None
    day = datetime.fromtimestamp(event['start_time'], MSK).date() + timedelta(days=rule['offset_days'])
    return MSK.localize(datetime(day.year, day.month, day.day, rule['hour'], rule['minute']))


def render_list_reminder_message(mention_block: str, event: dict, stage: str) -> str:
    """stage: 'first' (за 2 дня до подачи) или 'second' (за 1 день до подачи)."""
    rule_key = get_event_list_rule_key(event)
    if not rule_key or rule_key not in LIST_SUBMISSION_RULES:
        return ""
    rule = LIST_SUBMISSION_RULES[rule_key]
    time_str = f"{rule['hour']:02d}:{rule['minute']:02d}"
    if stage == 'first':
        body = es("📢 Бойцы! Мы **завтра** сформируем список тех, кто придёт на мероприятие, а "
                  f"**послезавтра** (в {time_str}) подадим его. У вас ещё есть время отметиться, "
                  "чтобы забронировать себе слот. ")
    else:
        body = es("📢 Бойцы! Мы **сегодня** сформируем список тех, кто придёт на мероприятие, а "
                  f"**завтра** (в {time_str}) подадим его. У вас осталась последняя возможность отметиться, "
                  "чтобы забронировать себе слот. ")
    return (mention_block + "\n\n" + body +
            f"Пожалуйста, отметьтесь в основном посте в <#{EVENTS_CHANNEL_ID}>.")


def render_reminder_15min_message(mention_block: str, event: dict) -> str:
    start_ts = int(event['start_time'])
    return (mention_block + "\n\n" +
        es("📢 Бойцы, внимание!") + "\n\n" +
        f"Мероприятие начнется <t:{start_ts}:R>! Ждем вас на сборах! Заходите в голосовой канал <#{VOICE_CHANNEL_ID}>.")

def render_mods_message(mention_block: str, event: dict, server_name: str, password: str,
                         server_ip: str = "", server_port: str = "") -> str:
    start_ts = int(event['start_time'])
    text = mention_block + "\n\n" + es("📢 Бойцы, внимание!") + "\n\n"
    if server_name:
        text += f"Сервер: {server_name}\n"
    if server_ip:
        text += f"IP-адрес: {server_ip}\n"
    if server_port:
        text += f"Порт: {server_port}\n"
    if password:
        text += f"Пароль: {password}\n"
    if server_name or server_ip or server_port or password:
        text += "\n"
    text += f"Мероприятие начнется <t:{start_ts}:R>! Моды уже можно начать скачивать!"
    return text


class AttendanceWizard:
    def __init__(self, event_id, num_games, event_title):
        self.event_id = event_id
        self.num_games = num_games
        self.event_title = event_title
        self.data = {}
        self.commanders = {}
        self.side_commanders = {}
        self.current_step = 0
        self.phase = 'players'
        self.false_acceptance_punish = []  # заполняется на финальном шаге мастера явки (п.3)


class CommandersSelectView(discord.ui.View):
    """Выбор командира(ов) отделения и командира стороны — строго из явившихся
    на этом шаге/игре. Оба поля необязательны: если ничего не выбрано —
    считается, что командир не назначен (без отдельного пункта 'Без командира')."""
    def __init__(self, wizard, present_players):
        super().__init__(timeout=300)
        self.wizard = wizard
        self.squad_commanders = []
        self.side_commander = None

        capped_players = present_players[:MAX_SELECT_OPTIONS]

        if capped_players:
            squad_options = [discord.SelectOption(label=nick, value=nick) for nick in capped_players]
            squad_disabled = False
        else:
            squad_options = [discord.SelectOption(label="— Нет явившихся —", value="__none__")]
            squad_disabled = True

        self.squad_select = discord.ui.Select(
            placeholder="🪖 Командир(ы) отделения (можно несколько, необязательно)...",
            options=squad_options, min_values=0, max_values=len(squad_options), row=0,
            disabled=squad_disabled
        )
        self.squad_select.callback = self._squad_callback
        self.add_item(self.squad_select)

        if capped_players:
            side_options = [discord.SelectOption(label=nick, value=nick) for nick in capped_players]
            side_disabled = False
        else:
            side_options = [discord.SelectOption(label="— Нет явившихся —", value="__none__")]
            side_disabled = True

        self.side_select = discord.ui.Select(
            placeholder="🎖️ Командир стороны (необязательно)...",
            options=side_options, min_values=0, max_values=1, row=1,
            disabled=side_disabled
        )
        self.side_select.callback = self._side_callback
        self.add_item(self.side_select)

        continue_btn = discord.ui.Button(label=es("➡️ Продолжить"), style=discord.ButtonStyle.primary, row=2)
        continue_btn.callback = self._continue_callback
        self.add_item(continue_btn)

    async def _squad_callback(self, interaction):
        if interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(es("⛔ Только комбат или заместитель!"), ephemeral=True)
            return
        self.squad_commanders = [v for v in self.squad_select.values if v != "__none__"]
        await interaction.response.defer()

    async def _side_callback(self, interaction):
        if interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(es("⛔ Только комбат или заместитель!"), ephemeral=True)
            return
        values = [v for v in self.side_select.values if v != "__none__"]
        self.side_commander = values[0] if values else None
        await interaction.response.defer()

    async def _continue_callback(self, interaction):
        if interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(es("⛔ Только комбат или заместитель!"), ephemeral=True)
            return
        key = "overall" if self.wizard.num_games == 0 else self.wizard.current_step
        self.wizard.commanders[key] = list(self.squad_commanders)
        self.wizard.side_commanders[key] = self.side_commander
        self.stop()
        await interaction.response.defer()
        await proceed_to_next_step(interaction, self.wizard)

MAX_ATTENDANCE_SELECTS_PER_VIEW = 3  # оставляем 2 строки под кнопки (Пропустить/Далее)


class AttendanceStepView(discord.ui.View):
    """При росте клана свыше ~75 человек (3 select'а по 25) список бойцов
    разбивается на СТРАНИЦЫ — переключение между страницами не сбрасывает
    уже выбранных на предыдущих страницах бойцов (накапливаются в
    wizard.data через partial-выбор, см. _collect_all_selected)."""
    def __init__(self, wizard, step, clan_members, page: int = 0, accumulated: list = None):
        super().__init__(timeout=300)
        self.wizard = wizard
        self.step = step
        self.page = page
        self.selects = []
        # Ранее выбранные на ДРУГИХ страницах бойцы — нужно сохранить их
        # при переключении между страницами.
        self.accumulated = list(accumulated) if accumulated else []

        per_page = MAX_ATTENDANCE_SELECTS_PER_VIEW * MAX_SELECT_OPTIONS
        total_pages = max(1, (len(clan_members) + per_page - 1) // per_page)
        page_members = clan_members[page * per_page: (page + 1) * per_page]

        parts = []
        for i in range(0, len(page_members), MAX_SELECT_OPTIONS):
            parts.append(page_members[i:i + MAX_SELECT_OPTIONS])

        for idx, part in enumerate(parts):
            label_suffix = f" (ч. {idx+1}/{len(parts)})" if len(parts) > 1 else ""
            page_suffix = f" [стр. {page+1}/{total_pages}]" if total_pages > 1 else ""
            options = [
                discord.SelectOption(label=nick, value=nick, default=(nick in self.accumulated))
                for nick in part
            ]
            select = discord.ui.Select(
                placeholder=f"👥 Выберите явившихся бойцов{label_suffix}{page_suffix}...",
                options=options,
                min_values=0,
                max_values=len(part),
                custom_id=f"attendance_select_{step}_{page}_{idx}"
            )
            select.callback = self._make_select_callback(select)
            self.add_item(select)
            self.selects.append(select)

        self._total_pages = total_pages
        self._clan_members = clan_members

        if total_pages > 1:
            if page > 0:
                prev_btn = discord.ui.Button(label=es("⬅️ Пред. страница"), style=discord.ButtonStyle.secondary, row=3)
                prev_btn.callback = self._make_page_callback(page - 1)
                self.add_item(prev_btn)
            if page < total_pages - 1:
                next_page_btn = discord.ui.Button(label=es("➡️ След. страница"), style=discord.ButtonStyle.secondary, row=3)
                next_page_btn.callback = self._make_page_callback(page + 1)
                self.add_item(next_page_btn)

        # ВОССТАНОВЛЕНО: этот блок раньше находился внутри _make_page_callback,
        # ПОСЛЕ return callback — то есть был мёртвым, никогда не выполняющимся
        # кодом. Из-за этого шаг выбора явившихся не имел кнопок "Далее"/
        # "Пропустить" вообще, и мастер явки физически не мог перейти
        # к выбору командиров — заполнить явку было невозможно.
        # Также заменены голые step/wizard на self.step/self.wizard,
        # так как вне метода эти имена не существуют.
        if self.step == 0 and self.wizard.num_games == 0:
            finish_btn = discord.ui.Button(label=es("➡️ Далее (командир отделения)"), style=discord.ButtonStyle.primary, custom_id=f"attendance_to_commander_{self.step}", row=4)
            finish_btn.callback = self.to_commander_callback
            self.add_item(finish_btn)
        elif self.wizard.num_games > 1 and self.step < self.wizard.num_games - 1:
            skip_btn = discord.ui.Button(label=es("⏭️ Пропустить этот матч"), style=discord.ButtonStyle.secondary, custom_id=f"attendance_skip_{self.step}", row=4)
            skip_btn.callback = self.skip_callback
            self.add_item(skip_btn)
            next_btn = discord.ui.Button(label=es(f"➡️ Далее (командир отделения)"), style=discord.ButtonStyle.primary, custom_id=f"attendance_next_{self.step}", row=4)
            next_btn.callback = self.to_commander_callback
            self.add_item(next_btn)
        else:
            skip_btn = discord.ui.Button(label=es("⏭️ Пропустить этот матч"), style=discord.ButtonStyle.secondary, custom_id=f"attendance_skip_{self.step}", row=4)
            skip_btn.callback = self.skip_callback
            self.add_item(skip_btn)
            next_btn = discord.ui.Button(label=es(f"➡️ Далее (командир отделения)"), style=discord.ButtonStyle.primary, custom_id=f"attendance_next_{self.step}", row=4)
            next_btn.callback = self.to_commander_callback
            self.add_item(next_btn)

    def _make_page_callback(self, target_page: int):
        async def callback(interaction):
            if interaction.user.id not in ADMIN_USER_IDS:
                await interaction.response.send_message(es("⛔ Только комбат или заместитель!"), ephemeral=True)
                return
            # Сохраняем то, что успели выбрать на ТЕКУЩЕЙ странице, прежде
            # чем перейти на другую — иначе выбор терялся бы при листании.
            current_selected = self._collect_all_selected()
            merged = list(dict.fromkeys(self.accumulated + current_selected))
            new_view = AttendanceStepView(self.wizard, self.step, self._clan_members, page=target_page, accumulated=merged)
            await interaction.response.edit_message(view=new_view)
        return callback

    def _make_select_callback(self, select):
        async def callback(interaction):
            if interaction.user.id not in ADMIN_USER_IDS:
                await interaction.response.send_message(es("⛔ Только комбат или заместитель!"), ephemeral=True)
                return
            await interaction.response.defer()
        return callback
    
    def _collect_all_selected(self):
        all_selected = []
        for select in self.selects:
            for value in select.values:
                if value not in all_selected:
                    all_selected.append(value)
        return all_selected
    
    async def skip_callback(self, interaction):
        if interaction.user.id not in ADMIN_USER_IDS:
            return
        if self.wizard.num_games == 0:
            self.wizard.data["overall"] = []
        else:
            self.wizard.data[self.step] = []
        self.stop()
        await interaction.response.defer()
        await show_commander_step(interaction, self.wizard)
    
    async def to_commander_callback(self, interaction):
        if interaction.user.id not in ADMIN_USER_IDS:
            return
        # Учитываем выбор со ВСЕХ страниц (накопленный + текущая страница),
        # а не только с той, что видна на экране в момент нажатия кнопки.
        current_selected = self._collect_all_selected()
        selected = list(dict.fromkeys(self.accumulated + current_selected))
        if self.wizard.num_games == 0:
            self.wizard.data["overall"] = selected
        else:
            self.wizard.data[self.step] = selected
        self.stop()
        await interaction.response.defer()
        await show_commander_step(interaction, self.wizard)

async def start_attendance_wizard(interaction, event_id):
    events = load_json(EVENTS_FILE, {})
    event = events.get(event_id)
    if not event:
        await interaction.response.send_message(es("❌ Мероприятие не найдено!"), ephemeral=True)
        return
    num_games = event.get('num_games', 0)
    wizard = AttendanceWizard(event_id, num_games, event.get('title', ''))
    # ПОЛНЫЙ состав клана, БЕЗ фильтра по отпускам: отпуск освобождает от
    # обязанности отмечаться в расписании, но НЕ запрещает играть. Раньше
    # здесь стоял get_active_members(), из-за чего боец, бывший в отпуске
    # (или ушедший в него уже ПОСЛЕ мероприятия — список зависел от момента
    # нажатия кнопки), физически отсутствовал в селекте: его нельзя было
    # отметить, он не получал отыгрыш и не мог быть назначен командиром.
    clan_members = await load_clan_members_from_firebase()
    clan_members = await filter_event_eligible_nicknames(clan_members, event)
    if not clan_members:
        await interaction.response.send_message(
            es("❌ Нет бойцов с соответствующей ролью допуска для этого мероприятия."), ephemeral=True
        )
        return

    attendance = load_json(ATTENDANCE_FILE, {})
    warning_prefix = ""
    if event_id in attendance:
        warning_prefix = (
            es("⚠️ **Внимание: отчёт о явке для этого мероприятия уже существует!**\n") +
            "Заполнение нового отчёта **полностью перезапишет** предыдущий — включая пересчёт "
            "зачтённых отыгрышей и очереди на командование (старые значения будут отменены, новые применены).\n\n"
        )

    view = AttendanceStepView(wizard, 0, clan_members)
    if num_games == 0:
        title_text = warning_prefix + es(f"👥 **{event.get('title', '')}**\n\n") + es("Выберите бойцов, явившихся на мероприятие:")
    else:
        title_text = warning_prefix + es(f"👥 **{event.get('title', '')}**\n\n") + es(f"**Матч 1** из {num_games}\nВыберите явившихся:")
    await interaction.response.send_message(title_text, view=view, ephemeral=True)

async def show_commander_step(interaction, wizard):
    key = "overall" if wizard.num_games == 0 else wizard.current_step
    present_players = wizard.data.get(key, [])
    view = CommandersSelectView(wizard, present_players)

    if wizard.num_games == 0:
        title_text = es(f"🪖 **{wizard.event_title}**\n\n") + es("Выберите командира отделения и командира стороны (из числа явившихся):")
    else:
        title_text = es(f"🪖 **{wizard.event_title}**\n\n") + es(f"**Командиры на матче {wizard.current_step + 1}** из {wizard.num_games}\nВыберите из числа явившихся на этот матч:")

    await interaction.followup.send(title_text, view=view, ephemeral=True)

async def proceed_to_next_step(interaction, wizard):
    # Полный состав без фильтра по отпускам, но с требуемой ролью мероприятия.
    clan_members = await load_clan_members_from_firebase()
    event = load_json(EVENTS_FILE, {}).get(wizard.event_id, {})
    clan_members = await filter_event_eligible_nicknames(clan_members, event)
    
    if wizard.num_games == 0:
        await show_false_acceptance_step(interaction, wizard)
        return
    
    wizard.current_step += 1
    
    if wizard.current_step >= wizard.num_games:
        await show_false_acceptance_step(interaction, wizard)
        return
    
    view = AttendanceStepView(wizard, wizard.current_step, clan_members)
    title_text = es(f"👥 **{wizard.event_title}**\n\n") + es(f"**Матч {wizard.current_step + 1}** из {wizard.num_games}\nВыберите явившихся:")
    await interaction.followup.send(title_text, view=view, ephemeral=True)


async def show_false_acceptance_step(interaction, wizard):
    """Финальный шаг мастера явки (п.3): среди тех, кто отметился «Приду»
    на этом мероприятии, но не был отмечен явившимся НИ НА ОДНОМ этапе —
    опционально позволяет выбрать, кого наказать за ложную отметку. Если
    таких бойцов нет — шаг автоматически пропускается."""
    events = load_json(EVENTS_FILE, {})
    event = events.get(wizard.event_id, {})
    accepted = set(await filter_event_eligible_nicknames(
        event.get('accepted', {}).keys(), event
    ))

    all_present = set()
    for players, _, _ in _extract_game_triples_from_wizard(wizard):
        all_present.update(players or [])

    candidates = sorted(accepted - all_present)

    if not candidates:
        wizard.false_acceptance_punish = []
        await finalize_attendance(interaction, wizard)
        return

    view = FalseAcceptanceSelectView(wizard, candidates)
    text = (
        es("⚠️ **Ложные отметки о явке**\n\n") +
        "Следующие бойцы отметились «Приду», но не были отмечены явившимися ни на одном этапе:\n\n" +
        "\n".join(candidates) + "\n\n" +
        "Если кто-то из них не пришёл и не предупредил командование — выберите их ниже, чтобы вынести "
        "дисциплинарное взыскание за ложную отметку. Можно оставить пустым, если наказывать никого не нужно."
    )
    await interaction.followup.send(text, view=view, ephemeral=True)


class FalseAcceptanceSelectView(discord.ui.View):
    """Опциональный выбор бойцов, отметившихся «Приду», но не пришедших и
    не предупредивших командование — для вынесения взыскания (п. 9.2/9.4
    Устава). Публикация отчёта продолжается по нажатию кнопки в любом случае."""
    def __init__(self, wizard, candidates):
        super().__init__(timeout=300)
        self.wizard = wizard
        self.selected = []
        capped = candidates[:MAX_SELECT_OPTIONS]
        options = [discord.SelectOption(label=nick, value=nick) for nick in capped]
        self.select = discord.ui.Select(
            placeholder="⚠️ Кого наказать за ложную отметку (необязательно)...",
            options=options, min_values=0, max_values=len(options)
        )
        self.select.callback = self._select_callback
        self.add_item(self.select)

        finish_btn = discord.ui.Button(label=es("✅ Опубликовать отчёт о явке"), style=discord.ButtonStyle.primary, row=1)
        finish_btn.callback = self._finish_callback
        self.add_item(finish_btn)

    async def _select_callback(self, interaction):
        if interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(es("⛔ Только комбат или заместитель!"), ephemeral=True)
            return
        self.selected = list(self.select.values)
        await interaction.response.defer()

    async def _finish_callback(self, interaction):
        if interaction.user.id not in ADMIN_USER_IDS:
            await interaction.response.send_message(es("⛔ Только комбат или заместитель!"), ephemeral=True)
            return
        self.wizard.false_acceptance_punish = list(self.selected)
        self.stop()
        await interaction.response.defer()
        await finalize_attendance(interaction, self.wizard)


async def finalize_attendance(interaction, wizard):
    events = load_json(EVENTS_FILE, {})
    event = events.get(wizard.event_id)
    if not event:
        await interaction.followup.send(es("❌ Мероприятие не найдено!"), ephemeral=True)
        return
    
    attendance = load_json(ATTENDANCE_FILE, {})
    old_record = attendance.get(wizard.event_id)

    thread = await get_or_create_thread(event, wizard.event_id, wizard.event_title)
    if not thread:
        await interaction.followup.send(es("❌ Не удалось получить ветку мероприятия!"), ephemeral=True)
        return

    # Если ветка уже закрыта (мероприятие ранее было автоматически завершено) —
    # открываем её на время публикации отчёта, заблокируем обратно ниже.
    await unlock_and_unarchive_thread(thread)

    if old_record:
        if old_record.get('attendance_message_id') and old_record.get('thread_id'):
            try:
                old_thread = await client.fetch_channel(old_record['thread_id'])
                old_msg = await old_thread.fetch_message(old_record['attendance_message_id'])
                await old_msg.delete()
                print(f"🗑️ Удалено старое сообщение явки для '{wizard.event_title}'")
            except Exception:
                pass

    event_start = datetime.fromtimestamp(event['start_time'], MSK)
    record = {
        'event_id': wizard.event_id,
        'title': wizard.event_title,
        'date': event_start.strftime('%d.%m.%Y %H:%M'),
        'event_message_id': event.get('message_id'),
        'event_channel_id': event.get('channel_id'),
        'reported_at': datetime.now(MSK).isoformat(),
        'reported_by': interaction.user.display_name,
        'num_games': wizard.num_games
    }

    if wizard.num_games == 0:
        record['overall_players'] = wizard.data.get('overall', [])
        record['overall_commanders'] = wizard.commanders.get('overall') or []
        record['overall_side_commander'] = wizard.side_commanders.get('overall')
    else:
        record['games'] = {}
        for i in range(wizard.num_games):
            record['games'][str(i+1)] = {
                'players': wizard.data.get(i, []),
                'commanders': wizard.commanders.get(i) or [],
                'side_commander': wizard.side_commanders.get(i)
            }

    record['thread_id'] = thread.id
    
    report_text = build_attendance_report_text(record)
    
    new_msg = await thread.send(report_text)
    record['attendance_message_id'] = new_msg.id
    
    # Между началом функции (attendance = load_json(...) в начале) и этой
    # строкой прошло время с несколькими await (получение/разблокировка
    # ветки, удаление старого сообщения) — за это время параллельная подача
    # явки по ДРУГОМУ мероприятию могла сохранить свою запись в тот же файл.
    # Перечитываем актуальный снимок под локом и переносим в него только
    # запись ЭТОГО мероприятия, не затирая чужую.
    async with _attendance_write_lock:
        fresh_attendance = load_json(ATTENDANCE_FILE, {})
        fresh_attendance[wizard.event_id] = record
        save_json(ATTENDANCE_FILE, fresh_attendance)
        attendance = fresh_attendance

    # Дельту для gameStats считаем от ПОСЛЕДНЕГО ФАКТИЧЕСКИ ПРИМЕНЁННОГО
    # состояния — теперь это applied_tally (словарь {ник: {ko,ks,soldier}}),
    # а не целый снимок явки (как было раньше в applied_record). Хранение
    # именно по нику позволяет корректно мержить ЧАСТИЧНЫЙ успех: если из
    # 26 бойцов не удалось применить только одному, остальные 25 не получат
    # повторное начисление при следующей подаче той же явки.
    if old_record and 'applied_tally' in old_record:
        old_tally = old_record['applied_tally']
    elif old_record:
        # Обратная совместимость: у отчётов, поданных ДО появления applied_tally,
        # этого поля нет вообще (поля 'applied_record' тоже никогда не было —
        # раньше дельта считалась напрямую от самого отчёта). Без этой ветки
        # old_tally оказывался пустым, и при повторной подаче явки бойцам
        # начислялся ВЕСЬ объём отыгрышей ПОВЕРХ уже зачтённого ранее.
        old_tally = _tally_from_triples(_extract_game_triples_from_record(old_record))
    else:
        old_tally = {}

    succeeded_tally = await apply_attendance_to_gamestats(wizard, old_tally=old_tally)

    if succeeded_tally:
        async with _attendance_write_lock:
            attendance_now = load_json(ATTENDANCE_FILE, {})
            record_now = attendance_now.get(wizard.event_id)
            if record_now is not None:
                merged_tally = dict(old_tally)
                merged_tally.update(succeeded_tally)
                record_now['applied_tally'] = merged_tally
                record_now.pop('applied_record', None)  # старый формат больше не нужен
                save_json(ATTENDANCE_FILE, attendance_now)

    new_full_tally = _tally_from_triples(_extract_game_triples_from_wizard(wizard))
    missing_nicknames = set(new_full_tally.keys()) - set(succeeded_tally.keys())
    if missing_nicknames:
        print(f"⚠️ Отыгрыши для '{wizard.event_title}' применены частично "
              f"(не применено: {len(missing_nicknames)} чел.) — при следующей подаче явки недостающее будет доначислено.")

    queue_changed = False
    if event_has_expected_commander(event):
        queue_changed = await apply_squad_commander_queue_promotion(wizard, old_record=old_record)

    if queue_changed:
        await refresh_all_active_event_embeds()

    await apply_false_acceptance_punishments(wizard, thread)

    # === Завершение мероприятия при подаче явки (п.1, п.2) ===
    event_end_dt = datetime.fromtimestamp(event['end_time'], MSK)
    now = datetime.now(MSK)
    # Читаем и пишем СТРОГО внутри лока: снимок, прочитанный до его захвата,
    # успевает устареть, пока лок держит параллельный обработчик (клик "Приду"),
    # и save_json затирал бы его отметку.
    became_completed = False
    was_early = False
    fresh_event = None
    async with _events_write_lock:
        events_fresh = load_json(EVENTS_FILE, {})
        fresh_event = events_fresh.get(wizard.event_id)
        if fresh_event and fresh_event.get('status') != 'completed':
            was_early = now < event_end_dt
            fresh_event['status'] = 'completed'
            save_json(EVENTS_FILE, events_fresh)
            became_completed = True
    # ВАЖНО: всё, что ниже, выполняется ВНЕ лока. refresh_event_message и
    # process_inactivity_discipline_for_event сами захватывают _events_write_lock,
    # а asyncio.Lock не реентрантный — вызов их изнутри блока даст вечный deadlock.
    if became_completed:
        await refresh_event_message(wizard.event_id)
        try:
            # rename_thread_if_needed вместо прямого thread.edit(name=...) —
            # переименование ветки жёстко лимитировано Discord (2 раза/10 мин),
            # а имя здесь чаще всего УЖЕ актуально (desired_thread_name не
            # менялся с последнего обновления), так что прямой вызов тратил
            # бы лимит впустую при каждой подаче явки.
            await rename_thread_if_needed(thread, desired_thread_name(fresh_event))
        except Exception:
            pass
        if was_early:
            try:
                msg = await thread.send(render_early_completion_message(fresh_event))
                # ВАЖНО: между предыдущим save_json (статус completed) и этой
                # точкой были await'ы (refresh_event_message, rename, send) —
                # раньше следующий save_json(EVENTS_FILE, events_fresh)
                # перезаписывал ВЕСЬ файл устаревшим снимком events_fresh,
                # затирая любые параллельные изменения (клики на других
                # мероприятиях). Теперь переносим только новую запись
                # thread_messages точечно, под локом, в актуальный снимок.
                async with _events_write_lock:
                    fresh_events_now = load_json(EVENTS_FILE, {})
                    target = fresh_events_now.get(wizard.event_id)
                    if target is not None:
                        record_thread_message(target, msg.id, 'early_completion')
                        save_json(EVENTS_FILE, fresh_events_now)
            except Exception:
                pass
        await process_inactivity_discipline_for_event(wizard.event_id)

    # Ветка закрывается и блокируется в ЛЮБОМ случае — раз отчёт о явке опубликован (п.2)
    await lock_and_archive_thread(thread)

    await interaction.followup.send(es("✅ Отчёт о явке опубликован в ветке мероприятия!"), ephemeral=True)
    print(f"✅ Отчёт о явке для '{wizard.event_title}' опубликован")


# ============== ФУНКЦИИ ОТПУСКОВ ==============

def build_vacation_rules_embed():
    embed = discord.Embed(title=es("🏖️ Рапорт на отпуск"), description=VACATION_RULES, color=discord.Color.green())
    embed.set_footer(text="Нажмите кнопку ниже, чтобы оформить рапорт на отпуск")
    return embed


async def ensure_vacation_channel_final_only():
    """Удаляет старую публикацию с правилами и переносит ожидающие заявки
    из публичного канала отпусков в админ-канал.

    Канал VACATION_CHANNEL_ID содержит все публикации отпусков:
    ожидающие утверждения и уже утверждённые. Отдельный админ-канал
    для отпусков не используется.
    """
    vacation_channel = await client.fetch_channel(VACATION_CHANNEL_ID)
    # Заявки на утверждение тоже публикуются здесь же. Отдельного
    # админского канала для отпусков нет и не используется.
    admin_channel = vacation_channel

    # Удаляем старое якорное сообщение с правилами по сохранённому/известному
    # ID, а также возможные дубликаты, обнаруженные в недавней истории.
    anchors = load_json(ADMIN_ANCHORS_FILE, {})
    candidate_ids = {
        int(value) for value in (
            anchors.get('vacation_rules_message_id'),
            1536512525535944726,
        ) if str(value or '').isdigit()
    }
    legacy_messages = {}
    for message_id in candidate_ids:
        try:
            message = await vacation_channel.fetch_message(message_id)
            if client.user and message.author.id == client.user.id:
                legacy_messages[message.id] = message
        except discord.NotFound:
            pass
        except Exception as e:
            print(f"⚠️ Не удалось проверить старое сообщение с правилами отпусков: {e}")

    try:
        async for message in vacation_channel.history(limit=500):
            if not client.user or message.author.id != client.user.id:
                continue
            has_rules_title = any(
                (embed.title or '') == es("🏖️ Оформление отпусков")
                for embed in message.embeds
            )
            has_legacy_button = _message_has_component_custom_id(message, "vacation_request")
            if has_rules_title or has_legacy_button:
                legacy_messages[message.id] = message
    except Exception as e:
        print(f"⚠️ Не удалось просканировать историю канала отпусков для удаления старых правил: {e}")

    for message in legacy_messages.values():
        try:
            await message.delete()
            print(f"🧹 Удалено старое сообщение с правилами отпусков (ID: {message.id}).")
        except discord.NotFound:
            pass
        except Exception as e:
            print(f"⚠️ Не удалось удалить старое сообщение с правилами отпусков ({message.id}): {e}")

    if anchors.pop('vacation_rules_message_id', None) is not None:
        save_json(ADMIN_ANCHORS_FILE, anchors)

    # Все pending-заявки должны находиться в канале отпусков.
    # Старые заявки из другого канала переносим сюда; новые сразу создаются здесь.
    vacations = load_json(VACATIONS_FILE, {})
    for nickname, data in list(vacations.items()):
        # Старые отклонённые заявки тоже не должны оставаться в публичном
        # канале отпусков: это история рассмотрения, а не готовый отпуск.
        if data.get('status') == 'rejected':
            if data.get('channel_id') == VACATION_CHANNEL_ID and data.get('message_id'):
                try:
                    old_channel = await client.fetch_channel(data['channel_id'])
                    old_message = await old_channel.fetch_message(data['message_id'])
                    await old_message.delete()
                except Exception:
                    pass
                async with _vacations_write_lock:
                    fresh_vacations = load_json(VACATIONS_FILE, {})
                    fresh = fresh_vacations.get(nickname)
                    if fresh and fresh.get('status') == 'rejected':
                        fresh['message_id'] = None
                        fresh['channel_id'] = None
                        save_json(VACATIONS_FILE, fresh_vacations)
            continue
        if data.get('status') != 'pending':
            continue

        approval_channel_id = data.get('approval_channel_id')
        approval_message_id = data.get('approval_message_id')
        if approval_channel_id == admin_channel.id and approval_message_id:
            continue

        old_channel_id = data.get('channel_id')
        old_message_id = data.get('message_id')
        old_message = None
        if old_channel_id and old_message_id:
            try:
                old_channel = await client.fetch_channel(old_channel_id)
                old_message = await old_channel.fetch_message(old_message_id)
            except Exception:
                old_message = None

        try:
            if old_message and old_message.embeds:
                pending_embed = old_message.embeds[0].copy()
            else:
                pending_embed = discord.Embed(
                    title=es("🏖️ Отпуск требует утверждения"),
                    description=f"**{nickname}** запросил отпуск",
                    color=discord.Color.orange(),
                )
                pending_embed.add_field(
                    name=es("📅 Период"),
                    value=format_vacation_period(data['start'], data['end']),
                    inline=False,
                )
                pending_embed.add_field(
                    name=es("📝 Причина"),
                    value=discord.utils.escape_markdown(data.get('reason', '—')),
                    inline=False,
                )
                pending_embed.add_field(
                    name=es("👤 Запросил"),
                    value=data.get('requested_by', nickname),
                    inline=False,
                )
                pending_embed.add_field(
                    name=es("ℹ️ Статус"),
                    value="Ожидает утверждения комбата",
                    inline=False,
                )
                pending_embed.set_footer(text="Комбат или заместитель: утвердите или отклоните отпуск")

            new_message = await admin_channel.send(
                embed=pending_embed,
                view=VacationApprovalView(),
            )
            new_thread = await new_message.create_thread(
                name=f"💬 Утверждение отпуска - {nickname}"[:100]
            )

            async with _vacations_write_lock:
                fresh_vacations = load_json(VACATIONS_FILE, {})
                fresh = fresh_vacations.get(nickname)
                if fresh and fresh.get('status') == 'pending':
                    fresh['approval_message_id'] = new_message.id
                    fresh['approval_channel_id'] = admin_channel.id
                    fresh['message_id'] = None
                    fresh['channel_id'] = None
                    fresh['thread_id'] = new_thread.id
                    save_json(VACATIONS_FILE, fresh_vacations)

            if old_message:
                try:
                    await old_message.delete()
                except Exception:
                    pass
            if old_channel_id and old_channel_id != admin_channel.id:
                old_thread_id = data.get('thread_id')
                if old_thread_id:
                    try:
                        old_thread = await client.fetch_channel(old_thread_id)
                        await old_thread.delete()
                    except Exception:
                        pass

            guild = getattr(admin_channel, 'guild', None)
            mentions = get_leadership_mentions(guild, 'kombat_arma', 'zam_kombat_arma') if guild else ''
            if mentions:
                roles = [guild.get_role(ROLE_IDS[key]) for key in ('kombat_arma', 'zam_kombat_arma')]
                roles = [role for role in roles if role]
                await new_thread.send(
                    f"{mentions}\n\n" + es(f"Новый запрос на отпуск от **{nickname}**. Рассмотрите заявку в сообщении выше."),
                    allowed_mentions=discord.AllowedMentions(roles=roles, users=False, everyone=False),
                )
            else:
                await new_thread.send(es(f"Новый запрос на отпуск от **{nickname}**. Рассмотрите заявку в сообщении выше."))
            print(f"📥 Ожидающая заявка на отпуск {nickname} перенесена в админ-канал.")
        except Exception as e:
            print(f"⚠️ Не удалось перенести ожидающую заявку на отпуск {nickname}: {e}")


class OfficeMenuView(discord.ui.LayoutView):
    """Панель для бойцов клана: проекты, вылазки, ссылки и отдельные действия."""
    def __init__(self):
        super().__init__(timeout=None)

        project_roles_select = discord.ui.Select(
            placeholder="Роли для проектов (чтобы снять - уберите галочку)",
            options=[
                discord.SelectOption(label=name, value=str(role_id))
                for role_id, name in PROJECT_ROLE_OPTIONS
            ],
            min_values=0,
            max_values=len(PROJECT_ROLE_OPTIONS),
            custom_id="office_project_roles_select",
        )

        async def _project_roles_callback(interaction: discord.Interaction):
            await process_self_assign_selection(
                interaction,
                project_roles_select.values,
                role_choices=PROJECT_ROLE_OPTIONS,
                require_clan_member=True,
                selection_context="Самостоятельный выбор проектных ролей ArmA",
            )

        project_roles_select.callback = _project_roles_callback

        # Меню вылазок работает по той же схеме, что и выбор проектов:
        # выбранная отметка означает выдать роль, снятая — удалить её.
        outings_role_options = ((OUTINGS_ARMA_ROLE_ID, OUTINGS_ARMA_ROLE_NAME),)
        outings_roles_select = discord.ui.Select(
            placeholder="Роль для вылазок (чтобы снять - уберите галочку)",
            options=[
                discord.SelectOption(label=name, value=str(role_id))
                for role_id, name in outings_role_options
            ],
            min_values=0,
            max_values=1,
            custom_id="office_outings_role_select",
        )

        async def _outings_roles_callback(interaction: discord.Interaction):
            await process_self_assign_selection(
                interaction,
                outings_roles_select.values,
                role_choices=outings_role_options,
                require_clan_member=True,
                selection_context="Самостоятельный выбор участия в клановых вылазках",
                clan_member_required_message=es(
                    "⛔ Выбор участия в вылазках доступен только бойцам составов «Личный состав» и «Офицерский состав» ArmA."
                ),
            )

        outings_roles_select.callback = _outings_roles_callback

        site_link_buttons = [
            discord.ui.Button(
                label=es(label),
                style=discord.ButtonStyle.link,
                url=url,
            )
            for label, url, _row in OFFICE_SITE_LINKS
        ]

        vacation_btn = discord.ui.Button(
            label=es("🏖️ Рапорт на отпуск"),
            style=discord.ButtonStyle.primary,
            custom_id="office_vacation_link",
        )
        vacation_btn.callback = self._vacation_link_callback

        create_btn = discord.ui.Button(
            label=es("📅 Создать мероприятие"),
            style=discord.ButtonStyle.success,
            custom_id="office_create_event",
        )
        create_btn.callback = self._create_event_callback

        # Действия разнесены по отдельным контейнерам: так разделы визуально
        # самостоятельны и не превышают лимит вложенных компонентов Discord.
        accent = 9881319
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(
                "## 🛠️ Панель бота для бойцов клана\n"
                "Здесь можно выбрать игровые проекты, отметить участие в клановых вылазках, "
                "перейти к полезным разделам сайта и воспользоваться возможностями бота."
            ),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.large),
            discord.ui.TextDisplay(
                "### Участие на проектах\n"
                "Отметьте проекты, на которых вы хотите играть. "
                "Чтобы отказаться от игр на проекте, уберите соответствующую отметку."
            ),
            discord.ui.ActionRow(project_roles_select),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.large),
            discord.ui.TextDisplay(
                "### Участие в вылазках\n"
                "Отметьте пункт, если хотите участвовать в клановых вылазках. "
                "Чтобы отказаться от участия, уберите соответствующую отметку."
            ),
            discord.ui.ActionRow(outings_roles_select),
            accent_color=accent,
        ))
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("### Полезные ссылки"),
            discord.ui.ActionRow(*site_link_buttons),
            accent_color=accent,
        ))
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(
                "### Рапорт на отпуск\n"
                "Нажмите кнопку, чтобы ознакомиться с правилами и открыть форму рапорта на "
                "отпуск прямо в канцелярии."
            ),
            discord.ui.ActionRow(vacation_btn),
            accent_color=accent,
        ))
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(
                "### Создание мероприятия\n"
                "Вы можете самостоятельно создать мероприятие в расписании и пригласить на него "
                "других игроков. Например, чтобы собраться на игру на публичном сервере "
                "(клановую вылазку) или провести другое мероприятие."
            ),
            discord.ui.ActionRow(create_btn),
            accent_color=accent,
        ))

    async def _vacation_link_callback(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            embed=build_vacation_rules_embed(),
            view=VacationRulesView(),
            ephemeral=True,
        )

    async def _create_event_callback(self, interaction: discord.Interaction):
        if not member_has_klan_arma_role(interaction.user):
            await interaction.response.send_message(
                es("⛔ Создание мероприятий доступно только бойцам 'Личного состава' и выше!"),
                ephemeral=True,
            )
            return
        view = EventSetupView(player_mode=True, created_by_discord_id=interaction.user.id)
        await interaction.response.send_message(
            es("🧩 Выберите тип мероприятия (обязательно) и нажмите Далее:"),
            view=view,
            ephemeral=True,
        )


async def ensure_office_message():
    """Обновляет постоянную панель канцелярии на существующем сообщении."""
    guild = member_index.guild
    if not guild:
        return
    channel = await setup_office_channel(guild)
    if not channel:
        return

    anchors = load_json(ADMIN_ANCHORS_FILE, {})
    try:
        message = await _find_persistent_bot_message(
            channel,
            saved_message_ids=(anchors.get('office_message_id'),),
            component_custom_ids=(
                "office_project_roles_select",
                "office_outings_role_select",
            ),
            legacy_titles=(es("🛠️ Панель бота для бойцов клана"),),
            history_limit=150,
        )

        if message is None:
            message = await channel.send(
                view=OfficeMenuView(),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await _edit_persistent_components_v2_message(message, OfficeMenuView())

        anchors['office_message_id'] = message.id
        save_json(ADMIN_ANCHORS_FILE, anchors)
        print(f"✅ Панель канцелярии обновлена (ID: {message.id})")
    except Exception as e:
        # Ошибка редактирования не является основанием удалять панель/создавать дубль.
        print(f"⚠️ Не удалось найти или обновить панель канцелярии: {e}")


async def handle_vacation_request(interaction, nickname, start_str, end_str, reason, by_admin):
    # Самостоятельное оформление доступно только из канцелярии. Административная
    # форма принудительного отпуска остаётся отдельной командной функцией.
    if not by_admin and interaction.channel_id != OFFICE_PANEL_CHANNEL_ID:
        await interaction.response.send_message(
            es(f"⛔ Оформление рапорта доступно только через канцелярию: <#{OFFICE_PANEL_CHANNEL_ID}>."),
            ephemeral=True,
        )
        return

    # Сразу подтверждаем interaction, ДО любых сетевых вызовов (поиск участника,
    # отправка embed, создание ветки) — иначе при их суммарной задержке свыше
    # 3 секунд исходная interaction "протухает" даже до финального ответа.
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        start_date = datetime.strptime(start_str, "%d.%m.%Y")
        end_date = datetime.strptime(end_str, "%d.%m.%Y")
        duration = (end_date - start_date).days
        if duration < 7:
            await interaction.followup.send(es("❌ Отпуск должен быть не менее 7 дней!"), ephemeral=True)
            return
        if duration > 31:
            await interaction.followup.send(es("❌ Отпуск не может быть дольше 31 дня!"), ephemeral=True)
            return
        if not by_admin and start_date.date() < datetime.now(MSK).date():
            await interaction.followup.send(es("❌ Дата начала должна быть в будущем!"), ephemeral=True)
            return
        member = await find_member_by_nickname(nickname)
        if not member:
            await interaction.followup.send(f"❌ Боец {nickname} не найден!", ephemeral=True)
            return
        # ВАЖНО: find_member_by_nickname может найти участника через
        # НЕТОЧНОЕ (fuzzy) совпадение — например, ввод "Killa" может
        # зарезолвиться в реального "[En-Y]Killa". Раньше запись в
        # vacations писалась под КЛЮЧОМ ИЗ ВВОДА (nickname), а не под
        # реальным display_name найденного участника — из-за этого
        # is_on_vacation_dynamic/get_active_members сравнивали бы
        # "killa" с "[en-y]killa" и НЕ находили совпадения (боец считался
        # бы НЕ в отпуске), а сам боец не смог бы закрыть свой отпуск
        # досрочно (VacationMessageView сравнивает display_name с ключом
        # записи буквально).
        nickname = member.display_name
        vacations = load_json(VACATIONS_FILE, {})
        if nickname in vacations and vacations[nickname].get('status') in ['active', 'pending', 'approving']:
            await interaction.followup.send(f"⚠️ У {nickname} уже есть отпуск!", ephemeral=True)
            return
        initial_status = 'active' if by_admin else 'pending'
        new_vacation_entry = {
            'start': start_date.isoformat(),
            'end': end_date.isoformat(),
            'reason': reason,
            'requested_at': datetime.now(MSK).isoformat(),
            'status': initial_status,
            # message_id/channel_id — только готовая публикация в канале отпусков.
            # Заявка на утверждение хранится отдельно в approval_message_id/channel_id.
            'message_id': None,
            'channel_id': None,
            'approval_message_id': None,
            'approval_channel_id': None,
            'thread_id': None,
            'created_by': interaction.user.display_name if by_admin else 'Сам боец',
            'requested_by': interaction.user.display_name,
            'by_admin': by_admin
        }
        if by_admin:
            new_vacation_entry['approved_at'] = datetime.now(MSK).isoformat()
            new_vacation_entry['approved_by'] = interaction.user.display_name

        # Между чтением vacations в начале функции и этой строкой прошло
        # время (валидация дат, поиск участника) — под локом перечитываем
        # актуальный снимок и вносим только НАШУ запись, не затирая чужую
        # (например, параллельно поданный запрос другого бойца).
        duplicate = False
        async with _vacations_write_lock:
            vacations = load_json(VACATIONS_FILE, {})
            if nickname in vacations and vacations[nickname].get('status') in ['active', 'pending', 'approving']:
                duplicate = True
            else:
                # Прежняя запись этого бойца не удаляется, а переносится в
                # отдельный файл-архив — иначе история отпусков теряется
                # безвозвратно, и прошедшие мероприятия начинают показывать
                # бойца как «не отметившегося» (см. build_vacation_set_for_date).
                old_entry = vacations.get(nickname)
                if old_entry and old_entry.get('status') in ('ended_early', 'ended_scheduled', 'rejected'):
                    archive = load_json(VACATION_ARCHIVE_FILE, {})
                    # Ключ "ник|дата_начала" сам защищает от повторной архивации.
                    archive_key = f"{nickname}|{old_entry.get('start', '')}"
                    if archive_key not in archive:
                        archived = dict(old_entry)
                        archived['nickname'] = nickname
                        archived['archived_at'] = datetime.now(MSK).isoformat()
                        archive[archive_key] = archived
                        save_json(VACATION_ARCHIVE_FILE, archive)
                        print(f"📦 Прошлый отпуск {nickname} "
                              f"({old_entry.get('start', '?')[:10]}..{old_entry.get('end', '?')[:10]}, "
                              f"{old_entry.get('status')}) перенесён в архив.")
                vacations[nickname] = new_vacation_entry
                save_json(VACATIONS_FILE, vacations)
        # Ответ — ВНЕ лока: иначе он удерживается всё время сетевого вызова
        if duplicate:
            await interaction.followup.send(f"⚠️ У {nickname} уже есть отпуск!", ephemeral=True)
            return


        # Все отпуска и заявки на их утверждение публикуются в одном
        # канале. Разделение на pending/active остаётся только в данных.
        channel = await client.fetch_channel(VACATION_CHANNEL_ID)

        if by_admin:
            # Отпуск, оформленный командованием, вступает в силу СРАЗУ, без утверждения.
            embed = discord.Embed(title=es("🏖️ Отпуск утверждён"),
                                   description=f"Отпуск для **{nickname}**", color=discord.Color.green())
            embed.add_field(name=es("📅 Период"),
                             value=format_vacation_period(start_date.isoformat(), end_date.isoformat()), inline=False)
            embed.add_field(name=es("📝 Причина"), value=discord.utils.escape_markdown(reason), inline=False)
            embed.add_field(name=es("👤 Оформил"), value=f"Комбат или заместитель: {interaction.user.display_name}", inline=False)
            embed.add_field(name=es("ℹ️ Статус"), value="Утверждён и активен", inline=False)
            embed.set_footer(text="Во время отпуска вам не нужно отмечаться в расписании мероприятий")
            message = await channel.send(embed=embed, view=VacationMessageView())
            async with _vacations_write_lock:
                fresh_vacations = load_json(VACATIONS_FILE, {})
                if nickname in fresh_vacations:
                    fresh_vacations[nickname]['message_id'] = message.id
                    fresh_vacations[nickname]['channel_id'] = channel.id
                    save_json(VACATIONS_FILE, fresh_vacations)
                    vacations = fresh_vacations

            member = await find_member_by_nickname(nickname)
            if member:
                await update_vacation_role(member, True)

            await refresh_event_embeds_overlapping_period(start_date.isoformat(), end_date.isoformat())
            # Полный пересчёт активных мероприятий: отпуск может повлиять на
            # 'Ожидаемого командира отделения' не только в период отпуска.
            await refresh_all_active_event_embeds()

            await interaction.followup.send(es(f"✅ Отпуск для {nickname} оформлен и сразу активирован!"), ephemeral=True)
            return

        embed_description = f"**{nickname}** запросил отпуск"
        embed = discord.Embed(title=es("🏖️ Отпуск требует утверждения"), description=embed_description, color=discord.Color.orange())
        embed.add_field(
            name=es("📅 Период"),
            value=format_vacation_period(start_date.isoformat(), end_date.isoformat()),
            inline=False
        )
        embed.add_field(name=es("📝 Причина"), value=discord.utils.escape_markdown(reason), inline=False)
        embed.add_field(name=es("👤 Запросил"), value=interaction.user.display_name, inline=False)
        embed.add_field(name=es("ℹ️ Статус"), value="Ожидает утверждения комбатом", inline=False)
        embed.set_footer(text="Комбат или заместитель: утвердите или отклоните отпуск")
        try:
            message = await channel.send(embed=embed, view=VacationApprovalView())
        except Exception as e:
            # Откат: запись уже создана, но рапорт не опубликован — иначе
            # боец навсегда заблокирован проверкой на дубликат.
            async with _vacations_write_lock:
                fresh = load_json(VACATIONS_FILE, {})
                entry = fresh.get(nickname)
                if entry is not None and entry.get('message_id') is None and entry.get('status') == 'pending':
                    fresh.pop(nickname, None)
                    save_json(VACATIONS_FILE, fresh)
                    print(f"🧹 Черновик неопубликованного отпуска удалён ({nickname}): {e}")
            await interaction.followup.send(es("❌ Не удалось опубликовать рапорт. Попробуйте ещё раз."), ephemeral=True)
            return
        async with _vacations_write_lock:
            vacations = load_json(VACATIONS_FILE, {})
            if nickname in vacations and vacations[nickname].get('status') == 'pending':
                vacations[nickname]['approval_message_id'] = message.id
                vacations[nickname]['approval_channel_id'] = channel.id
                save_json(VACATIONS_FILE, vacations)
        try:
            thread = await message.create_thread(name=f"💬 Утверждение отпуска - {nickname}"[:100])
            guild = channel.guild
            mention_block = get_leadership_mentions(guild, 'kombat_arma', 'zam_kombat_arma')
            leadership_role_ids = [ROLE_IDS['kombat_arma'], ROLE_IDS['zam_kombat_arma']]
            leadership_roles = [guild.get_role(rid) for rid in leadership_role_ids]
            leadership_roles = [r for r in leadership_roles if r]
            allowed = discord.AllowedMentions(roles=leadership_roles, users=False, everyone=False)
            notification = es(f"Новый запрос на отпуск от **{nickname}**. Рассмотрите заявку в сообщении выше.")
            if mention_block:
                await thread.send(f"{mention_block}\n\n" + notification, allowed_mentions=allowed)
            else:
                await thread.send(notification)
            async with _vacations_write_lock:
                fresh_vacations = load_json(VACATIONS_FILE, {})
                if nickname in fresh_vacations and fresh_vacations[nickname].get('status') == 'pending':
                    fresh_vacations[nickname]['thread_id'] = thread.id
                    save_json(VACATIONS_FILE, fresh_vacations)
        except Exception as e:
            print(f"⚠️ Не удалось создать ветку для утверждения отпуска {nickname}: {e}")
        await interaction.followup.send(es("✅ Запрос на отпуск отправлен!"), ephemeral=True)
    except Exception as e:
        try:
            await interaction.followup.send(f"❌ Ошибка: {e}", ephemeral=True)
        except Exception:
            pass  # интеракция уже недоступна — избегаем повторного необработанного исключения


async def approve_vacation(interaction, nickname):
    await interaction.response.defer(ephemeral=True, thinking=True)
    vacations = load_json(VACATIONS_FILE, {})
    if nickname not in vacations:
        await interaction.followup.send(es("❌ Отпуск не найден!"), ephemeral=True)
        return
    vacation = vacations[nickname]
    if vacation.get('status') != 'pending':
        await interaction.followup.send(es("⚠️ Отпуск уже обработан!"), ephemeral=True)
        return

    # Сначала временно резервируем заявку, чтобы два администратора не создали
    # две публичные записи. При ошибке публикации вернём её в pending.
    already_handled = False
    async with _vacations_write_lock:
        fresh_vacations = load_json(VACATIONS_FILE, {})
        fresh_vacation = fresh_vacations.get(nickname)
        if fresh_vacation is None or fresh_vacation.get('status') != 'pending':
            already_handled = True
        else:
            fresh_vacation['status'] = 'approving'
            fresh_vacation['approved_at'] = datetime.now(MSK).isoformat()
            fresh_vacation['approved_by'] = interaction.user.display_name
            save_json(VACATIONS_FILE, fresh_vacations)
            vacation = dict(fresh_vacation)
    if already_handled:
        await interaction.followup.send(es("⚠️ Отпуск уже обработан!"), ephemeral=True)
        return

    approval_channel_id = vacation.get('approval_channel_id') or vacation.get('channel_id')
    approval_message_id = vacation.get('approval_message_id') or vacation.get('message_id')
    try:
        approval_channel = await client.fetch_channel(approval_channel_id)
        approval_message = await approval_channel.fetch_message(approval_message_id)
        if not approval_message.embeds:
            raise RuntimeError("В сообщении заявки отсутствует embed")

        approved_embed = approval_message.embeds[0].copy()
        approved_embed.color = discord.Color.green()
        approved_embed.title = es("🏖️ Отпуск утверждён")
        approved_embed.description = f"**{nickname}** взял отпуск"
        for i, field in enumerate(approved_embed.fields):
            if field.name == FIELD_PERIOD:
                approved_embed.set_field_at(
                    i, name=FIELD_PERIOD,
                    value=format_vacation_period(vacation['start'], vacation['end']), inline=False
                )
            elif field.name == FIELD_STATUS:
                approved_embed.set_field_at(i, name=FIELD_STATUS, value="Утверждён и активен", inline=False)
        if not any(field.name == FIELD_APPROVED_BY for field in approved_embed.fields):
            approved_embed.add_field(name=FIELD_APPROVED_BY, value=interaction.user.display_name, inline=False)
        approved_embed.set_footer(text="Во время отпуска вам не нужно отмечаться в расписании мероприятий")

        # В публичный канал отправляется только уже утверждённый отпуск.
        public_channel = await client.fetch_channel(VACATION_CHANNEL_ID)
        public_message = await public_channel.send(
            embed=approved_embed,
            view=VacationMessageView(),
        )
    except Exception as e:
        async with _vacations_write_lock:
            fresh_vacations = load_json(VACATIONS_FILE, {})
            fresh = fresh_vacations.get(nickname)
            if fresh and fresh.get('status') == 'approving' and fresh.get('start') == vacation.get('start'):
                fresh['status'] = 'pending'
                fresh.pop('approved_at', None)
                fresh.pop('approved_by', None)
                save_json(VACATIONS_FILE, fresh_vacations)
        await interaction.followup.send(
            es(f"❌ Не удалось опубликовать утверждённый отпуск в канале отпусков. Заявка оставлена ожидающей утверждения. Ошибка: {e}"),
            ephemeral=True,
        )
        return

    async with _vacations_write_lock:
        fresh_vacations = load_json(VACATIONS_FILE, {})
        fresh = fresh_vacations.get(nickname)
        if fresh is None or fresh.get('status') != 'approving' or fresh.get('start') != vacation.get('start'):
            # Публикация уже создана; не теряем её ID, даже если запись была
            # изменена параллельно (например, ручным вмешательством).
            if fresh is not None:
                fresh['message_id'] = public_message.id
                fresh['channel_id'] = public_channel.id
                save_json(VACATIONS_FILE, fresh_vacations)
        else:
            fresh['status'] = 'active'
            fresh['message_id'] = public_message.id
            fresh['channel_id'] = public_channel.id
            fresh['approval_message_id'] = approval_message.id
            fresh['approval_channel_id'] = approval_channel.id
            save_json(VACATIONS_FILE, fresh_vacations)
            vacation = dict(fresh)

    # Закрываем кнопки на исходной заявке и отмечаем результат.
    # Если это ещё старая заявка, оставшаяся в публичном канале (например,
    # бот был недоступен во время миграции), удаляем её: там остаётся только
    # новая готовая публикация.
    try:
        if approval_channel.id == VACATION_CHANNEL_ID:
            await approval_message.delete()
        else:
            approved_embed.description = f"Заявка на отпуск **{nickname}** утверждена"
            await approval_message.edit(embed=approved_embed, view=None)
    except Exception as e:
        print(f"⚠️ Не удалось обновить сообщение заявки об утверждении отпуска {nickname}: {e}")

    member = await find_member_by_nickname(nickname)
    if member:
        await update_vacation_role(member, True)
    await refresh_event_embeds_overlapping_period(vacation['start'], vacation['end'])
    await refresh_all_active_event_embeds()
    await try_dm_member(
        member,
        es("✅ Ваш отпуск утверждён командованием:\n\n") + format_vacation_period(vacation['start'], vacation['end']),
        context="утверждение отпуска"
    )
    await interaction.followup.send(f"✅ Отпуск {nickname} утверждён и опубликован в канале отпусков!", ephemeral=True)


async def reject_vacation(interaction, nickname):
    await interaction.response.defer(ephemeral=True, thinking=True)
    vacations = load_json(VACATIONS_FILE, {})
    if nickname not in vacations:
        await interaction.followup.send(es("❌ Отпуск не найден!"), ephemeral=True)
        return
    vacation = vacations[nickname]
    if vacation.get('status') != 'pending':
        await interaction.followup.send(es("⚠️ Отпуск уже обработан!"), ephemeral=True)
        return
    # Та же защита от одновременного approve/reject двумя администраторами.
    already_handled = False
    async with _vacations_write_lock:
        fresh_vacations = load_json(VACATIONS_FILE, {})
        fresh_vacation = fresh_vacations.get(nickname)
        if fresh_vacation is None or fresh_vacation.get('status') != 'pending':
            already_handled = True
        else:
            fresh_vacation['status'] = 'rejected'
            fresh_vacation['rejected_at'] = datetime.now(MSK).isoformat()
            fresh_vacation['rejected_by'] = interaction.user.display_name
            save_json(VACATIONS_FILE, fresh_vacations)
            vacation = fresh_vacation
    # Ответ — ВНЕ лока: иначе _vacations_write_lock удерживается всё время
    # сетевого вызова followup.send (100-300 мс), блокируя параллельные
    # операции с отпусками (подача рапорта, авто-закрытие по расписанию).
    if already_handled:
        await interaction.followup.send(es("⚠️ Отпуск уже обработан!"), ephemeral=True)
        return
    try:
        channel_id = vacation.get('approval_channel_id') or vacation.get('channel_id')
        message_id = vacation.get('approval_message_id') or vacation.get('message_id')
        channel = await client.fetch_channel(channel_id)
        message = await channel.fetch_message(message_id)
        if message.embeds:
            embed = message.embeds[0]
            embed.color = discord.Color.red()
            embed.title = es("❌ Отпуск отклонён")
            embed.description = f"Отпуск для **{nickname}** отклонён" if vacation.get('by_admin') else f"Запрос на отпуск **{nickname}** отклонён"
            for i, field in enumerate(embed.fields):
                if field.name == FIELD_STATUS:
                    embed.set_field_at(i, name=FIELD_STATUS, value="Отклонён командованием", inline=False)
                    break
            embed.add_field(name=FIELD_REJECTED_BY, value=interaction.user.display_name, inline=False)
            embed.set_footer(text="Отпуск аннулирован.")
            if channel.id == VACATION_CHANNEL_ID:
                await message.delete()
                async with _vacations_write_lock:
                    fresh_vacations = load_json(VACATIONS_FILE, {})
                    fresh = fresh_vacations.get(nickname)
                    if fresh and fresh.get('status') == 'rejected':
                        fresh['message_id'] = None
                        fresh['channel_id'] = None
                        fresh['approval_message_id'] = None
                        fresh['approval_channel_id'] = None
                        save_json(VACATIONS_FILE, fresh_vacations)
            else:
                await message.edit(embed=embed, view=None)
    except Exception:
        pass
    member = await find_member_by_nickname(nickname)
    await try_dm_member(
        member,
        es("❌ Ваш запрос на отпуск отклонён командованием.\n\n") +
        f"Причина отпуска: {vacation.get('reason', '—')}\n\n" +
        "При необходимости уточните причину отказа у комбата или заместителя.",
        context="отклонение отпуска"
    )
    await interaction.followup.send(f"❌ Отпуск {nickname} отклонён.", ephemeral=True)


async def close_vacation(interaction, nickname, early=False, by_admin=False):
    vacations = load_json(VACATIONS_FILE, {})
    if nickname not in vacations:
        await interaction.response.send_message(es("❌ Отпуск не найден!"), ephemeral=True)
        return
    vacation = vacations[nickname]
    if vacation.get('status') != 'active':
        await interaction.response.send_message(es("⚠️ Отпуск уже закрыт!"), ephemeral=True)
        return

    # Сразу подтверждаем interaction, ДО любых медленных сетевых операций
    # (поиск участника гильдии, отправка DM, редактирование embed'а) —
    # иначе при малейшей задержке Discord API исходная interaction "протухает"
    # за 3 секунды и финальный ответ падает с 10062 Unknown interaction.
    await interaction.response.defer(ephemeral=True, thinking=True)

    # Между первым load_json() выше (до defer) и этим моментом уже был
    # один await (defer) — перечитываем свежий снимок под локом на случай
    # параллельного закрытия того же отпуска (например, боец и админ
    # одновременно нажали "Завершить отпуск").
    already_closed = False
    async with _vacations_write_lock:
        fresh_vacations = load_json(VACATIONS_FILE, {})
        fresh_vacation = fresh_vacations.get(nickname)
        if fresh_vacation is None or fresh_vacation.get('status') != 'active':
            already_closed = True
        else:
            fresh_vacation['status'] = 'ended_early' if early else 'ended_scheduled'
            fresh_vacation['closed_at'] = datetime.now(MSK).isoformat()
            fresh_vacation['closed_by'] = interaction.user.display_name
            save_json(VACATIONS_FILE, fresh_vacations)
            vacation = fresh_vacation
    # Ответ — ВНЕ лока (см. комментарий в approve_vacation).
    if already_closed:
        await interaction.followup.send(es("⚠️ Отпуск уже закрыт!"), ephemeral=True)
        return
    member = await find_member_by_nickname(nickname)
    if member:
        await update_vacation_role(member, False)
    await send_vacation_return_message(nickname)
    # Обновляем embed'ы ВСЕХ мероприятий (в т.ч. уже завершённых), чьи даты
    # попадают в период этого отпуска — и те, что прошли ВО ВРЕМЯ отпуска
    # (должны по-прежнему корректно его исключать), и те, что впереди
    # (боец должен снова появиться в списке "Не отметились").
    await refresh_event_embeds_overlapping_period(vacation['start'], vacation['end'])
    await refresh_all_active_event_embeds()
    try:
        channel = await client.fetch_channel(vacation['channel_id'])
        message = await channel.fetch_message(vacation['message_id'])
        if message.embeds:
            embed = message.embeds[0]
            status_text = "Завершен досрочно" if early else "Завершен по истечению срока"
            for i, field in enumerate(embed.fields):
                if field.name == FIELD_STATUS:
                    embed.set_field_at(i, name=FIELD_STATUS, value=status_text, inline=False)
                    break
                elif field.name == FIELD_PERIOD:
                    embed.set_field_at(i, name=FIELD_PERIOD, value=format_vacation_period(vacation['start'], vacation['end']), inline=False)
            embed.color = discord.Color.red() if early else discord.Color.greyple()
            await message.edit(embed=embed, view=None)
    except Exception:
        pass
    await interaction.followup.send(f"✅ Отпуск {nickname} закрыт.", ephemeral=True)


async def show_vacation_list(interaction):
    vacations = read_json(VACATIONS_FILE, {})
    active = {k: v for k, v in vacations.items() if v.get('status') == 'active'}
    pending = {k: v for k, v in vacations.items() if v.get('status') == 'pending'}
    if not active and not pending:
        await interaction.response.send_message(es("🏖️ Нет отпусков"), ephemeral=True)
        return
    text = ""
    if pending:
        text += es("⏳ **Ожидают утверждения:**\n\n")
        for nickname, data in pending.items():
            start = datetime.fromisoformat(data['start']).strftime('%d.%m.%Y')
            end = datetime.fromisoformat(data['end']).strftime('%d.%m.%Y')
            text += f"**{nickname}**: {start} - {end}\n"
            text += f"Причина: {data.get('reason', 'Не указана')}\n\n"
    if active:
        text += es("✅ **Активные отпуска:**\n\n")
        for nickname, data in active.items():
            start = datetime.fromisoformat(data['start']).strftime('%d.%m.%Y')
            end = datetime.fromisoformat(data['end']).strftime('%d.%m.%Y')
            text += f"**{nickname}**: {start} - {end}\n"
            text += f"Причина: {data.get('reason', 'Не указана')}\n\n"
    await interaction.response.send_message(text, ephemeral=True)


async def check_expired_vacations():
    """Автоматически закрывает отпуска с истёкшим сроком.

    ВАЖНО: раньше функция мутировала снимок 'vacations', прочитанный В
    НАЧАЛЕ, и сохраняла его ЦЕЛИКОМ уже ПОСЛЕ цикла с несколькими сетевыми
    await'ами на каждый истёкший отпуск (обновление роли, fetch_channel,
    fetch_message, edit embed'а, отправка DM/сообщения в ветку). За это
    время параллельно поданный новый отпуск того же файла (например, через
    handle_vacation_request) БЕССЛЕДНО ЗАТИРАЛСЯ финальным save_json.
    Теперь: все сетевые side-effects выполняются по копии данных, а запись
    в файл идёт под локом с ПОВТОРНЫМ чтением и точечным переносом только
    полей закрытых отпусков — со сверкой поля 'start', чтобы случайно не
    закрыть НОВЫЙ отпуск того же бойца, поданный за это время."""
    vacations = load_json(VACATIONS_FILE, {})
    current_date = datetime.now(MSK).date()
    closed_nicknames = []

    for nickname, data in vacations.items():
        if data.get('status') != 'active':
            continue
        try:
            end_date = datetime.fromisoformat(data['end']).date()
            if end_date >= current_date:
                continue

            closed_at = datetime.now(MSK).isoformat()
            closed_nicknames.append((nickname, data.get('start'), data.get('end'), closed_at))

            member = await find_member_by_nickname(nickname)
            if member:
                await update_vacation_role(member, False)
            if data.get('message_id') and data.get('channel_id'):
                try:
                    channel = await client.fetch_channel(data['channel_id'])
                    message = await channel.fetch_message(data['message_id'])
                    if message.embeds:
                        embed = message.embeds[0]
                        for i, field in enumerate(embed.fields):
                            if field.name == es("ℹ️ Статус"):
                                embed.set_field_at(i, name=es("ℹ️ Статус"), value="Завершен по истечению срока", inline=False)
                            elif field.name == es("📅 Период"):
                                embed.set_field_at(i, name=es("📅 Период"), value=format_vacation_period(data['start'], data['end']), inline=False)
                        embed.color = discord.Color.greyple()
                        await message.edit(embed=embed, view=None)
                except Exception:
                    pass
            print(f"✅ Отпуск {nickname} автоматически закрыт (истёк срок)")
            await send_vacation_return_message(nickname)
        except Exception:
            pass

    actually_closed_periods = []
    if closed_nicknames:
        async with _vacations_write_lock:
            fresh_vacations = load_json(VACATIONS_FILE, {})
            for nickname, expected_start, expected_end, closed_at in closed_nicknames:
                fresh_data = fresh_vacations.get(nickname)
                if fresh_data is None:
                    continue
                if fresh_data.get('start') != expected_start:
                    continue
                if fresh_data.get('status') != 'active':
                    continue
                fresh_data['status'] = 'ended_scheduled'
                fresh_data['closed_at'] = closed_at
                fresh_data['closed_by'] = 'Система (автоматически)'
                actually_closed_periods.append((expected_start, expected_end))
            save_json(VACATIONS_FILE, fresh_vacations)

    # Пересчитываем embed'ы мероприятий (любого статуса), попавших в период
    # каждого фактически закрытого отпуска — та же логика, что и при
    # ручном закрытии (см. close_vacation), но для автоматического истечения срока.
    for start_iso, end_iso in actually_closed_periods:
        await refresh_event_embeds_overlapping_period(start_iso, end_iso)
    if actually_closed_periods:
        await refresh_all_active_event_embeds()


async def check_vacation_ending_soon():
    """Отправляет напоминание бойцу за сутки до окончания его отпуска (один раз).

    Та же защита, что и в check_expired_vacations: сетевые операции (DM,
    сообщение в ветку) выполняются по копии, а запись флага
    'ending_reminder_sent' идёт под локом с повторным чтением и сверкой
    'start' — иначе финальный save_json целиком мог бы затереть параллельно
    изменённые записи других отпусков (в т.ч. новый отпуск того же бойца)."""
    vacations = load_json(VACATIONS_FILE, {})
    current_time = datetime.now(MSK)
    reminded_nicknames = []

    for nickname, data in vacations.items():
        if data.get('status') != 'active':
            continue
        if data.get('ending_reminder_sent'):
            continue
        try:
            end_date = datetime.fromisoformat(data['end']).date()
            end_of_day = MSK.localize(datetime.combine(end_date, datetime.min.time())) + timedelta(hours=23, minutes=59)
            time_left = end_of_day - current_time
            if not (timedelta(0) <= time_left <= timedelta(hours=24)):
                continue

            member = await find_member_by_nickname(nickname)
            reminder_text = (
                es("🏖️ **Напоминание об отпуске**\n\n") +
                f"Ваш отпуск заканчивается завтра, {end_date.strftime('%d.%m.%Y')}.\n\n" +
                "Если вам нужно продлить отпуск, создайте новый рапорт, а если не нужно, то с возвращением в ряды!."
            )
            sent = False
            if member:
                try:
                    await member.send(reminder_text)
                    sent = True
                except Exception:
                    pass
            if not sent and data.get('thread_id'):
                try:
                    thread = await client.fetch_channel(data['thread_id'])
                    mention = member.mention if member else f"**{nickname}**"
                    await thread.send(f"{mention}\n\n" + reminder_text)
                except Exception:
                    pass

            reminded_nicknames.append((nickname, data.get('start')))
        except Exception:
            continue

    if reminded_nicknames:
        async with _vacations_write_lock:
            fresh_vacations = load_json(VACATIONS_FILE, {})
            for nickname, expected_start in reminded_nicknames:
                fresh_data = fresh_vacations.get(nickname)
                if fresh_data is None:
                    continue
                if fresh_data.get('start') != expected_start:
                    continue
                fresh_data['ending_reminder_sent'] = True
            save_json(VACATIONS_FILE, fresh_vacations)

def _vacation_phase(start_iso: str, end_iso: str, now: datetime) -> str:
    """Фаза отпуска — те же сравнения, что и в format_vacation_period."""
    start = datetime.fromisoformat(start_iso)
    end = datetime.fromisoformat(end_iso)
    if start.tzinfo is None:
        start = MSK.localize(start)
    if end.tzinfo is None:
        end = MSK.localize(end)
    if now < start:
        return 'before'
    if now <= end:
        return 'during'
    return 'after'


async def refresh_vacation_period_fields():
    """Обновляет поле 'Период' в сообщениях активных и ожидающих отпусков при
    смене фазы (до начала / идёт / закончился), чтобы 'Начнется: ... назад'
    само менялось на 'Закончится: через N дней'."""
    vacations = read_json(VACATIONS_FILE, {})
    now = datetime.now(MSK)
    processed = []  # (nickname, expected_start, phase)

    for nickname, data in vacations.items():
        if data.get('status') not in ('active', 'pending'):
            continue
        if data.get('status') == 'pending':
            target_message_id = data.get('approval_message_id') or data.get('message_id')
            target_channel_id = data.get('approval_channel_id') or data.get('channel_id')
        else:
            target_message_id = data.get('message_id')
            target_channel_id = data.get('channel_id')
        if not target_message_id or not target_channel_id:
            continue
        try:
            phase = _vacation_phase(data['start'], data['end'], now)
        except Exception:
            continue
        if data.get('rendered_period_phase') == phase:
            continue
        try:
            channel = await client.fetch_channel(target_channel_id)
            message = await channel.fetch_message(target_message_id)
            if message.embeds:
                embed = message.embeds[0]
                for i, field in enumerate(embed.fields):
                    if field.name == FIELD_PERIOD:
                        embed.set_field_at(i, name=FIELD_PERIOD,
                                           value=format_vacation_period(data['start'], data['end']), inline=False)
                        break
                await message.edit(embed=embed)
            await asyncio.sleep(0.4)
        except discord.NotFound:
            pass  # сообщение удалено — фазу всё равно запоминаем, чтобы не дёргать API вечно
        except Exception as e:
            print(f"⚠️ Не удалось обновить период отпуска {nickname}: {e}")
            continue
        processed.append((nickname, data.get('start'), phase))

    if processed:
        async with _vacations_write_lock:
            fresh = load_json(VACATIONS_FILE, {})
            for nickname, expected_start, phase in processed:
                entry = fresh.get(nickname)
                if entry is not None and entry.get('start') == expected_start:
                    entry['rendered_period_phase'] = phase
            save_json(VACATIONS_FILE, fresh)

async def send_vacation_return_message(nickname):
    """Отправляет бойцу сообщение о том, что его отпуск завершён — с возвращением в ряды."""
    vacations = load_json(VACATIONS_FILE, {})
    data = vacations.get(nickname, {})
    member = await find_member_by_nickname(nickname)
    text = es("🏖️ **Напоминание об отпуске!**\n\n") + "Ваш отпуск завершён. Рады видеть вас снова в строю!"
    sent = False
    if member:
        try:
            await member.send(text)
            sent = True
        except Exception:
            pass
    if not sent and data.get('thread_id'):
        try:
            thread = await client.fetch_channel(data['thread_id'])
            mention = member.mention if member else f"**{nickname}**"
            await thread.send(f"{mention}\n\n" + text)
        except Exception:
            pass


# ============== ФУНКЦИИ МЕРОПРИЯТИЙ ==============

async def handle_event_response(interaction, event_id, response_type):
    # Interaction уже подтверждён в on_accept_button/on_decline_button.
    events = read_json(EVENTS_FILE, {})
    event = events.get(event_id)
    if not event:
        await interaction.followup.send(es("❌ Мероприятие не найдено!"), ephemeral=True)
        return
    if event.get('status', 'active') != 'active':
        await interaction.followup.send(es("⛔ Мероприятие отменено или уже завершено. Отметки не принимаются!"), ephemeral=True)
        return

    nickname = interaction.user.display_name
    event_title = clean_event_title(event.get('title', 'мероприятие'))
    if not member_has_event_required_role(interaction.user, event):
        await interaction.followup.send(get_event_role_requirement_message(event), ephemeral=True)
        return

    current_date = datetime.now(MSK)
    event_start = datetime.fromtimestamp(event['start_time'], MSK)
    event_end = datetime.fromtimestamp(event['end_time'], MSK)
    if current_date >= event_end:
        await interaction.followup.send(es("⛔ Мероприятие уже завершено. Отметки больше не принимаются!"), ephemeral=True)
        return
    if current_date >= event_start:
        await interaction.followup.send(es("⛔ Мероприятие уже началось. Изменять отметки можно только до его начала!"), ephemeral=True)
        return

    # Список клана при необходимости обновляется вне event loop (внутри функции — executor).
    if USE_FIREBASE_BACKEND:
        clan_members = await load_clan_members_from_firebase()
        if nickname not in clan_members:
            await interaction.followup.send(
                es("⛔ Вы не найдены в списке клана. Обратитесь к командованию, чтобы отметиться."),
                ephemeral=True
            )
            return

    if is_on_vacation_dynamic(nickname, event_start):
        await interaction.followup.send(es(VACATION_MARK_NOTICE), ephemeral=True)
        return

    result_message = None
    did_change = False
    is_rotational = event_is_rotational(event)

    async with _events_write_lock:
        fresh_events = load_json(EVENTS_FILE, {})
        fresh_event = fresh_events.get(event_id)
        if fresh_event is None:
            result_message = es("❌ Мероприятие не найдено!")
        elif fresh_event.get('status', 'active') != 'active':
            result_message = es("⛔ Мероприятие отменено или уже завершено. Отметки не принимаются!")
        else:
            fresh_now = datetime.now(MSK)
            fresh_start = datetime.fromtimestamp(fresh_event['start_time'], MSK)
            fresh_end = datetime.fromtimestamp(fresh_event['end_time'], MSK)
            if fresh_now >= fresh_end:
                result_message = es("⛔ Мероприятие уже завершено. Отметки больше не принимаются!")
            elif fresh_now >= fresh_start:
                result_message = es("⛔ Мероприятие уже началось. Изменять отметки можно только до его начала!")
            else:
                fresh_event.setdefault('accepted', {})
                fresh_event.setdefault('declined', {})
                fresh_event.setdefault('mark_times', {})
                fresh_event.setdefault('mark_states', {})

                previous_state = fresh_event['mark_states'].get(nickname)
                if previous_state not in ('accept', 'decline'):
                    if nickname in fresh_event['accepted']:
                        previous_state = 'accept'
                    elif nickname in fresh_event['declined']:
                        previous_state = 'decline'
                    else:
                        previous_state = None

                new_state = 'accept' if response_type == 'accept' else 'decline'
                same_state = previous_state == new_state
                optional_decline_not_tracked = (
                    new_state == 'decline'
                    and not fresh_event.get('mandatory', True)
                    and not TRACK_DECLINED_MARKS_FOR_OPTIONAL_EVENTS
                )

                if same_state:
                    state_label = 'Приду' if new_state == 'accept' else 'Не приду'
                    result_message = es(
                        f"ℹ️ Вы уже отмечались как «{state_label}» на мероприятие «{event_title}». "
                        "Текущая отметка не изменена."
                    )
                else:
                    # Любая смена решения считается новой отметкой: обновляем
                    # timestamp, чтобы участник переходил в конец своего списка
                    # и заново проверялся как поздно отметившийся.
                    now_ts = fresh_now.timestamp()
                    fresh_event['mark_times'][nickname] = now_ts
                    fresh_event['mark_states'][nickname] = new_state

                    if new_state == 'accept':
                        fresh_event['accepted'][nickname] = True
                        fresh_event['declined'].pop(nickname, None)
                        state_label = 'Приду'
                    else:
                        fresh_event['accepted'].pop(nickname, None)
                        if optional_decline_not_tracked:
                            # Состояние запоминаем для понятного ответа при повторном
                            # нажатии, но публичный список отказавшихся для
                            # необязательных мероприятий остаётся отключённым.
                            fresh_event['declined'].pop(nickname, None)
                        else:
                            fresh_event['declined'][nickname] = True
                        state_label = 'Не приду'

                    save_json(EVENTS_FILE, fresh_events)
                    did_change = True

                    if previous_state is None:
                        if new_state == 'accept':
                            result_message = es(
                                f"ℹ️ Вы записались на мероприятие «{event_title}». "
                                "Ваша отметка сохранена."
                            )
                        elif optional_decline_not_tracked:
                            result_message = es(
                                f"ℹ️ Вы указали, что не придёте на мероприятие «{event_title}». "
                                "Поскольку отметки необязательны, список отказавшихся не ведётся."
                            )
                        else:
                            result_message = es(
                                f"ℹ️ Вы отметились, что не придёте на мероприятие «{event_title}». "
                                "Ваша отметка сохранена."
                            )
                    else:
                        if optional_decline_not_tracked:
                            suffix = " Список отказавшихся на необязательных мероприятиях не ведётся."
                        else:
                            suffix = ""
                        result_message = es(
                            f"ℹ️ Вы изменили своё решение по мероприятию «{event_title}»: "
                            f"теперь ваша отметка — «{state_label}».{suffix}"
                        )

    if result_message:
        await interaction.followup.send(result_message, ephemeral=True)

    # Не гоняем пересборку всех embed'ов при повторном клике без изменения.
    # Неротационное мероприятие не влияет на очередь ожидаемых командиров:
    # обновляем только его пост; ротационное — все активные, т.к. пары
    # командиров будущих игр зависят от предыдущих отметок.
    if did_change:
        if is_rotational:
            await refresh_all_active_event_embeds()
        else:
            embed_refresher.schedule(event_id)


async def open_edit_modal(interaction, event_id, image_key=None, event_type=None, num_games=None, mandatory=None):
    events = load_json(EVENTS_FILE, {})
    if event_id not in events:
        await interaction.response.send_message(es("❌ Мероприятие не найдено!"), ephemeral=True)
        return
    event = events[event_id]
    if event_type is None or event_type == '__keep__':
        event_type = event.get('event_type')  # None для старых документов — сохраняем их без миграции
    if image_key is None or image_key == "__keep__":
        image_key = event.get('image_key', 'none')
    elif event_type in EVENT_TYPE_CONFIG:
        image_key = get_event_type_image_key(event_type)
    if num_games is None:
        num_games = event.get('num_games', 0)
    if mandatory is None:
        mandatory = event.get('mandatory', True)

    start_dt = datetime.fromtimestamp(event['start_time'], MSK)
    end_dt = datetime.fromtimestamp(event['end_time'], MSK)
    await interaction.response.send_modal(EventEditModal(
        event_id=event_id,
        current_title=clean_event_title(event['title']),
        current_description=event['description'],
        current_date=start_dt.strftime("%d.%m.%Y"),
        current_start_time=start_dt.strftime("%H:%M"),
        current_end_time=end_dt.strftime("%H:%M"),
        image_key=image_key, event_type=event_type, num_games=num_games, mandatory=mandatory
    ))


async def update_event(event_id, title, description, start_time, end_time, image_key=None, event_type=None, num_games=None, mandatory=None):
    async with _events_write_lock:
        events = load_json(EVENTS_FILE, {})
        if event_id not in events:
            return
        event = events[event_id]

        old_start_time = event.get('start_time')
        new_start_time = int(start_time.timestamp())

        event['title'] = title
        event['description'] = description
        event['start_time'] = new_start_time
        event['end_time'] = int(end_time.timestamp())
        became_active_again = (event.get('status') == 'completed' and event['end_time'] > int(datetime.now(MSK).timestamp()))
        if became_active_again:
            event['status'] = 'active'
            event['discipline_processed'] = False
        if event_type in EVENT_TYPE_CONFIG:
            event['event_type'] = event_type
            event['image_key'] = get_event_type_image_key(event_type)
            event['marks_hidden_experiment'] = _compute_marks_hidden_eligibility(
                event['image_key'], datetime.fromtimestamp(event['start_time'], MSK), event_type
            )
        elif image_key is not None:
            event['image_key'] = image_key
        if num_games is not None:
            event['num_games'] = num_games
        if mandatory is not None:
            event['mandatory'] = mandatory
        if (event.get('image_key') in ALWAYS_OPTIONAL_MARKS_IMAGE_KEYS
                or EVENT_TYPE_CONFIG.get(event.get('event_type'), {}).get('always_optional')):
            event['mandatory'] = False

        # Сбрасываем флаги напоминаний ТОЛЬКО если реально изменилось
        # время начала мероприятия — раньше флаги сбрасывались при ЛЮБОЙ
        # правке (например, исправление опечатки в описании за час до
        # старта), из-за чего уже отправленные напоминания рассылались
        # повторно без необходимости.
        if old_start_time != new_start_time:
            event['start_label_refreshed'] = False
            event['reminder_2days_sent'] = False
            event['reminder_1day_sent'] = False
            event['reminder_15min_sent'] = False

        save_json(EVENTS_FILE, events)

    await refresh_event_message(event_id)
    if became_active_again and event.get('thread_id'):
        try:
            thread = await client.fetch_channel(event['thread_id'])
            await unlock_and_unarchive_thread(thread)
        except Exception:
            pass

async def cancel_event_core(event_id, by_user, require_no_accepted: bool = False):
    """Общая логика отмены мероприятия (ручной и автоматической).
    by_user — имя отменившего, либо None для автоматической отмены.
    require_no_accepted=True — отменять только если мероприятие всё ещё
    активно и на него по-прежнему никто не отметился "Приду" (проверка
    ПОД локом, чтобы не отменить мероприятие, на которое кто-то успел записаться).
    Возвращает (event, None) при успехе или (None, текст_ошибки)."""
    error_msg = None
    event = None
    async with _events_write_lock:
        events = load_json(EVENTS_FILE, {})
        if event_id not in events:
            error_msg = es("❌ Мероприятие не найдено!")
        elif events[event_id].get('status') == 'cancelled':
            error_msg = es("⚠️ Мероприятие уже отменено!")
        elif require_no_accepted and (events[event_id].get('status', 'active') != 'active'
                                      or event_has_other_acceptors(events[event_id])):
            error_msg = "conditions_changed"
        else:
            event = events[event_id]
            event['status'] = 'cancelled'
            save_json(EVENTS_FILE, events)
    if error_msg:
        return None, error_msg

    await refresh_event_message(event_id)
    # Страховочное раскрытие отметок (эксперимент) при отмене
    await reveal_event_marks(event_id, 'event_cancelled_fallback')

    thread = None
    if event.get('thread_id'):
        try:
            thread = await client.fetch_channel(event['thread_id'])
            await unlock_and_unarchive_thread(thread)
            await rename_thread_if_needed(thread, desired_thread_name(event))
            msg = await thread.send(render_cancel_message(event, by_user))
            async with _events_write_lock:
                fresh_events = load_json(EVENTS_FILE, {})
                fresh_event = fresh_events.get(event_id)
                if fresh_event is not None:
                    record_thread_message(fresh_event, msg.id, 'cancelled', extra={'by_user': by_user})
                    save_json(EVENTS_FILE, fresh_events)
        except Exception as e:
            print(f"⚠️ Ошибка работы с веткой при отмене мероприятия {event_id}: {e}")

    # ИСПРАВЛЕНИЕ: раньше ветку открывали для сообщения об отмене, но
    # обратно не закрывали. Теперь она закрывается и блокируется в любом
    # случае (даже если сообщение отправить не удалось).
    if thread:
        await lock_and_archive_thread(thread)

    # Отмена убирает мероприятие из расчёта "Ожидаемого командира отделения"
    # для остальных активных мероприятий — пересчитываем их.
    await refresh_all_active_event_embeds()
    return event, None


async def cancel_event(interaction, event_id):
    """Ручная отмена: убирает кнопки Приду/Не приду, меняет статус, закрывает ветку.
    Данные НЕ удаляются — мероприятие можно активировать снова."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    event, error = await cancel_event_core(event_id, interaction.user.display_name)
    if error:
        await interaction.followup.send(error, ephemeral=True)
        return
    await interaction.followup.send(es("✅ Мероприятие отменено! Данные сохранены, его можно снова активировать."), ephemeral=True)


async def reactivate_event(interaction, event_id):
    """Возвращает отменённое мероприятие обратно в активное состояние (п.4)."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    error_msg = None
    event = None
    async with _events_write_lock:
        events = load_json(EVENTS_FILE, {})
        if event_id not in events:
            error_msg = es("❌ Мероприятие не найдено!")
        elif events[event_id].get('status') != 'cancelled':
            error_msg = es("⚠️ Мероприятие не отменено, реактивация не требуется!")
        else:
            event = events[event_id]
            event_end = datetime.fromtimestamp(event['end_time'], MSK)
            event['status'] = 'completed' if datetime.now(MSK) > event_end else 'active'
            save_json(EVENTS_FILE, events)
    if error_msg:
        await interaction.followup.send(error_msg, ephemeral=True)
        return

    await refresh_event_message(event_id)
    if event.get('thread_id'):
        try:
            thread = await client.fetch_channel(event['thread_id'])
            await unlock_and_unarchive_thread(thread)
            await rename_thread_if_needed(thread, desired_thread_name(event))
            msg = await thread.send(render_reactivate_message(event))
            # То же самое: перечитываем свежий снимок под локом перед
            # добавлением записи о сообщении — вместо записи устаревшего
            # 'events' целиком, которая могла бы затереть параллельные
            # изменения (клики, напоминания) на ДРУГИХ мероприятиях.
            async with _events_write_lock:
                fresh_events = load_json(EVENTS_FILE, {})
                fresh_event = fresh_events.get(event_id)
                if fresh_event is not None:
                    record_thread_message(fresh_event, msg.id, 'reactivated')
                    save_json(EVENTS_FILE, fresh_events)
            if event['status'] == 'completed':
                await lock_and_archive_thread(thread)
        except Exception:
            pass
    await interaction.followup.send(es("✅ Мероприятие активировано снова!"), ephemeral=True)


async def delete_event(interaction, event_id):
    """Полностью удаляет мероприятие: сообщение, ветку, явку и саму запись из базы (безвозвратно)."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    events = load_json(EVENTS_FILE, {})
    if event_id not in events:
        await interaction.followup.send(es("❌ Мероприятие не найдено!"), ephemeral=True)
        return
    event = events[event_id]
    if event.get('thread_id'):
        try:
            thread = await client.fetch_channel(event['thread_id'])
            await thread.delete()
        except Exception:
            pass
    try:
        channel = await client.fetch_channel(event['channel_id'])
        message = await channel.fetch_message(event['message_id'])
        await message.delete()
    except Exception:
        pass
    # Между первым load_json(EVENTS_FILE) в начале функции и этой точкой
    # прошло время (удаление ветки, удаление сообщения — сетевые вызовы) —
    # за это время могли произойти изменения других мероприятий. Удаляем
    # запись ИЗ СВЕЖЕГО снимка под локом, а не сохраняем устаревший 'events'
    # целиком (что затёрло бы чужие параллельные изменения).
    async with _events_write_lock:
        fresh_events = load_json(EVENTS_FILE, {})
        fresh_events.pop(event_id, None)
        save_json(EVENTS_FILE, fresh_events)

    async with _attendance_write_lock:
        attendance = load_json(ATTENDANCE_FILE, {})
        if event_id in attendance:
            del attendance[event_id]
            save_json(ATTENDANCE_FILE, attendance)

    await interaction.followup.send(es("🗑️ Мероприятие полностью удалено!"), ephemeral=True)


_STATUS_TITLE_PREFIXES = ("Завершено. ", "Отменено. ")
WEEKDAY_NAMES_BY_INDEX = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]


def get_weekday_name(start_time_epoch: int) -> str:
    """День недели мероприятия, вычисленный по его дате начала (МСК)."""
    dt = datetime.fromtimestamp(start_time_epoch, MSK)
    return WEEKDAY_NAMES_BY_INDEX[dt.weekday()]


def clean_event_title(title: str) -> str:
    """Убирает из НАЧАЛА названия все динамически добавляемые префиксы —
    и статус ('Завершено. ', 'Отменено. '), и день недели ('Суббота. ' и т.д.) —
    если они там случайно оказались (например, из старых данных, где день
    недели или статус были вписаны вручную прямо в название). В базе данных
    хранится ТОЛЬКО чистое название, без этих префиксов — они добавляются
    исключительно при отображении (см. build_display_title)."""
    if not title:
        return title
    prefixes = list(_STATUS_TITLE_PREFIXES) + [f"{day}. " for day in WEEKDAY_NAMES_BY_INDEX]
    changed = True
    while changed:
        changed = False
        for prefix in prefixes:
            if title.startswith(prefix):
                title = title[len(prefix):]
                changed = True
    return title


def build_display_title(event: dict) -> str:
    """Итоговое отображаемое название: '{Статус. }{День недели. }{Чистое название}'.
    День недели присутствует ВСЕГДА (даже при отмене/завершении), статус — только
    когда применим. Используется в embed, названии ветки и списке мероприятий —
    единая точка формирования, чтобы везде было гарантированно одинаково."""
    status = event.get('status', 'active')
    if status == 'cancelled':
        title_prefix = 'Отменено. '
    elif status == 'completed':
        title_prefix = 'Завершено. '
    else:
        title_prefix = ''
    weekday_name = get_weekday_name(event['start_time'])
    return f"{title_prefix}{weekday_name}. {clean_event_title(event['title'])}"

def event_uses_list_submission(event: dict) -> bool:
    """Мероприятие участвует в эксперименте и имеет правило подачи списка."""
    return (EXPERIMENT_HIDE_MARKS_ENABLED
            and bool(event.get('marks_hidden_experiment'))
            and get_list_submission_deadline(event) is not None)


def is_late_mark(event: dict, nickname: str) -> bool:
    """True, если отметка (Приду или Не приду) поставлена ПОСЛЕ срока подачи списка.
    У отметок, поставленных до этого патча, времени нет — они поздними не считаются."""
    if not event_uses_list_submission(event):
        return False
    mark_ts = (event.get('mark_times') or {}).get(nickname)
    if mark_ts is None:
        return False
    deadline_ts = get_list_submission_deadline(event).timestamp()
    created_at = event.get('created_at')
    if created_at is not None and created_at >= deadline_ts:
        return False  # мероприятие создано уже после срока подачи: «поздних» отметок не бывает
    return mark_ts >= deadline_ts


def format_name_for_marks(event: dict, nickname: str) -> str:
    """Поздняя отметка: курсив и звёздочка после ника. Остальные — как есть."""
    if is_late_mark(event, nickname):
        return f"*{discord.utils.escape_markdown(nickname)}*\\*"
    return nickname


def sort_event_marked_nicknames(event: dict, nicknames) -> list:
    """Сортирует отметившихся по времени ПОСЛЕДНЕЙ актуальной отметки.
    У старых записей без timestamp значение считается нулевым — они остаются
    в начале и не получают ложную пометку о позднем ответе."""
    mark_times = event.get('mark_times') or {}
    indexed = list(enumerate(nicknames))
    def sort_key(pair):
        original_index, nickname = pair
        raw_time = mark_times.get(nickname, 0)
        try:
            timestamp = float(raw_time or 0)
        except (TypeError, ValueError):
            timestamp = 0.0
        return timestamp, original_index
    return [nickname for _, nickname in sorted(indexed, key=sort_key)]

# Новые заголовки списка «Не отметились» применяются только к мероприятиям,
# которые начинаются с этой даты включительно. У более старых остаётся «Не отметились».
UNMARKED_TITLE_CUTOFF = MSK.localize(datetime(2026, 10, 12, 0, 0, 0))


def get_unmarked_field_title(event: dict, now: datetime = None) -> str:
    """Заголовок поля «Не отметились» для мероприятий с подачей списка."""
    base = "❓ Не отметились"
    if not event_uses_list_submission(event):
        return base
    try:
        event_start = datetime.fromtimestamp(event['start_time'], MSK)
    except Exception:
        return base
    if event_start < UNMARKED_TITLE_CUTOFF:
        return base  # старые мероприятия не трогаем

    status = event.get('status', 'active')
    if status in ('completed', 'cancelled'):
        return "❓ Не отметились даже после подачи списка"

    now = now or datetime.now(MSK)
    deadline = get_list_submission_deadline(event)
    if deadline is not None and now >= deadline:
        return "❓ Не отметились ко времени подачи списка"

    # Список раскрыт раньше срока подачи (например, по кнопке «Моды») —
    # слов «ко времени подачи» ещё рано, оставляем обычный заголовок.
    return base

async def build_event_embed(event_id: str) -> discord.Embed:
    events = load_json(EVENTS_FILE, {})
    event = events[event_id]
    current_date = datetime.now(MSK)
    event_start_dt = datetime.fromtimestamp(event['start_time'], MSK)

    # Отпуска считаем НА ДАТУ МЕРОПРИЯТИЯ, а не на «сейчас».
    # Для прошедших мероприятий это единственный корректный вариант: иначе
    # боец, бывший тогда в отпуске, задним числом попадает в «Не отметились».
    # Для будущих — тоже правильнее: тот, кто уйдёт в отпуск до старта,
    # не должен получать пинги и взыскания за это мероприятие.
    vacation_set = build_vacation_set_for_date(load_json(VACATIONS_FILE, {}), event_start_dt)

    active_members = await get_active_members(
        event_start_dt, registered_before=event_start_dt, vacation_set=vacation_set, event=event
    )
    accepted = await filter_event_eligible_nicknames(event.get('accepted', {}).keys(), event)
    if event.get('mandatory', True) or TRACK_DECLINED_MARKS_FOR_OPTIONAL_EVENTS:
        declined = await filter_event_eligible_nicknames(event.get('declined', {}).keys(), event)
    else:
        declined = []  # необязательные мероприятия не ведут список отказавшихся
    accepted = sort_event_marked_nicknames(event, accepted)
    declined = sort_event_marked_nicknames(event, declined)
    unmarked = [m for m in active_members if m not in accepted and m not in declined]

    status = event.get('status', 'active')
    embed_color = event.get('color', 15844367)
    if status == 'cancelled':
        embed_color = discord.Color.dark_grey().value
    elif status == 'completed':
        embed_color = discord.Color.greyple().value

    embed = discord.Embed(
        title=build_display_title(event),
        description=event.get('description', ''),
        color=embed_color
    )
    # === ЧИСЛО МАТЧЕЙ ===
    num_games = event.get('num_games', 0)
    if num_games and num_games > 0:
        games_word = pluralize_games(num_games)
        embed.add_field(name=es("🎮 Плановые матчи"), value=f"Запланировано: {num_games} {games_word}", inline=False)
    elif event.get('created_by_discord_id') is None:
        # Для мероприятий игроков (канцелярия) строки про матчи нет совсем:
        # у них матчей не бывает и изменить это нельзя.
        embed.add_field(name=es("🎮 Плановые матчи"), value="Матчи на мероприятии не запланированы", inline=False)

    # === ОБЯЗАТЕЛЬНОСТЬ ОТМЕТОК ===
    if event.get('mandatory', True):
        embed.add_field(name=es("📌 Отметки"), value="Обязательны для всех бойцов", inline=False)
    else:
        embed.add_field(name=es("📌 Отметки"), value="Необязательны", inline=False)

    # === ВРЕМЯ ===
    start_ts = int(event['start_time'])
    end_ts = int(event['end_time'])
    event_end = datetime.fromtimestamp(end_ts, MSK)

    time_value = f"Дата: <t:{start_ts}:F> - <t:{end_ts}:t>"
    # Строка "Начнётся/Началось" убирается при отмене/завершении
    if status == 'active' and current_date <= event_end:
        if current_date < event_start_dt:
            time_value += f"\nНачнется: <t:{start_ts}:R>"
        else:
            time_value += f"\nНачалось: <t:{start_ts}:R>"

    # === ОТВЕТСТВЕННЫЙ ЗА МЕРОПРИЯТИЕ (только для мероприятий игроков) ===
    creator_id = event.get('created_by_discord_id')
    if creator_id is not None:
        creator_member = member_index.guild.get_member(creator_id) if member_index.guild else None
        creator_value = creator_member.mention if creator_member else f"<@{creator_id}>"
        embed.add_field(name=es("🪖 Ответственный за мероприятие"), value=creator_value, inline=False)

    # === ОЖИДАЕМЫЙ КОМАНДИР ОТДЕЛЕНИЯ (только ротационные типы) ===
    if status == 'active' and event_has_expected_commander(event):
        expected_commanders = await compute_expected_squad_commanders()
        expected_pair = expected_commanders.get(event_id, [])

        # Всегда показываем две позиции с фиксированными подписями.
        # Количество матчей/отделений на подписи не влияет.
        first_role_label = "основной КО / КО отделения #1"
        second_role_label = "заместитель / КО отделения #2"

        async def format_expected_commander(nickname, role_label):
            if not nickname:
                return f"Не определён ({role_label})"
            member = await find_member_by_nickname(nickname)
            # Discord-упоминание строится только по Discord Member.id.
            # Если участника не удалось сопоставить с ником, не подставляем
            # Firebase UID: это другой идентификатор, а не Discord user ID.
            mention = member.mention if member else f"**{nickname}**"
            return f"{mention} ({role_label})"

        commander_value = await format_expected_commander(
            expected_pair[0] if expected_pair else None, first_role_label
        )
        deputy_value = await format_expected_commander(
            expected_pair[1] if len(expected_pair) > 1 else None, second_role_label
        )
        embed.add_field(
            name=es("🪖 Ожидаемый командир отделения"),
            value=f"{commander_value}\n{deputy_value}",
            inline=False
        )

    embed.add_field(name=es("⏰ Время"), value=time_value, inline=False)

    def add_names_field(name_prefix: str, names: list, inline: bool):
        """Добавляет поле со списком имён, разбивая на несколько полей
        (…(1/2), (2/2)…), если длина превышает лимит Discord в 1024 символа."""
        if not names:
            return
        chunks = []
        current_chunk = []
        current_len = 0
        for name in names:
            line_len = len(name) + 1  # +1 на перевод строки
            if current_chunk and current_len + line_len > 1000:  # запас от лимита 1024
                chunks.append(current_chunk)
                current_chunk = []
                current_len = 0
            current_chunk.append(name)
            current_len += line_len
        if current_chunk:
            chunks.append(current_chunk)

        total_parts = len(chunks)
        for idx, chunk in enumerate(chunks, start=1):
            suffix = f" ({idx}/{total_parts})" if total_parts > 1 else ""
            field_name = es(f"{name_prefix} ({len(names)}){suffix}")
            embed.add_field(name=field_name, value=">>> " + "\n".join(chunk), inline=inline)

    if not is_marks_hidden_for_event(event):
        # Пока список скрыт, в embed не выводится ни список участников, ни
        # поясняющая заглушка. Кнопка «Отметки» остаётся доступной отдельно.

        # Поздние отметки (первая отметка поставлена после срока подачи списка):
        # курсив + звёздочка после ника. Только в «Придут» и «Не придут».
        accepted_view = [format_name_for_marks(event, n) for n in accepted]
        declined_view = [format_name_for_marks(event, n) for n in declined]

        add_names_field("✅ Придут", accepted_view, inline=True)
        add_names_field("❌ Не придут", declined_view, inline=True)

        # Список «Не отметились» постоянно скрыт для мероприятий с необязательными
        # отметками (mandatory=False): данные считаются и хранятся, но не показываются.
        # Названия без курсива и звёздочек.
        if event.get('mandatory', True):
            add_names_field(get_unmarked_field_title(event), unmarked, inline=False)

        # Текст о поздних отметках выводим в footer — Discord размещает его
        # под изображением embed'а, а не среди основных полей.
        late_accepted = any(is_late_mark(event, n) for n in accepted)
        late_declined = any(is_late_mark(event, n) for n in declined)
        if late_accepted:
            late_marks_footer = "* - отметки, оставленные слишком поздно - после подачи списка; может не хватить места на мероприятии"
        elif late_declined:
            late_marks_footer = "* - отметки, оставленные слишком поздно - после подачи списка"
        else:
            late_marks_footer = None
    else:
        late_marks_footer = None

    image_key = event.get('image_key', 'none')
    filename, image_path = get_image_info(image_key)
    if filename and image_path:
        embed.set_image(url=f'attachment://{filename}')

    if late_marks_footer:
        embed.set_footer(text=late_marks_footer)

    # Предохранитель: Discord отклоняет embed с более чем 25 полями.
    if len(embed.fields) > 24:
        while len(embed.fields) > 24:
            embed.remove_field(len(embed.fields) - 1)
        embed.add_field(
            name=es("⚠️ Внимание"),
            value="Список участников слишком велик для отображения полностью. Обратитесь к администрации.",
            inline=False
        )

    return embed

async def get_or_create_thread(event, event_id, title):
    if event.get('thread_id'):
        try:
            return await client.fetch_channel(event['thread_id'])
        except Exception:
            pass
    try:
        channel = await client.fetch_channel(event['channel_id'])
        message = await channel.fetch_message(event['message_id'])
        thread = await message.create_thread(name=desired_thread_name(event))

        # Между началом функции (проверка event.get('thread_id')) и этой
        # точкой был await create_thread — за это время ДРУГОЙ параллельный
        # вызов get_or_create_thread для ЭТОГО ЖЕ мероприятия (например,
        # check_event_reminders для напоминания за сутки и за 15 минут
        # почти одновременно, или дисциплина + reminders) мог уже создать
        # свою ветку и записать thread_id. Проверяем под локом: если это
        # так — используем УЖЕ СУЩЕСТВУЮЩУЮ ветку, а свою (только что
        # созданную) удаляем, чтобы не плодить дубликаты.
        async with _events_write_lock:
            events = load_json(EVENTS_FILE, {})
            target = events.get(event_id)
            if target is None:
                return thread
            existing_thread_id = target.get('thread_id')
            if existing_thread_id and existing_thread_id != thread.id:
                try:
                    await thread.delete()
                except Exception:
                    pass
                try:
                    return await client.fetch_channel(existing_thread_id)
                except Exception:
                    return None
            target['thread_id'] = thread.id
            save_json(EVENTS_FILE, events)
        return thread
    except Exception:
        return None


async def create_event(title, description, start_time, end_time, image_key='none', event_type=None, num_games=0, color=15844367,
                        mandatory=True, weekly_id=None, week_key=None, created_by_discord_id=None):
    event_id = str(uuid.uuid4())
    if event_type in EVENT_TYPE_CONFIG:
        image_key = get_event_type_image_key(event_type)
    else:
        event_type = get_event_type_key(image_key)
    if image_key in ALWAYS_OPTIONAL_MARKS_IMAGE_KEYS or EVENT_TYPE_CONFIG.get(event_type, {}).get('always_optional'):
        mandatory = False  # Tactical Shift: отметки всегда необязательны
    events = load_json(EVENTS_FILE, {})
    events[event_id] = {
        'title': title, 'description': description,
        'start_time': int(start_time.timestamp()), 'end_time': int(end_time.timestamp()),
        'accepted': {}, 'declined': {}, 'mark_times': {}, 'mark_states': {},
        'image_key': image_key, 'event_type': event_type, 'num_games': num_games, 'color': color,
        'channel_id': EVENTS_CHANNEL_ID, 'message_id': None, 'thread_id': None,
        'reminder_2days_sent': False, 'reminder_1day_sent': False, 'reminder_15min_sent': False,
        'status': 'active',
        'mandatory': mandatory,
        'created_at': int(datetime.now(MSK).timestamp()),
        'weekly_id': weekly_id,   # используется для идемпотентности catch-up (см. post_weekly_events)
        'week_key': week_key,
        # None — мероприятие создано командованием/шаблоном (управлять могут
        # только ADMIN_USER_IDS). Discord user ID — мероприятие создано
        # игроком через "🔵канцелярия-arma" (см. user_can_manage_event).
        'created_by_discord_id': created_by_discord_id,
        # Зафиксировано НАВСЕГДА в момент создания — см. is_marks_hidden_for_event.
        'marks_hidden_experiment': _compute_marks_hidden_eligibility(image_key, start_time, event_type),
    }
    save_json(EVENTS_FILE, events)
    try:
        channel = await client.fetch_channel(EVENTS_CHANNEL_ID)
        guild = channel.guild
        embed = await build_event_embed(event_id)
        view = build_event_view(events[event_id], event_id)
        filename, path = get_image_info(image_key)
        if filename and path:
            message = await channel.send(embed=embed, view=view, file=discord.File(path, filename=filename))
        else:
            message = await channel.send(embed=embed, view=view)
        events[event_id]['message_id'] = message.id
        thread = await message.create_thread(name=desired_thread_name(events[event_id]))
        events[event_id]['thread_id'] = thread.id
        # Отпуска — на дату НАЧАЛА мероприятия, а не на момент создания.
        # Так анонс получают ровно те, кто будет доступен к старту: боец,
        # уходящий в отпуск раньше, пинг не получит, а тот, кто к старту
        # вернётся из отпуска, — получит. Это же согласует состав анонса
        # со списком «Не отметились» в embed, который тоже считается
        # по event_start_dt.
        mention_block = await get_all_active_members_mentions(start_time, event=events[event_id])
        announcement_msg = await thread.send(render_announcement_message(mention_block))
        record_thread_message(events[event_id], announcement_msg.id, 'announcement', mention_block=mention_block)

        # ВАЖНО: между первым save_json (черновик с message_id=None) и этой
        # точкой прошло несколько секунд (fetch_channel, build_event_embed —
        # внутри тоже читает roster/отпуска/очередь, channel.send,
        # create_thread, get_all_active_members_mentions — 26+ lookup'ов,
        # thread.send). Если за это время кто-то отметился на ДРУГОМ
        # мероприятии — раньше этот save_json(EVENTS_FILE, events) целиком
        # затёр бы ту отметку устаревшим снимком. Теперь переносим только
        # поля ЭТОГО, только что созданного мероприятия.
        async with _events_write_lock:
            fresh_events = load_json(EVENTS_FILE, {})
            fresh_new_event = fresh_events.get(event_id)
            if fresh_new_event is not None:
                fresh_new_event['message_id'] = events[event_id]['message_id']
                fresh_new_event['thread_id'] = events[event_id]['thread_id']
                fresh_new_event['thread_messages'] = events[event_id].get('thread_messages', [])
                save_json(EVENTS_FILE, fresh_events)
    except Exception as e:
        print(f"❌ Ошибка публикации мероприятия: {e}")
        # Rollback: если публикация не удалась (например, упал channel.send
        # или create_thread), в базе остался бы "мёртвый" черновик с
        # message_id=None, который вечно генерировал бы ошибки в
        # check_event_reminders/check_event_completion/update_all_templates
        # при каждой попытке его обработать. Удаляем его, если он ещё не
        # был успешно опубликован.
        async with _events_write_lock:
            fresh_events = load_json(EVENTS_FILE, {})
            broken = fresh_events.get(event_id)
            if broken is not None and not broken.get('message_id'):
                fresh_events.pop(event_id, None)
                save_json(EVENTS_FILE, fresh_events)
                print(f"🧹 Черновик несозданного мероприятия удалён (event_id={event_id}).")

async def mark_check_week_done(dt: datetime):
    """Запоминает ISO-неделю, на которую пришёлся последний прогон проверки
    бойцов (check_spreadsheet) — неважно, ручной он или плановый."""
    history = load_json(CHECK_HISTORY_FILE, {})
    history['_last_check_week'] = _iso_week_key(dt)
    save_json(CHECK_HISTORY_FILE, history)


def get_last_check_week() -> str:
    history = read_json(CHECK_HISTORY_FILE, {})
    return history.get('_last_check_week')


def _iso_week_key(dt: datetime) -> str:
    """Ключ ISO-недели вида '2026-W37' — используется для идемпотентности
    еженедельных мероприятий: даже при повторном запуске post_weekly_events
    (например, при catch-up после простоя бота) мероприятия одной и той же
    недели не будут созданы дважды."""
    year, week, _ = dt.isocalendar()
    return f"{year}-W{week:02d}"


WEEKLY_KICKOFF_MOTIVATION_LINES = (
    "Большие победы начинаются с простых вещей: быть на связи, держать слово и поддерживать своих.",
    "Не обязательно быть лучшим во всём — важно становиться сильнее вместе с командой.",
    "Пусть на этой неделе будет больше сыгранных матчей, хороших решений и поводов гордиться своим отрядом.",
    "Сильный клан строится не только в бою, но и на взаимовыручке, дисциплине и уважении друг к другу.",
    "Каждый выход на связь делает нас ближе к общей цели. Увидимся на серверах!",
    "Планируйте время, собирайте товарищей и не забывайте: лучший момент стать частью команды — прямо сейчас.",
    "Новая неделя — чистый лист. Заполним его общими победами и хорошими историями.",
    "Пусть планы превращаются в действия, действия — в результат, а результат — в общую гордость.",
    "Даже небольшое участие помогает команде. Будьте рядом, поддерживайте друг друга и играйте в удовольствие.",
    "Держим строй, бережём товарищей и помним: слаженная команда сильнее одиночек.",
    "Впереди новые задачи и встречи. Выбирайте свои проекты, отмечайтесь в расписании и до встречи в игре!",
    "Хорошая неделя начинается с хорошей команды. Остальное сделаем вместе.",
)

_weekly_kickoff_lock = asyncio.Lock()


async def publish_weekly_kickoff_announcement(week_key: str) -> bool:
    """Публикует приветствие новой недели перед еженедельными мероприятиями.
    Номер недели сохраняется в существующем ADMIN_ANCHORS_FILE, поэтому повторный
    вызов при reconnect/catch-up не создаёт дубликат."""
    async with _weekly_kickoff_lock:
        anchors = load_json(ADMIN_ANCHORS_FILE, {})
        if anchors.get('weekly_announcement_week') == week_key:
            return True

        try:
            channel = await client.fetch_channel(EVENTS_CHANNEL_ID)

            # Заметный недельный разделитель на Components V2:
            # крупный H1, визуальные разделители и прежняя памятка без заголовка.
            kickoff_view = discord.ui.LayoutView(timeout=None)
            kickoff_view.add_item(
                discord.ui.Container(
                    discord.ui.TextDisplay("# 🚩🚩🚩 Новая неделя в клане! 🚩🚩🚩"),
                    discord.ui.Separator(
                        visible=True,
                        spacing=discord.SeparatorSpacing.large,
                    ),
                    discord.ui.TextDisplay(
                        f"*{random.choice(WEEKLY_KICKOFF_MOTIVATION_LINES)}*"
                    ),
                    discord.ui.Separator(
                        visible=True,
                        spacing=discord.SeparatorSpacing.large,
                    ),
                    accent_color=discord.Color.red().value,
                )
            )

            message = await channel.send(
                view=kickoff_view,
                allowed_mentions=discord.AllowedMentions.none(),
            )

            # Перечитываем якоря перед записью, чтобы не затереть другие ID.
            anchors = load_json(ADMIN_ANCHORS_FILE, {})
            anchors['weekly_announcement_week'] = week_key
            anchors['weekly_announcement_message_id'] = message.id
            save_json(ADMIN_ANCHORS_FILE, anchors)
            print(f"✅ Опубликовано приветствие новой недели {week_key} (ID: {message.id}).")
            return True
        except Exception as e:
            print(f"⚠️ Не удалось опубликовать приветствие новой недели {week_key}: {e}")
            return False


async def post_weekly_events(week_key: str = None):
    """Публикует еженедельные мероприятия. Сначала отправляет одно приветствие
    новой недели (один раз на ISO-неделю), затем публикует мероприятия в
    хронологическом порядке. Каждое мероприятие получает weekly_id/week_key."""
    ensure_weekly_events_file()
    weekly_events = load_json(WEEKLY_EVENTS_FILE, {})
    now = datetime.now(MSK)
    if week_key is None:
        week_key = _iso_week_key(now)

    if any(key != '_seeded' for key in weekly_events):
        # Ошибка отправки приветствия не должна лишать клан расписания;
        # в штатной ситуации объявление всегда отправляется первым.
        await publish_weekly_kickoff_announcement(week_key)

    existing_events = load_json(EVENTS_FILE, {})
    already_created_weekly_ids = {
        e.get('weekly_id') for e in existing_events.values()
        if e.get('week_key') == week_key and e.get('weekly_id')
    }

    week_monday = MSK.localize(datetime.strptime(f"{week_key}-1", "%G-W%V-%u"))
    prepared = []
    for weekly_id, entry in weekly_events.items():
        if weekly_id == '_seeded':
            continue
        if weekly_id in already_created_weekly_ids:
            continue  # уже создано для этой недели — пропускаем (идемпотентность)
        try:
            start_h, start_m = map(int, entry['start_time'].split(':'))
            end_h, end_m = map(int, entry['end_time'].split(':'))
            weekday_index = WEEKDAY_INDEX[entry['day_of_week']]
            event_start = week_monday + timedelta(days=weekday_index, hours=start_h, minutes=start_m)
            event_end = event_start.replace(hour=end_h, minute=end_m)
            if event_end <= event_start:
                event_end += timedelta(days=1)
            if event_start <= now:
                print(f"ℹ️ Еженедельное мероприятие '{entry.get('name', '?')}' уже прошло в неделе {week_key}; публикация пропущена.")
                continue
            prepared.append((event_start, event_end, weekly_id, entry))
        except Exception as e:
            print(f"❌ Ошибка подготовки еженедельного мероприятия '{entry.get('name', '?')}': {e}")

    # Публикуем СТРОГО в хронологическом порядке дат (например, сначала
    # пятничное мероприятие, затем субботнее, затем воскресное).
    prepared.sort(key=lambda item: item[0])

    for event_start, event_end, weekly_id, entry in prepared:
        try:
            await create_event(
                clean_event_title(entry['name']), entry['description'], event_start, event_end,
                image_key=entry.get('image_key', 'none'),
                event_type=entry.get('event_type'),
                num_games=entry.get('num_games', 0),
                mandatory=entry.get('mandatory', True),
                weekly_id=weekly_id, week_key=week_key
            )
            await asyncio.sleep(2)
        except Exception as e:
            print(f"❌ Ошибка публикации еженедельного мероприятия '{entry.get('name', '?')}': {e}")


async def catch_up_weekly_events_on_startup():
    """После 08:00 МСК наверстывает публикацию актуальных мероприятий текущей
    недели, если бот был выключен в момент понедельничного запуска."""
    now = datetime.now(MSK)
    # Проверяем любой день недели и публикуем только те шаблоны, чьё время
    # старта на этой ISO-неделе ещё не прошло.
    scheduled_time = now.replace(hour=8, minute=0, second=0, microsecond=0)
    if now < scheduled_time:
        return  # ещё рано, штатный cron сам сработает вовремя

    week_key = _iso_week_key(now)
    weekly_events = read_json(WEEKLY_EVENTS_FILE, {})
    if not weekly_events:
        return

    existing_events = read_json(EVENTS_FILE, {})
    already_created = {
        e.get('weekly_id') for e in existing_events.values()
        if e.get('week_key') == week_key and e.get('weekly_id')
    }
    missing = set(weekly_events.keys()) - {'_seeded'} - already_created
    # Отбрасываем шаблоны, время которых на текущей неделе уже прошло:
    # создавать мероприятие задним числом бессмысленно и породит спам напоминаний.
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    still_relevant = set()
    for weekly_id in missing:
        tpl = weekly_events.get(weekly_id) or {}
        try:
            weekday = WEEKDAY_INDEX[tpl['day_of_week']]
            hh, mm = map(int, tpl['start_time'].split(':'))
            slot = monday + timedelta(days=weekday, hours=hh, minutes=mm)
        except Exception:
            continue
        if slot > now:
            still_relevant.add(weekly_id)
    if still_relevant:
        print(f"⚠️ Несозданные еженедельные мероприятия на текущей неделе: {len(still_relevant)}. Запускаю наверстывание.")
        await post_weekly_events(week_key)
    elif missing:
        print(f"ℹ️ Пропущено еженедельных мероприятий: {len(missing)} — их время на этой неделе уже прошло, наверстывание не требуется.")

async def check_event_reminders():
    events = load_json(EVENTS_FILE, {})
    current_time = datetime.now(MSK)
    changed = False
    for event_id, event in events.items():
        if event.get('status', 'active') != 'active':
            continue
        try:
            event_start = datetime.fromtimestamp(event['start_time'], MSK)
            time_until_start = event_start - current_time

            # === Напоминания о подаче списка — ТОЛЬКО echo / asvdv / tt ===
            # Флаги reminder_2days_sent / reminder_1day_sent означают
            # "рассылка 1" и "рассылка 2" соответственно.
            # У остальных типов мероприятий этих напоминаний нет вообще.
            rule_key = get_event_list_rule_key(event)
            rule = LIST_SUBMISSION_RULES.get(rule_key) if rule_key else None
            if rule:
                deadline = get_list_submission_deadline(event)
                days_to_deadline = (deadline.date() - current_time.date()).days
                first_h = timedelta(hours=rule['first_hours'])
                second_h = timedelta(hours=rule['second_hours'])

                for stage, flag, window_low, window_high, expected_days in (
                    ('first',  'reminder_2days_sent', second_h,              first_h,  2),
                    ('second', 'reminder_1day_sent',  timedelta(minutes=15), second_h, 1),
                ):
                    if event.get(flag, False):
                        continue
                    if window_low < time_until_start <= window_high:
                        # Шлём только если до подачи списка ровно столько дней, сколько
                        # написано в тексте ("завтра/послезавтра" и т.п.) — иначе пропускаем.
                        if days_to_deadline == expected_days:
                            active_members = await get_active_members(event_start, registered_before=event_start, event=event)
                            accepted = set(event.get('accepted', {}).keys())
                            declined = (set(event.get('declined', {}).keys())
                                        if event.get('mandatory', True) or TRACK_DECLINED_MARKS_FOR_OPTIONAL_EVENTS
                                        else set())
                            unmarked = [m for m in active_members if m not in accepted and m not in declined]
                            if unmarked:
                                thread = await get_or_create_thread(event, event_id, event['title'])
                                if thread:
                                    mention_block = await build_mentions_for_nicknames(unmarked, event=event)
                                    msg = await thread.send(render_list_reminder_message(mention_block, event, stage))
                                    record_thread_message(
                                        event, msg.id,
                                        'reminder_2days' if stage == 'first' else 'reminder_1day',
                                        mention_block=mention_block
                                    )
                        event[flag] = True
                        changed = True
                    elif time_until_start <= window_low:
                        # Окно уже упущено (бот был выключен / мероприятие создали поздно)
                        event[flag] = True
                        changed = True

            # === Напоминание за 15 минут ===
            # Окно [-10мин;15мин] — если бот был выключен ровно в нужный момент
            # и мероприятие чуть-чуть началось, напоминание всё равно наверстается.
            if not event.get('reminder_15min_sent', False):
                if timedelta(minutes=-10) <= time_until_start <= timedelta(minutes=15):
                    thread = await get_or_create_thread(event, event_id, event['title'])
                    should_send = True
                    if thread:
                        if event_created_late(event):
                            # Мероприятие создано менее чем за сутки — тегаем ТОЛЬКО тех,
                            # кто ещё не отметился, и кто не в отпуске.
                            active_members = await get_active_members(event_start, registered_before=event_start, event=event)
                            accepted_keys = set(event.get('accepted', {}).keys())
                            declined_keys = (set(event.get('declined', {}).keys())
                                             if event.get('mandatory', True) or TRACK_DECLINED_MARKS_FOR_OPTIONAL_EVENTS
                                             else set())
                            unmarked = [m for m in active_members if m not in accepted_keys and m not in declined_keys]
                            mention_block = await build_mentions_for_nicknames(unmarked, event=event)
                            should_send = bool(unmarked)
                        else:
                            accepted = await filter_event_eligible_nicknames(event.get('accepted', {}).keys(), event)
                            mention_block = await build_mentions_for_nicknames(accepted, event=event)
                            should_send = bool(accepted)
                        if should_send:
                            msg = await thread.send(render_reminder_15min_message(mention_block, event))
                            record_thread_message(event, msg.id, 'reminder_15min', mention_block=mention_block)
                            # Эксперимент: напоминание за 15 минут — один из триггеров
                            # раскрытия списка отметок для всех.
                            await reveal_event_marks(event_id, 'reminder_15min')
                    event['reminder_15min_sent'] = True
                    changed = True

            elif event.get('mandatory', True) and not event.get('reminder_15min_sent', False) and time_until_start < timedelta(minutes=-10):
                event['reminder_15min_sent'] = True
                changed = True

            # === Эксперимент: fallback-раскрытие отметок, если мероприятие уже
            # НАЧАЛОСЬ, а раскрытия по сценариям 'Моды'/'15 минут' не произошло. ===
            
            # Раскрытие по сроку подачи списка (echo / asvdv / tt): в момент подачи
            # список отметившихся становится виден всем.
            if is_marks_hidden_for_event(event):
                submission_deadline = get_list_submission_deadline(event)
                if submission_deadline is not None and current_time >= submission_deadline:
                    await reveal_event_marks(event_id, 'list_submission_deadline')

            # Fallback: мероприятие уже началось, а другие триггеры не сработали.
            if is_marks_hidden_for_event(event) and time_until_start <= timedelta(0):
                await reveal_event_marks(event_id, 'event_start_fallback')


        except Exception as e:
            print(f"⚠️ Ошибка в check_event_reminders для мероприятия {event_id}: {e}")

    if changed:
        # Перечитываем актуальный снимок ПОД ЛОКОМ и переносим в него только
        # изменения этой функции (флаги напоминаний и записи о сообщениях), чтобы
        # не затереть чужие отметки устаревшей копией events.
        async with _events_write_lock:
            fresh_events = load_json(EVENTS_FILE, {})
            for event_id, event in events.items():
                fresh = fresh_events.get(event_id)
                if fresh is None:
                    continue
                fresh['reminder_2days_sent'] = event.get('reminder_2days_sent', fresh.get('reminder_2days_sent'))
                fresh['reminder_1day_sent'] = event.get('reminder_1day_sent', fresh.get('reminder_1day_sent'))
                fresh['reminder_15min_sent'] = event.get('reminder_15min_sent', fresh.get('reminder_15min_sent'))
                local_thread_messages = event.get('thread_messages', [])
                fresh_thread_messages = fresh.get('thread_messages', [])
                existing_ids = {m.get('id') for m in fresh_thread_messages}
                for msg_record in local_thread_messages:
                    if msg_record.get('id') not in existing_ids:
                        fresh_thread_messages.append(msg_record)
                fresh['thread_messages'] = fresh_thread_messages
            save_json(EVENTS_FILE, fresh_events)


async def check_event_completion():
    """Автоматически переводит активные мероприятия в статус 'completed' после окончания."""
    events = load_json(EVENTS_FILE, {})
    current_time = datetime.now(MSK)
    changed = False
    completed_ids = []
    for event_id, event in events.items():
        if event.get('status', 'active') != 'active':
            continue
        try:
            event_end = datetime.fromtimestamp(event['end_time'], MSK)
        except Exception:
            continue
        if current_time > event_end:
            event['status'] = 'completed'
            changed = True
            completed_ids.append(event_id)
    if changed:
        # Переносим смену статуса на completed в актуальный снимок под локом,
        # не затирая отметки, которые могли прийти параллельно через
        # handle_event_response.
        async with _events_write_lock:
            fresh_events = load_json(EVENTS_FILE, {})
            for event_id in completed_ids:
                fresh = fresh_events.get(event_id)
                if fresh is not None:
                    fresh['status'] = 'completed'
                    # thread_messages НЕ чистим: в нём лежат ID анонса и всех
                    # напоминаний, по которым update_all_templates (секция 1.5)
                    # переформатирует старые сообщения при смене шаблонов.
                    # Без них история завершённых мероприятий навсегда
                    # застывает в старом оформлении — ресинхронизировать нечего.
            save_json(EVENTS_FILE, fresh_events)
            events = fresh_events

        for event_id in completed_ids:
            event = events.get(event_id)
            if event is None:
                continue
            await refresh_event_message(event_id)
            # Эксперимент (п.2): страховочное раскрытие при завершении —
            # ВАЖНО делать это явно (а не полагаться только на смену статуса),
            # иначе при случайной реактивации мероприятие могло бы снова
            # "спрятать" уже показанные всем отметки.
            await reveal_event_marks(event_id, 'event_completed_fallback')
            thread = None
            if event.get('thread_id'):
                try:
                    thread = await client.fetch_channel(event['thread_id'])
                    await rename_thread_if_needed(thread, desired_thread_name(event))
                    msg = await thread.send(render_completion_message(event))
                    # ВАЖНО: записываем ID сообщения СРАЗУ, через отдельный
                    # fresh-read под локом — а не в локальную переменную
                    # 'events', которую раньше сохраняли ОДНИМ ОБЩИМ save_json
                    # в самом конце всей функции. Тот финальный save
                    # затирал устаревшим снимком поля discipline_processed/
                    # discipline_applied, которые process_inactivity_discipline_for_event
                    # успевала записать САМА (через свои независимые load/save)
                    # ДО этого финального save — из-за чего recover_incomplete_discipline
                    # каждые 15 минут считала обработку незавершённой и повторно
                    # выносила взыскания уже наказанным бойцам.
                    async with _events_write_lock:
                        ev_after_send = load_json(EVENTS_FILE, {})
                        fresh_ev = ev_after_send.get(event_id)
                        if fresh_ev is not None:
                            record_thread_message(fresh_ev, msg.id, 'completion')
                            save_json(EVENTS_FILE, ev_after_send)
                except Exception:
                    thread = None

            # Дисциплина применяется ДО блокировки ветки — иначе она пытается
            # писать уведомления в уже заблокированную (заархивированную) ветку.
            await process_inactivity_discipline_for_event(event_id)

            if thread:
                await lock_and_archive_thread(thread)
        # ВАЖНО: здесь больше НЕТ финального save_json(EVENTS_FILE, events) —
        # он был источником бага выше. Все нужные изменения (status,
        # thread_messages, discipline_processed/discipline_applied) уже
        # записаны точечно, каждое под своим локом, в момент их появления.

def event_has_other_acceptors(event: dict) -> bool:
    """True, если на мероприятие отметился «Приду» хотя бы один человек, кроме
    ответственного (создателя) — если он у мероприятия есть."""
    accepted = set((event.get('accepted') or {}).keys())
    if get_event_required_role(event) is not None:
        accepted = {
            nickname for nickname in accepted
            if member_has_event_required_role(
                member_index.get_exact(nickname) or member_index.get_fuzzy(nickname), event
            )
        }
    creator_id = event.get('created_by_discord_id')
    if creator_id is not None and member_index.guild:
        creator = member_index.guild.get_member(creator_id)
        if creator:
            accepted.discard(creator.display_name)
    return bool(accepted)

async def auto_cancel_events_without_accepted():
    """Автоматически отменяет активные мероприятия, у которых время начала
    уже наступило (но окончание — нет), а отметившихся 'Приду' нет.
    Для мероприятий, по которым выносятся взыскания за неотметку, сначала
    выносятся взыскания, затем мероприятие отменяется."""
    events = read_json(EVENTS_FILE, {})
    now = datetime.now(MSK)
    candidates = []
    for event_id, event in events.items():
        if event.get('status', 'active') != 'active':
            continue
        try:
            start_dt = datetime.fromtimestamp(event['start_time'], MSK)
            end_dt = datetime.fromtimestamp(event['end_time'], MSK)
        except Exception:
            continue
        if not (start_dt <= now < end_dt):
            continue
        if event_has_other_acceptors(event):
            continue
        candidates.append(event_id)

    for event_id in candidates:
        try:
            event = load_json(EVENTS_FILE, {}).get(event_id)
            if not event or event.get('status', 'active') != 'active' or event_has_other_acceptors(event):
                continue

            start_dt = datetime.fromtimestamp(event['start_time'], MSK)
            discipline_applies = event.get('mandatory', True) and start_dt >= DISCIPLINE_CUTOFF
            if discipline_applies and not event.get('discipline_processed'):
                await process_inactivity_discipline_for_event(event_id)
                event = load_json(EVENTS_FILE, {}).get(event_id)
                if not event or not event.get('discipline_processed'):
                    print(f"ℹ️ Автоотмена «{(event or {}).get('title', event_id)}» отложена: "
                          f"взыскания ещё не применены полностью, повтор на следующей минуте.")
                    continue

            cancelled, error = await cancel_event_core(event_id, None, require_no_accepted=True)
            if cancelled:
                print(f"🚫 Мероприятие «{cancelled.get('title', event_id)}» автоматически отменено: никто не отметился.")
        except Exception as e:
            print(f"⚠️ Ошибка автоотмены мероприятия {event_id}: {e}")

async def refresh_started_event_embeds():
    """Один раз перерисовывает embed активного мероприятия, когда его время
    начала наступило, чтобы 'Начнется' сменилось на 'Началось' без ручного
    обновления. Флаг start_label_refreshed не даёт делать это повторно."""
    events = read_json(EVENTS_FILE, {})
    now_ts = datetime.now(MSK).timestamp()
    to_refresh = [
        eid for eid, ev in events.items()
        if ev.get('status', 'active') == 'active'
        and ev.get('start_time', 0) <= now_ts
        and not ev.get('start_label_refreshed')
    ]
    if not to_refresh:
        return
    async with _events_write_lock:
        fresh = load_json(EVENTS_FILE, {})
        for eid in to_refresh:
            if eid in fresh:
                fresh[eid]['start_label_refreshed'] = True
        save_json(EVENTS_FILE, fresh)
    for eid in to_refresh:
        embed_refresher.schedule(eid)

# ============== ОБНОВЛЕНИЕ ШАБЛОНОВ СООБЩЕНИЙ ==============

# Предвычисленные значения es() для полей embed'ов отпуска — используются
# в approve_vacation, reject_vacation, close_vacation, update_all_templates.
# Раньше es("...") вызывалась заново на КАЖДОЕ сравнение внутри цикла по
# полям embed (а в update_all_templates — ещё и в цикле по всем отпускам) —
# после перехода на regex-реализацию es() это уже не так дорого, но
# вынесенные константы читаемее и полностью исключают повторные вызовы.
FIELD_PERIOD = es("📅 Период")
FIELD_STATUS = es("ℹ️ Статус")
FIELD_ISSUED_BY = es("👤 Оформил")
FIELD_REQUESTED_BY = es("👤 Запросил")
FIELD_APPROVED_BY = es("✅ Утвердил")
FIELD_REJECTED_BY = es("❌ Отклонил")

async def reload_vacations_from_firebase() -> bool:
    """Принудительно перечитывает отпуска (и их архив) из Firebase в кэш бота.
    Сначала дожидается выгрузки собственных отложенных записей, иначе
    свежее изменение бота было бы затёрто более старым состоянием из облака."""
    if not USE_FIREBASE_BACKEND or not fs_db:
        return False
    try:
        await firestore_writer.flush(timeout=15)
        loop = asyncio.get_running_loop()
        for local_name in (VACATIONS_FILE, VACATION_ARCHIVE_FILE):
            doc_name = FIREBASE_DATA_MAP[local_name]
            data = await loop.run_in_executor(EXECUTOR, _firestore_read_sync, doc_name)
            async with _vacations_write_lock:
                with _FIRESTORE_CACHE_LOCK:
                    _FIRESTORE_CACHE[local_name] = data
                EXECUTOR.submit(_write_local_backup_sync, local_name, data)
        print("🔄 Отпуска перечитаны из Firebase.")
        return True
    except Exception as e:
        print(f"⚠️ Не удалось перечитать отпуска из Firebase: {e}")
        return False

async def update_all_templates():
    """Обновляет шаблоны всех сообщений бота:
    - все сообщения мероприятий
    - все сообщения отпусков (готовые публикации и заявки на утверждение)
    - оформление трёх якорных сообщений админ-канала
    """
    # Сначала подтягиваем актуальные отпуска из Firebase: события ниже
    # (список «Не отметились», ожидаемый командир) считаются по ним.
    await reload_vacations_from_firebase()

    anchors_fixed = 0
    try:
        anchors = load_json(ADMIN_ANCHORS_FILE, {})
        admin_channel = await client.fetch_channel(ADMIN_CHANNEL_ID)

        try:
            panel_msg = await _ensure_admin_panel_message(admin_channel, anchors)
            anchors_fixed += 1
        except Exception as e:
            print(f"⚠️ Не удалось обновить якорь 'Панель управления': {e}")

        try:
            notif_msg, notif_thread = await _find_or_create_anchor(
                admin_channel,
                es("ℹ️ Уведомления"),
                build_notifications_anchor_view,
                thread_name="ℹ️ Уведомления",
                saved_message_id=anchors.get('notifications_message_id'),
            )
            anchors['notifications_message_id'] = notif_msg.id
            if notif_thread:
                anchors['notifications_thread_id'] = notif_thread.id
            anchors_fixed += 1
        except Exception as e:
            print(f"⚠️ Не удалось обновить якорь 'Уведомления': {e}")

        try:
            log_msg, log_thread = await _find_or_create_anchor(
                admin_channel,
                es("🔧 Логирование"),
                build_logging_anchor_view,
                thread_name="🔧 Логирование",
                saved_message_id=anchors.get('logging_message_id'),
            )
            anchors['logging_message_id'] = log_msg.id
            if log_thread:
                anchors['logging_thread_id'] = log_thread.id
            anchors_fixed += 1
        except Exception as e:
            print(f"⚠️ Не удалось обновить якорь 'Логирование': {e}")

        save_json(ADMIN_ANCHORS_FILE, anchors)
    except Exception as e:
        print(f"❌ Ошибка синхронизации якорных сообщений: {e}")

    events = load_json(EVENTS_FILE, {})
    vacations = load_json(VACATIONS_FILE, {})
    
    ev_updated = 0
    ev_unchanged = 0
    ev_errors = 0

    vac_updated = 0
    vac_errors = 0

    # Поля, которые эта функция может менять (миграция старых записей + эвристики).
    MIGRATED_EVENT_FIELDS = ('status', 'mandatory', 'created_at', 'title',
                             'image_key', 'num_games', '_last_rendered_image_key')
    _FIELD_MISSING = object()  # маркер "поля не было вообще"
    # Снимок значений ДО наших правок — нужен для трёхстороннего мержа в конце.
    originals_by_event = {}

    
    # === 1. ОБНОВЛЕНИЕ СООБЩЕНИЙ МЕРОПРИЯТИЙ ===
    for event_id, event in events.items():
        # Фиксируем исходные значения ДО миграции: в конце функции по ним
        # определим, какие поля изменили МЫ, а какие — параллельный обработчик.
        originals_by_event[event_id] = {
            k: event.get(k, _FIELD_MISSING) for k in MIGRATED_EVENT_FIELDS
        }
        if 'status' not in event:
            event['status'] = 'active'
        if 'mandatory' not in event:
            event['mandatory'] = True
        if 'created_at' not in event:
            # считаем, что старые мероприятия создавались заранее (не «поздно»)
            event['created_at'] = event.get('start_time', int(datetime.now(MSK).timestamp())) - 7 * 24 * 3600
        cleaned_title = clean_event_title(event.get('title', ''))
        if cleaned_title != event.get('title', ''):
            event['title'] = cleaned_title
        title = event.get('title', '').lower()

        original_image = event.get('image_key', 'none')
        original_games = event.get('num_games', 0)
        
        image_key = original_image
        if image_key == 'none' or image_key not in EVENT_IMAGES:
            if 'as vdv' in title or ('rtvt' in title and 'tt' not in title):
                image_key = 'asvdv'
            elif (' tt' in title or title.endswith('tt') or 'triad' in title) and 'tvt' in title:
                image_key = 'tt'
            elif 'echo' in title:
                image_key = 'echo'
            elif 'межклан' in title:
                image_key = 'mezhklan'
            elif 'tactical shift' in title:
                image_key = 'ts'
            elif 'внутриклан' in title:
                image_key = 'vnutriklan'
            elif 'вылазка' in title:
                image_key = 'vylazka'
            elif 'мангуст' in title:
                image_key = 'mangust'
        
        num_games = original_games if original_games and original_games > 0 else 0
        if num_games == 0:
            if image_key == 'asvdv':
                num_games = 2
            elif image_key == 'tt':
                num_games = 3
        
        event['image_key'] = image_key
        event['num_games'] = num_games
        
        try:
            channel = await client.fetch_channel(event['channel_id'])
            message = await channel.fetch_message(event['message_id'])
            embed = await build_event_embed(event_id)
            new_embed_dict = embed.to_dict()
            old_embed_dict = message.embeds[0].to_dict() if message.embeds else None

            if old_embed_dict == new_embed_dict:
                ev_unchanged += 1
                continue

            last_image_key = event.get('_last_rendered_image_key')
            if image_key != last_image_key:
                filename, path = get_image_info(image_key)
                if filename and path:
                    await message.edit(embed=embed, attachments=[discord.File(path, filename=filename)], view=build_event_view(event, event_id))
                else:
                    await message.edit(embed=embed, attachments=[], view=build_event_view(event, event_id))
                event['_last_rendered_image_key'] = image_key
            else:
                await message.edit(embed=embed, view=build_event_view(event, event_id))

            ev_updated += 1
            await asyncio.sleep(0.4)  # discord.py сам обработает 429 при необходимости
        except discord.NotFound:
            ev_errors += 1
        except Exception as e:
            print(f"❌ Ошибка обновления мероприятия '{event.get('title', '?')}': {e}")
            ev_errors += 1

    
    # ВАЖНО: раньше здесь стоял save_json(EVENTS_FILE, events), который
    # перезаписывал ВЕСЬ файл снимком, прочитанным в самом начале функции —
    # то есть ДО десятков секунд цикла с fetch_channel/fetch_message/edit
    # по каждому мероприятию. За это время бойцы успевали жать "Приду"/
    # "Не приду", и их отметки бесследно затирались этим финальным save.
    # Теперь переносим точечно только те поля, которые реально мигрировались/
    # изменялись в этом цикле (status, mandatory, created_at, title,
    # image_key, num_games, _last_rendered_image_key) — под локом, в
    # актуальный на данный момент снимок.
    # Трёхсторонний мерж: сравниваем ИСХОДНОЕ значение (до наших правок),
    # НАШЕ значение и ТЕКУЩЕЕ в файле. Поле переносится, только если мы его
    # действительно изменили И никто другой его параллельно не трогал.
    # Без этой проверки условие `if key in event` срабатывало для 'status',
    # 'title', 'image_key', 'num_games' ВСЕГДА (они присутствуют/присваиваются
    # безусловно) и откатывало чужие изменения, сделанные за 10-20 секунд
    # работы цикла: завершение мероприятия, отмену, правку названия. Откат
    # статуса приводил к ПОВТОРНОМУ сообщению "мероприятие завершено"
    # от check_event_completion через 5 минут.
    async with _events_write_lock:
        fresh_events_after_sync = load_json(EVENTS_FILE, {})
        for event_id, event in events.items():
            fresh = fresh_events_after_sync.get(event_id)
            if fresh is None:
                continue
            originals = originals_by_event.get(event_id, {})
            for key in MIGRATED_EVENT_FIELDS:
                if key not in event:
                    continue
                original = originals.get(key, _FIELD_MISSING)
                if event[key] == original:
                    continue  # мы это поле не меняли — переносить нечего
                current = fresh.get(key, _FIELD_MISSING)
                if current != original:
                    continue  # изменено параллельно — чужое значение приоритетнее
                fresh[key] = event[key]
        save_json(EVENTS_FILE, fresh_events_after_sync)
        events = fresh_events_after_sync


    # === 2. ОБНОВЛЕНИЕ СООБЩЕНИЙ ОТПУСКОВ ===
    # Перечитываем: снимок vacations был взят в начале функции, а до этой
    # точки прошли секции 1 и 1.5 (десятки секунд, иногда минуты). За это
    # время админ мог утвердить/отклонить отпуск — по устаревшему снимку
    # мы перерисовали бы embed обратно в 'pending' и вернули кнопки
    # утверждения на уже активный отпуск.
    vacations = load_json(VACATIONS_FILE, {})
    for nickname, data in vacations.items():
        try:
            vac_member = await find_member_by_nickname(nickname)
            if vac_member:
                await update_vacation_role(vac_member, data.get('status') == 'active')
        except Exception as e:
            print(f"⚠️ Не удалось синхронизировать роль отпуска для {nickname}: {e}")

        if data.get('status') in ('pending', 'rejected'):
            target_message_id = data.get('approval_message_id') or data.get('message_id')
            target_channel_id = data.get('approval_channel_id') or data.get('channel_id')
        else:
            target_message_id = data.get('message_id')
            target_channel_id = data.get('channel_id')
        if not target_message_id or not target_channel_id:
            continue
        
        try:
            channel = await client.fetch_channel(target_channel_id)
            message = await channel.fetch_message(target_message_id)
            
            if not message.embeds:
                continue
            
            embed = message.embeds[0]
            status = data.get('status', 'pending')
            by_admin = data.get('by_admin', False)
            created_by = data.get('created_by', 'Сам боец' if not by_admin else 'Неизвестно')
            
            # === ОБНОВЛЯЕМ ПОЛЕ "📅 Период" с метками времени Discord ===
            for i, field in enumerate(embed.fields):
                if field.name == FIELD_PERIOD:
                    new_period = format_vacation_period(data['start'], data['end'])
                    embed.set_field_at(i, name=FIELD_PERIOD, value=new_period, inline=False)
                    break
            
            # === ОБНОВЛЯЕМ ПОЛЕ "Оформил/Запросил" в зависимости от by_admin ===
            if by_admin:
                requester_field_name = FIELD_ISSUED_BY
                requester_field_value = f"Комбат или заместитель: {created_by}"
            else:
                requester_field_name = FIELD_REQUESTED_BY
                requester_field_value = created_by
            
            field_found = False
            for i, field in enumerate(embed.fields):
                if field.name in [FIELD_ISSUED_BY, FIELD_REQUESTED_BY]:
                    embed.set_field_at(i, name=requester_field_name, value=requester_field_value, inline=False)
                    field_found = True
                    break
            
            if not field_found:
                embed.add_field(name=requester_field_name, value=requester_field_value, inline=False)
            
            # === ОБНОВЛЯЕМ TITLE, DESCRIPTION, COLOR В ЗАВИСИМОСТИ ОТ СТАТУСА ===
            if status == 'pending':
                embed.title = es("🏖️ Отпуск требует утверждения")
                embed.description = f"Отпуск для **{nickname}**" if by_admin else f"**{nickname}** запросил отпуск"
                embed.color = discord.Color.orange()
                for i, field in enumerate(embed.fields):
                    if field.name == FIELD_STATUS:
                        embed.set_field_at(i, name=FIELD_STATUS, value="Ожидает утверждения комбатом", inline=False)
                await message.edit(embed=embed, view=VacationApprovalView())
                
            elif status == 'active':
                embed.title = es("🏖️ Отпуск утверждён")
                embed.description = f"Отпуск для **{nickname}**" if by_admin else f"**{nickname}** взял отпуск"
                embed.color = discord.Color.green()
                for i, field in enumerate(embed.fields):
                    if field.name == FIELD_STATUS:
                        embed.set_field_at(i, name=FIELD_STATUS, value="Утверждён и активен", inline=False)
                await message.edit(embed=embed, view=VacationMessageView())
                
            elif status in ['rejected', 'ended_early', 'ended_scheduled']:
                if status == 'rejected':
                    embed.title = es("❌ Отпуск отклонён")
                    embed.description = f"Отпуск для **{nickname}** отклонён" if by_admin else f"Запрос на отпуск **{nickname}** отклонён"
                    embed.color = discord.Color.red()
                    status_text = "Отклонён командованием"
                elif status == 'ended_early':
                    embed.title = es("🏖️ Отпуск утверждён")
                    embed.description = f"Отпуск для **{nickname}**" if by_admin else f"**{nickname}** взял отпуск"
                    embed.color = discord.Color.red()
                    status_text = "Завершен досрочно"
                else:  # ended_scheduled
                    embed.title = es("🏖️ Отпуск утверждён")
                    embed.description = f"Отпуск для **{nickname}**" if by_admin else f"**{nickname}** взял отпуск"
                    embed.color = discord.Color.greyple()
                    status_text = "Завершен по истечению срока"
                
                for i, field in enumerate(embed.fields):
                    if field.name == FIELD_STATUS:
                        embed.set_field_at(i, name=FIELD_STATUS, value=status_text, inline=False)
                
                await message.edit(embed=embed, view=None)
            
            vac_updated += 1
            await asyncio.sleep(0.4)
        except discord.NotFound:
            vac_errors += 1
        except Exception as e:
            print(f"❌ Ошибка обновления отпуска '{nickname}': {e}")
            vac_errors += 1

    
    # === 3. РЕСИНХРОНИЗАЦИЯ АНКЕТ (перерисовка embed'а свежими данными профиля) ===
    # Живой watcher (handle_profile_modified_watch) обновляет анкету ТОЛЬКО
    # когда сам профиль реально меняется на сайте — если поменялось только
    # оформление embed'а в коде бота (например, добавилось новое поле вроде
    # "Причина вступления в клан"), уже опубликованные анкеты сами не
    # перерисуются никогда, пока боец случайно не отредактирует профиль.
    # Эта секция принудительно перерисовывает ВСЕ анкеты свежими данными.
    anketa_updated = 0
    anketa_errors = 0
    anketa_mapping = load_json(ANKETA_MESSAGES_FILE, {})
    for uid, info in anketa_mapping.items():
        if not info.get('channel_id') or not info.get('message_id'):
            continue
        try:
            fresh_data = await get_profile_data(uid)
            if not fresh_data:
                anketa_errors += 1
                continue
            channel = await client.fetch_channel(info['channel_id'])
            message = await channel.fetch_message(info['message_id'])
            was_new = bool(message.embeds and message.embeds[0].title and message.embeds[0].title.startswith("Новая анкета"))
            embed = await build_anketa_embed(uid, fresh_data, is_new=was_new)

            old_embed_dict = message.embeds[0].to_dict() if message.embeds else None
            new_embed_dict = embed.to_dict()
            if old_embed_dict == new_embed_dict:
                continue

            await message.edit(embed=embed)
            _LAST_ANKETA_EMBED_SNAPSHOT[uid] = json.dumps(new_embed_dict, sort_keys=True, default=str)
            _LAST_ANKETA_RAW_FINGERPRINT[uid] = _anketa_raw_fingerprint(fresh_data)
            anketa_updated += 1
            await asyncio.sleep(0.4)
        except discord.NotFound:
            anketa_errors += 1
        except Exception as e:
            print(f"❌ Ошибка ресинхронизации анкеты uid={uid}: {e}")
            anketa_errors += 1

    print(f"🔄 Итог обновления шаблонов:")
    print(f"   📅 Мероприятий: изменено {ev_updated}, без изменений {ev_unchanged}, ошибок {ev_errors}")
    print(f"   🏖️ Отпусков: обновлено {vac_updated}, ошибок {vac_errors}")
    print(f"   🛠️ Якорных сообщений обновлено: {anchors_fixed}")
    print(f"   📝 Анкет ресинхронизировано: {anketa_updated}, ошибок {anketa_errors}")
    
    return (ev_updated, ev_errors, vac_updated, vac_errors,
            anchors_fixed, anketa_updated, anketa_errors)


# ============== ПОСТОЯННАЯ ФУНКЦИЯ ИЗВЛЕЧЕНИЯ ==============

async def extract_message_structure(interaction, channel_id, message_id):
    try:
        channel = await client.fetch_channel(channel_id)
        message = await channel.fetch_message(message_id)
        result = []
        result.append(f"=== СООБЩЕНИЕ ID: {message.id} ===")
        result.append(f"Автор: {message.author}")
        result.append(f"Content: {message.content}")
        result.append("")
        if message.embeds:
            result.append(f"=== EMBEDS ({len(message.embeds)}) ===")
            for i, embed in enumerate(message.embeds):
                result.append(f"--- Embed {i+1} ---")
                result.append(f"Title: {embed.title}")
                result.append(f"Description: {embed.description}")
                result.append(f"Color: {embed.color}")
                result.append("")
                if embed.image:
                    result.append(f"IMAGE: url={embed.image.url}")
                if embed.thumbnail:
                    result.append(f"THUMBNAIL: url={embed.thumbnail.url}")
                result.append(f"Fields ({len(embed.fields)}):")
                for j, field in enumerate(embed.fields):
                    result.append(f"  Field {j+1}: name='{field.name}', value='{field.value}', inline={field.inline}")
                if embed.footer:
                    result.append(f"Footer: {embed.footer.text}")
                result.append("")
                result.append("RAW DICT:")
                result.append(json.dumps(embed.to_dict(), indent=2, ensure_ascii=False))
        else:
            result.append("Нет embeds")
        result.append("")
        result.append(f"=== ATTACHMENTS ({len(message.attachments)}) ===")
        for att in message.attachments:
            result.append(f"Attachment: filename={att.filename}, url={att.url}")
        result.append("")
        result.append(f"=== COMPONENTS ({len(message.components)}) ===")
        for i, row in enumerate(message.components):
            result.append(f"Row {i+1}:")
            for comp in row.children:
                result.append(f"  {comp.type}: label={getattr(comp, 'label', None)}, custom_id={getattr(comp, 'custom_id', None)}")
        output = "\n".join(result)
        print(output)
        if len(output) <= 1900:
            await interaction.response.send_message(f"```\n{output}\n```", ephemeral=True)
        else:
            parts = [output[i:i+1900] for i in range(0, len(output), 1900)]
            await interaction.response.send_message(f"```\n{parts[0]}\n```", ephemeral=True)
            for part in parts[1:]:
                await interaction.followup.send(f"```\n{part}\n```", ephemeral=True)
        return output
    except Exception as e:
        await interaction.response.send_message(f"❌ Ошибка: {e}", ephemeral=True)
        return None


def member_has_klan_arma_role(member) -> bool:
    """Проверяет наличие роли «Клан ArmA» у участника.

    Используется бизнес-логикой доступа к функциям бота; настройки каналов
    эта функция не читает и не изменяет.
    """
    if not member:
        return False
    role_id = ROLE_IDS.get('klan_arma')
    if not role_id:
        return False
    return any(role.id == role_id for role in member.roles)


async def setup_office_channel(guild):
    """Возвращает только уже существующий канал канцелярии по ID.

    Канал должен быть заранее создан и настроен вручную в Discord.
    Бот не создаёт его, не переименовывает, не перемещает и не меняет права.
    """
    channel = guild.get_channel(OFFICE_PANEL_CHANNEL_ID)
    if channel is None:
        print(
            f"⚠️ Канал канцелярии {OFFICE_PANEL_CHANNEL_ID} не найден. "
            "Бот не будет создавать или настраивать текстовые каналы автоматически."
        )
    return channel


# ============== ВРЕМЕННЫЕ ГОЛОСОВЫЕ КОМНАТЫ ==============

async def setup_voice_room_triggers(guild):
    """Только обнаруживает уже настроенные вручную каналы-триггеры.

    Не создаёт, не редактирует, не переименовывает и не меняет права
    голосовых/текстовых каналов. Если триггер не найден или найден неоднозначно,
    он пропускается; настройки сервера остаются нетронутыми.
    """
    VOICE_TRIGGER_CHANNEL_IDS.clear()

    for cfg in VOICE_TRIGGER_CONFIGS:
        category = guild.get_channel(cfg['category_id'])
        if not isinstance(category, discord.CategoryChannel):
            print(
                f"⚠️ Категория {cfg['category_id']} не найдена или недоступна "
                f"({cfg['key']}); каналы не изменяются."
            )
            continue

        trigger = discord.utils.get(category.voice_channels, name=cfg['name'])
        if trigger is None:
            # Допускаем вручную заданное короткое имя «Создать ГК».
            # Выбираем его только при единственном совпадении в категории.
            candidates = [
                channel for channel in category.voice_channels
                if 'создать' in channel.name.casefold()
                and 'гк' in channel.name.casefold()
            ]
            if len(candidates) == 1:
                trigger = candidates[0]

        if trigger is None:
            print(
                f"ℹ️ Канал-триггер для категории '{cfg['key']}' не найден "
                "или найден неоднозначно; автоматическое создание отключено."
            )
            continue

        VOICE_TRIGGER_CHANNEL_IDS[trigger.id] = cfg['key']
        print(
            f"✅ Найден канал-триггер '{trigger.name}' ({trigger.id}); "
            "настройки доступа не изменяются."
        )


async def create_temp_voice_room(member, trigger_channel):
    """Создаёт временную комнату клонированием канала-триггера.

    Все исходные настройки и разрешения копируются с триггера. Единственное
    дополнительное разрешение — manage_channels для конкретного создателя,
    чтобы он мог переименовывать собственную временную комнату стандартными
    средствами Discord. Другие права не добавляются и не меняются.
    """
    global VOICE_ROOMS

    try:
        room_name = f"🚪 Голосовая комната {member.display_name}"[:100]
        temp_channel = await trigger_channel.clone(
            name=room_name,
            reason="Создание временной голосовой комнаты — копирование настроек канала-триггера",
        )

        # Дополнительное Manage Channels выдаётся только создателю и только
        # на эту клонированную комнату. Остальные индивидуальные overwrite,
        # если они были у этого участника на триггере, сохраняются.
        owner_overwrite = temp_channel.overwrites_for(member)
        owner_overwrite.manage_channels = True
        try:
            await temp_channel.set_permissions(
                member,
                overwrite=owner_overwrite,
                reason="Разрешение создателю переименовывать собственную временную комнату",
            )
        except Exception:
            # Не оставляем комнату без зарегистрированного владельца, если
            # бот не смог выдать создателю запрошенное разрешение.
            try:
                await temp_channel.delete(
                    reason="Не удалось выдать создателю Manage Channels"
                )
            except Exception as cleanup_error:
                print(
                    f"⚠️ Не удалось удалить комнату {temp_channel.id} после "
                    f"ошибки выдачи прав: {cleanup_error}"
                )
            raise

        VOICE_ROOMS[temp_channel.id] = {
            'owner_id': member.id,
            'created_at': datetime.now(MSK).isoformat(),
            'trigger_channel_id': trigger_channel.id,
            'category_id': trigger_channel.category_id,
        }
        save_voice_rooms()

        await member.move_to(temp_channel, reason="Создание временной голосовой комнаты")
        print(
            f"✅ Создана временная комната '{room_name}' для {member.display_name} "
            f"(ID: {temp_channel.id}); настройки скопированы с триггера {trigger_channel.id}, "
            "создателю выдано Manage Channels только на этой комнате."
        )
        return temp_channel
    except Exception as e:
        print(f"❌ Ошибка создания временной комнаты: {e}")
        return None


async def cleanup_empty_temp_room(channel_id):
    global VOICE_ROOMS
    
    if channel_id not in VOICE_ROOMS:
        return
    
    try:
        channel = client.get_channel(channel_id)
        if channel is None:
            del VOICE_ROOMS[channel_id]
            save_voice_rooms()
            return
        
        if len(channel.members) == 0:
            await channel.delete(reason="Временная комната пуста — автоудаление")
            del VOICE_ROOMS[channel_id]
            save_voice_rooms()
            print(f"🗑️ Удалена пустая временная комната (ID: {channel_id})")
    except discord.NotFound:
        if channel_id in VOICE_ROOMS:
            del VOICE_ROOMS[channel_id]
            save_voice_rooms()
    except Exception as e:
        print(f"⚠️ Ошибка при удалении временной комнаты: {e}")

        
TEMP_ROOM_NAME_PREFIX = "🚪 Голосовая комната "


def save_voice_rooms():
    """Сохраняет текущее состояние временных комнат на диск (переживает рестарт бота)."""
    save_json(VOICE_ROOMS_FILE, {str(k): v for k, v in VOICE_ROOMS.items()})


def load_voice_rooms():
    """Загружает состояние временных комнат с диска в память при старте бота."""
    global VOICE_ROOMS
    data = load_json(VOICE_ROOMS_FILE, {})
    VOICE_ROOMS = {int(k): v for k, v in data.items()}


async def sync_voice_rooms_on_startup(guild):
    """Сверяет реестр временных комнат с Discord при старте бота.

    Удаляет пустые зависшие комнаты с уникальным префиксом временных комнат,
    восстанавливает отслеживание непустых комнат после перезапуска.
    Права доступа и названия существующих каналов не меняет.
    """
    load_voice_rooms()

    ids_to_remove = []
    for channel_id in list(VOICE_ROOMS.keys()):
        channel = guild.get_channel(channel_id)
        if channel is None:
            ids_to_remove.append(channel_id)
            continue
        if len(channel.members) == 0:
            try:
                await channel.delete(reason="Временная комната пуста — очистка при запуске бота")
                print(f"🗑️ [Синхронизация] Удалена зависшая пустая комната (ID: {channel_id})")
            except Exception as e:
                print(f"⚠️ [Синхронизация] Не удалось удалить зависшую комнату {channel_id}: {e}")
            ids_to_remove.append(channel_id)

    for channel_id in ids_to_remove:
        VOICE_ROOMS.pop(channel_id, None)

    # Восстанавливаем учёт комнат, которые бот создал до предыдущего рестарта,
    # но не успел сохранить в JSON. Неизвестные каналы без специального префикса
    # не затрагиваются.
    for cfg in VOICE_TRIGGER_CONFIGS:
        category = guild.get_channel(cfg['category_id'])
        if not isinstance(category, discord.CategoryChannel):
            continue

        for channel in category.voice_channels:
            if channel.id in VOICE_TRIGGER_CHANNEL_IDS or channel.id in VOICE_ROOMS:
                continue
            if not channel.name.startswith(TEMP_ROOM_NAME_PREFIX):
                continue

            if len(channel.members) == 0:
                try:
                    await channel.delete(
                        reason="Обнаружена бесхозная пустая временная комната — очистка при запуске бота"
                    )
                    print(
                        f"🗑️ [Синхронизация] Удалена бесхозная комната "
                        f"'{channel.name}' (ID: {channel.id})"
                    )
                except Exception as e:
                    print(f"⚠️ [Синхронизация] Не удалось удалить бесхозную комнату {channel.id}: {e}")
                continue

            owner_id = None
            for target, overwrite in channel.overwrites.items():
                if isinstance(target, discord.Member) and overwrite.manage_channels:
                    owner_id = target.id
                    break
            if owner_id is None and channel.members:
                owner_id = channel.members[0].id

            VOICE_ROOMS[channel.id] = {
                'owner_id': owner_id,
                'created_at': datetime.now(MSK).isoformat(),
                'category_id': cfg['category_id'],
                'trigger_channel_id': None,
            }
            print(
                f"♻️ [Синхронизация] Восстановлено отслеживание непустой комнаты "
                f"'{channel.name}' (ID: {channel.id})"
            )

    save_voice_rooms()


async def sweep_empty_voice_rooms():
    """Периодическая защитная проверка на случай пропущенных событий on_voice_state_update
    (например, при разрыве и переподключении gateway-сессии). Работает как страховка
    поверх обычной логики удаления при выходе из комнаты."""
    for channel_id in list(VOICE_ROOMS.keys()):
        await cleanup_empty_temp_room(channel_id)


async def force_restart_bot():
    """Освобождает lock-файл и перезапускает бота. Способ перезапуска
    зависит от окружения:

      - Под systemd (RUNNING_UNDER_SYSTEMD=True): процесс завершается с
        НЕНУЛЕВЫМ кодом выхода (os._exit(1)) — НИКАКОЙ новый процесс
        вручную не поднимается. systemd воспринимает ненулевой код как
        сбой и сам перезапускает юнит согласно 'Restart=on-failure'
        (или 'Restart=always') в файле enemy-bot.service. Раньше здесь
        ВСЕГДА поднимался независимый subprocess.Popen и процесс выходил
        с кодом 0 — под systemd это давало ДВОЙНОЙ вред: (1) новый процесс
        оказывался полностью вне управления systemd (лишний процесс,
        которым нельзя управлять как обычным юнитом), и (2) выход с кодом
        0 воспринимался как штатная остановка, из-за чего Restart=on-failure
        НЕ срабатывал вообще — юнит просто останавливался.

      - Вне systemd (Windows, ручной запуск 'python bot.py'):
        RUNNING_UNDER_SYSTEMD=False, поведение прежнее — поднимается
        независимый дочерний процесс, текущий процесс завершается с кодом 0.

    ВАЖНО: чтобы автоматический перезапуск под systemd реально работал,
    в /etc/systemd/system/enemy-bot.service должно быть настроено:
        [Service]
        Restart=on-failure
        RestartSec=3
    Без этого директива просто отсутствует, и процесс, завершившийся с
    кодом 1, НЕ будет перезапущен автоматически — ни этим кодом, ни каким-либо
    другим способом изнутри процесса (перезапуск управляемого юнита из него
    самого без участия systemd невозможен в принципе)."""
    try:
        await flush_log_buffer_to_discord()
    except Exception:
        pass

    try:
        await firestore_writer.flush(timeout=15)
    except Exception:
        pass

    try:
        loop = asyncio.get_running_loop()
        await asyncio.wait_for(
            loop.run_in_executor(None, lambda: EXECUTOR.shutdown(wait=True)),
            timeout=15
        )
    except Exception:
        pass

    try:
        _release_instance_lock()
    except Exception:
        pass

    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass

    if RUNNING_UNDER_SYSTEMD:
        print("🔧 Перезапуск через systemd: выхожу с кодом 1, дальнейшее — на стороне Restart=on-failure.")
        try:
            sys.stdout.flush()
        except Exception:
            pass
        os._exit(1)

    try:
        kwargs = {}
        if os.name == 'nt':
            kwargs['creationflags'] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs['start_new_session'] = True

        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__)],
            cwd=BASE_DIR, stdin=subprocess.DEVNULL,
            **kwargs
        )
    except Exception:
        pass

    os._exit(0)



# ============== СОБЫТИЯ DISCORD ==============

@client.event
async def on_member_join(member: discord.Member):
    member_index.upsert(member)
    if _TECH_WARNING_STATE_READY and member.guild.id == _TECH_WARNING_GUILD_ID and member.status in TECH_WARNING_ONLINE_STATUSES:
        _tech_warning_enqueue_new_online(member)
        _tech_warning_ensure_worker()
    try:
        await relink_discord_id_on_join(member)
    except Exception as e:
        print(f"⚠️ Ошибка relink_discord_id_on_join для {member}: {e}")
    try:
        await wow_module.on_member_join(member)
    except Exception as e:
        print(f"⚠️ Ошибка WoW on_member_join для {member}: {e}")

@client.event
async def on_member_remove(member: discord.Member):
    member_index.remove(member)
    if member.bot:
        return
    try:
        channel = await client.fetch_channel(MEMBER_LEAVE_LOG_CHANNEL_ID)
        joined_str = member.joined_at.astimezone(MSK).strftime('%d.%m.%Y %H:%M') if member.joined_at else "неизвестно"
        await channel.send(
            es(f"🚪 **{member.display_name}** (`{member}`, ID: {member.id}) покинул(а) сервер. "
               f"Был(а) на сервере с {joined_str} МСК.")
        )
    except Exception as e:
        print(f"⚠️ Не удалось отправить сообщение о выходе {member} с сервера: {e}")

@client.event
async def on_member_update(before: discord.Member, after: discord.Member):
    # Срабатывает при смене ника/ролей — обновляем индекс, чтобы поиск
    # по позывному продолжал находить бойца после смены display_name.
    if before.display_name != after.display_name:
        member_index.remove(before)
    member_index.upsert(after)

    if _TECH_WARNING_STATE_READY and after.guild.id == _TECH_WARNING_GUILD_ID and after.status in TECH_WARNING_ONLINE_STATUSES:
        _tech_warning_enqueue_new_online(after)
        _tech_warning_ensure_worker()

    event_eligibility_role_ids = {
        ROLE_IDS[key] for key in PROJECT_ROLE_KEYS if ROLE_IDS.get(key)
    }
    if OUTINGS_ARMA_ROLE_ID:
        event_eligibility_role_ids.add(OUTINGS_ARMA_ROLE_ID)
    before_role_ids = {role.id for role in before.roles}
    after_role_ids = {role.id for role in after.roles}
    if event_eligibility_role_ids.intersection(before_role_ids ^ after_role_ids):
        # После смены проектной роли или роли вылазок актуализируем списки
        # «Придут / Не придут / Не отметились» во всех активных мероприятиях.
        try:
            await refresh_all_active_event_embeds()
        except Exception as e:
            print(f"⚠️ Не удалось обновить мероприятия после изменения проектной роли {after.display_name}: {e}")
    try:
        await wow_module.on_member_update(before, after)
    except Exception as e:
        print(f"⚠️ Ошибка WoW on_member_update для {after}: {e}")


async def _delayed_cleanup_temp_room(channel_id: int):
    await asyncio.sleep(2)
    await cleanup_empty_temp_room(channel_id)


@client.event
async def on_presence_update(before: discord.Member, after: discord.Member):
    # В реестр попадают только участники целевого сервера, впервые замеченные
    # в online / idle / dnd. Текущее состояние offline не удаляет их из реестра.
    if _TECH_WARNING_STATE_READY and after.guild.id == _TECH_WARNING_GUILD_ID:
        if after.status in TECH_WARNING_ONLINE_STATUSES:
            _tech_warning_enqueue_new_online(after)
            _tech_warning_ensure_worker()


@client.event
async def on_voice_state_update(member, before, after):
    """Временные голосовые комнаты. Число комнат на одного человека не
    ограничено — защита от дубля идёт не по 'у него уже есть комната', а по
    факту смены канала и актуальному положению участника под локом."""
    if member.bot:
        return

    before_id = before.channel.id if before.channel else None
    after_id = after.channel.id if after.channel else None
    if before_id == after_id:
        return  # mute/deafen/стрим и т.п. — канал не менялся

    # 1) Вышел из временной комнаты (в т.ч. сразу в триггер) — проверяем, не опустела ли она.
    if before_id in VOICE_ROOMS:
        asyncio.create_task(_delayed_cleanup_temp_room(before_id))

    # 2) Зашёл в триггер-канал — создаём новую комнату.
    if after_id in VOICE_TRIGGER_CHANNEL_IDS:
        lock = VOICE_ROOM_CREATION_LOCKS.setdefault(member.id, asyncio.Lock())
        async with lock:
            # Пока ждали лок, человек мог уже уйти из триггера — тогда не создаём.
            if not member.voice or not member.voice.channel or member.voice.channel.id != after_id:
                return
            await create_temp_voice_room(member, after.channel)

_bot_fully_initialized = False


@client.event
async def on_ready():
    global _bot_fully_initialized
    print(f'Бот запущен как {client.user} (PID {os.getpid()})')

    if _bot_fully_initialized:
        if not wow_module._initialized:
            try:
                await wow_module.initialize()
            except Exception as e:
                print(f"⚠️ Повторная инициализация модуля World of Warcraft не удалась: {e}")
        for guild in client.guilds:
            # При реальном реконнекте (не RESUME, а полный RE-IDENTIFY)
            # discord.py может сбросить и заново догружать кэш участников
            # ПОРЦИЯМИ — без guild.chunk() индекс мог бы собраться по
            # неполному списку (например, 5 из 26), из-за чего упоминания
            # молча переставали бы пинговать реальных людей (напоминания,
            # дисциплина, отпуска) без единой ошибки в логах.
            if not guild.chunked:
                try:
                    await guild.chunk()
                except Exception as e:
                    print(f"⚠️ Не удалось догрузить участников гильдии {guild.id} при реконнекте: {e}")
            member_index.rebuild(guild)
            if len(client.guilds) > 1:
                print(f"⚠️ Бот состоит более чем в одной гильдии ({len(client.guilds)}) — "
                      f"member_index поддерживает индекс только ПОСЛЕДНЕЙ гильдии из списка.")
        await _tech_warning_scan_current_presence()
        await _tech_warning_ensure_panel()
        print("ℹ️ Повторный on_ready (восстановление соединения) — тяжёлая инициализация пропущена, индекс участников пересобран.")
        return

    anchors = load_json(ADMIN_ANCHORS_FILE, {})
    previous_started_at = anchors.get('bot_last_started_at')
    global _RESERVIST_PROFILE_CREATED_AFTER_TS
    try:
        _RESERVIST_PROFILE_CREATED_AFTER_TS = float(previous_started_at or time.time())
    except (TypeError, ValueError):
        _RESERVIST_PROFILE_CREATED_AFTER_TS = time.time()
    anchors['bot_last_started_at'] = time.time()
    save_json(ADMIN_ANCHORS_FILE, anchors)

    await load_all_firebase_data()
    _tech_warning_initialize_state()
    ensure_weekly_events_file()
    await load_clan_members_from_firebase()
    
    for guild in client.guilds:
        # guild.chunk() гарантированно догружает ПОЛНЫЙ список участников
        # перед построением индекса — без этого на больших серверах
        # discord.py иногда кэширует состав частями (chunk loading) уже
        # ПОСЛЕ on_ready, и member_index.rebuild() мог бы построиться
        # по неполному списку guild.members.
        if not guild.chunked:
            try:
                await guild.chunk()
            except Exception as e:
                print(f"⚠️ Не удалось догрузить участников гильдии {guild.id}: {e}")
        member_index.rebuild(guild)
        if len(client.guilds) > 1:
            print(f"⚠️ Бот состоит более чем в одной гильдии ({len(client.guilds)}) — "
                  f"member_index поддерживает индекс только ПОСЛЕДНЕЙ гильдии из списка.")
        await setup_voice_room_triggers(guild)
        await sync_voice_rooms_on_startup(guild)

    await _tech_warning_scan_current_presence()

    try:
        await catch_up_weekly_events_on_startup()
    except Exception as e:
        print(f"⚠️ Ошибка при проверке несозданных еженедельных мероприятий: {e}")

    # ============== АВТОМАТИЧЕСКАЯ ПРОВЕРКА РЕГИСТРАЦИЙ ==============
    
    if AUTOMATIC_SPREADSHEET_CHECK_ENABLED:
        if not scheduler.get_job('spreadsheet_check'):
            scheduler.add_job(
                scheduled_check_spreadsheet, 'cron', day_of_week='sat', hour=12, minute=0,
                id='spreadsheet_check', replace_existing=True,
                max_instances=1, coalesce=True, misfire_grace_time=3600 * 6
            )
        print("✅ Автоматическая еженедельная проверка регистраций включена.")
    else:
        # Удаляем и ранее зарегистрированную задачу, например при повторном on_ready.
        if scheduler.get_job('spreadsheet_check'):
            scheduler.remove_job('spreadsheet_check')
    
        print("⏸️ Автоматическая еженедельная проверка регистраций отключена.")
    if not scheduler.get_job('weekly_events'):
        scheduler.add_job(post_weekly_events, 'cron', day_of_week='mon', hour=8, minute=0, id='weekly_events', replace_existing=True)
    if not scheduler.get_job('vacation_check'):
        scheduler.add_job(check_expired_vacations, 'interval', hours=1, id='vacation_check', replace_existing=True)
    if not scheduler.get_job('vacation_ending_reminder'):
        scheduler.add_job(check_vacation_ending_soon, 'interval', hours=1, id='vacation_ending_reminder', replace_existing=True)
    if not scheduler.get_job('event_reminders'):
        scheduler.add_job(check_event_reminders, 'interval', minutes=1, id='event_reminders', replace_existing=True)
    if not scheduler.get_job('event_completion_check'):
        scheduler.add_job(check_event_completion, 'interval', minutes=5, id='event_completion_check', replace_existing=True)
    if not scheduler.get_job('started_events_refresh'):
        scheduler.add_job(refresh_started_event_embeds, 'interval', minutes=1, id='started_events_refresh', replace_existing=True)
    if not scheduler.get_job('auto_cancel_empty_events'):
        scheduler.add_job(auto_cancel_events_without_accepted, 'interval', minutes=1, id='auto_cancel_empty_events', replace_existing=True)
    if not scheduler.get_job('vacation_period_refresh'):
        scheduler.add_job(refresh_vacation_period_fields, 'interval', minutes=10, id='vacation_period_refresh', replace_existing=True)
    if not scheduler.get_job('clan_cache_refresh'):
        scheduler.add_job(load_clan_members_from_firebase, 'interval', hours=1, id='clan_cache_refresh', replace_existing=True)
    if not scheduler.get_job('voice_rooms_sweep'):
        scheduler.add_job(sweep_empty_voice_rooms, 'interval', minutes=10, id='voice_rooms_sweep', replace_existing=True)
    if not scheduler.get_job('log_forward_flush'):
        scheduler.add_job(
            flush_log_buffer_to_discord, 'interval', seconds=30,
            id='log_forward_flush', replace_existing=True,
            max_instances=2, coalesce=True, misfire_grace_time=30
        )
    if not scheduler.get_job('reservist_announcement_retry'):
        scheduler.add_job(
            retry_pending_reservist_announcements, 'interval', minutes=5,
            id='reservist_announcement_retry', replace_existing=True,
            max_instances=1, coalesce=True, misfire_grace_time=300
        )
    if not scheduler.get_job('daily_birthdays'):
        scheduler.add_job(
            check_birthdays_today, 'cron', hour=9, minute=0,
            id='daily_birthdays', replace_existing=True,
            max_instances=1, coalesce=True, misfire_grace_time=3600 * 12
        )
    if not scheduler.get_job('disciplinary_cleanup'):
        scheduler.add_job(cleanup_expired_disciplinary_actions, 'interval', hours=6, id='disciplinary_cleanup', replace_existing=True)
    if not scheduler.get_job('discipline_recovery'):
        scheduler.add_job(recover_incomplete_discipline, 'interval', minutes=15, id='discipline_recovery', replace_existing=True)

    if not scheduler.running:
        scheduler.start()

    # Если бот запускался уже после 09:00 МСК, не пропускаем сегодняшние дни рождения.
    try:
        await check_birthdays_today()
    except Exception as e:
        print(f"⚠️ Ошибка стартовой проверки дней рождения: {e}")

    # Сразу отправляем всё, что накопилось в буфере логов за время запуска бота
    await flush_log_buffer_to_discord()
    
    client.add_view(AdminMainMenuView())
    client.add_view(TechnicalWarningPanelView())
    client.add_view(VacationApprovalView())
    client.add_view(VacationMessageView())
    client.add_view(ServerIntroLayoutView())
    client.add_view(OfficeMenuView())
    client.add_view(IgnoringCommandButtonView())
    register_persistent_event_views()

    try:
        await wow_module.initialize()
    except Exception as e:
        print(f"⚠️ Не удалось инициализировать модуль World of Warcraft: {e}")

    await setup_firestore_watchers()

    try:
        await ensure_admin_channel_anchors()
    except Exception as e:
        print(f"⚠️ Не удалось инициализировать якорные сообщения админ-канала: {e}")
    
    try:
        await ensure_self_assign_roles_message()
    except Exception as e:
        print(f"⚠️ Не удалось опубликовать сообщение выбора гостевых ролей: {e}")
    try:
        await ensure_vacation_channel_final_only()
    except Exception as e:
        print(f"⚠️ Не удалось очистить канал отпусков/перенести ожидающие заявки: {e}")
    try:
        await ensure_office_message()
    except Exception as e:
        print(f"⚠️ Не удалось создать/обновить канал канцелярии для игроков: {e}")

    await _tech_warning_ensure_panel()

    # Печатаем ЭТОТ лог последним — только после того, как ветка "🔧 Логирование"
    # уже гарантированно найдена/создана (ensure_admin_channel_anchors выше)
    # и watcher'ы запущены (setup_firestore_watchers выше). Явный flush сразу
    # после print — чтобы не ждать планового цикла раз в 15 секунд, и лог
    # о готовности бота появился в Discord-ветке немедленно.
    _bot_fully_initialized = True
    
    print(
        f"✅ Бот полностью загружен и готов к работе (PID {os.getpid()})."
    )
    
    global _discord_connection_watchdog_task
    
    if (
        _discord_connection_watchdog_task is None
        or _discord_connection_watchdog_task.done()
    ):
        _discord_connection_watchdog_task = asyncio.create_task(
            _discord_connection_watchdog_loop(),
            name="discord-connection-watchdog"
        )
    
    logging.getLogger("enemy_bot.discord_watchdog").info(
        "Запущен watchdog для контроля соединения с Discord: timeout=%ss, check_interval=%ss",
        DISCORD_CONNECTION_TIMEOUT,
        DISCORD_CONNECTION_CHECK_INTERVAL
    )

    global _systemd_watchdog_task
    
    if (
        _systemd_watchdog_task is None
        or _systemd_watchdog_task.done()
    ):
        _systemd_watchdog_task = asyncio.create_task(
            _systemd_watchdog_loop(),
            name="systemd-watchdog"
        )
    
    try:
        await flush_log_buffer_to_discord()
    except Exception:
        pass

@client.event
async def on_connect():
    global _discord_disconnected_at

    _discord_disconnected_at = None

    logging.getLogger("enemy_bot.discord").info(
        "Соединение с Discord Gateway установлено."
    )


@client.event
async def on_resumed():
    global _discord_disconnected_at

    _discord_disconnected_at = None

    logging.getLogger("enemy_bot.discord").info(
        "Сессия Discord Gateway успешно восстановлена."
    )


@client.event
async def on_disconnect():
    global _discord_disconnected_at

    if not _bot_fully_initialized:
        return

    if _discord_disconnected_at is None:
        _discord_disconnected_at = time.monotonic()

        logging.getLogger("enemy_bot.discord").warning(
            "Соединение с Discord Gateway потеряно. Запущен 5-минутный таймер контроля."
        )

@client.event
async def on_message(message):
    if dedup.mark_processed(message.id):
        return
    if message.author == client.user:
        return
    if message.author.id not in ADMIN_USER_IDS:
        return
    if message.content.startswith('!check'):
        if check_lock.locked():
            await message.channel.send(es("⚠️ Проверка уже выполняется."))
            return
        await message.channel.send(es("🔍 Запускаю проверку таблицы..."))
        await check_spreadsheet()
        await message.add_reaction('✅')
        return
    if not message.content.startswith(PREFIX):
        return
    text = message.content[len(PREFIX):].strip()
    if not text:
        return
    try:
        thread = await client.fetch_channel(THREAD_ID)
        await thread.send(text)
        await message.add_reaction('✅')
    except Exception as e:
        await message.channel.send(f"❌ Ошибка: {e}")


if __name__ == '__main__':
    discord_token = os.environ.get('DISCORD_TOKEN')
    if not discord_token:
        print("❌ Переменная окружения DISCORD_TOKEN не задана. Бот не может быть запущен.")
        sys.exit(1)
    try:
        client.run(discord_token)
    finally:
        # ВАЖНО: asyncio.run(firestore_writer.flush(...)) здесь ранее НЕ
        # РАБОТАЛ — client.run() создаёт и закрывает СВОЙ event loop,
        # а asyncio.run() создаёт НОВЫЙ, отдельный цикл. Задачи _flush_one,
        # созданные в старом (уже закрытом) цикле, недоступны в новом —
        # вызов просто ждал бы весь таймаут впустую, ничего не записав,
        # и только затягивал бы обычное завершение процесса на лишние
        # секунды. Штатное graceful-завершение debounce-очереди Firestore
        # при обычном закрытии процесса (Ctrl+C/закрытие окна) — известное
        # ограничение текущей архитектуры; при принудительном перезапуске
        # через админ-панель (force_restart_bot) flush отрабатывает
        # корректно, так как вызывается ВНУТРИ ещё живого event loop.
        # wait=True — дожидаемся завершения всех фоновых записей в Firebase перед выходом
        EXECUTOR.shutdown(wait=True)