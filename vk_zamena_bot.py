# импорт зависимостей
import time
import json
import os
import re
import hashlib
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from io import BytesIO
import requests
import vk_api
from vk_api.utils import get_random_id
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from docx import Document
from dotenv import load_dotenv

load_dotenv()

STUDENT_ID = os.getenv("STUDENT_ID", "965149")
AUTH_TOKEN = os.getenv("AUTH_TOKEN")
VK_TOKEN = os.getenv("VK_TOKEN")
DEFAULT_PEER_ID = 2000000001

TG_TOKEN = os.getenv("TG_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")
TG_ADMIN_IDS = [int(x) for x in os.getenv("TG_ADMIN_IDS", "").split(",") if x.strip().isdigit()]
TG_API = f"https://api.telegram.org/bot{TG_TOKEN}" if TG_TOKEN else None

VK_ADMIN_IDS = [int(x) for x in os.getenv("VK_ADMIN_IDS", "").split(",") if x.strip().isdigit()]

DATA_DIR = os.getenv("DATA_DIR", "/app/data" if os.path.exists("/app/data") else ".")
os.makedirs(DATA_DIR, exist_ok=True)

BASE_HOST = "https://giseo.rkomi.ru"
STATE_FILE = os.path.join(DATA_DIR, "seen_announcements.json")
CHAT_FILE = os.path.join(DATA_DIR, "target_chat.txt")
TG_CHAT_FILE = os.path.join(DATA_DIR, "tg_chat.txt")
PIN_FILE = os.path.join(DATA_DIR, "pinned_announcement.json")
SCHED_STATE_FILE = os.path.join(DATA_DIR, "scheduler_state.json")

CHECK_INTERVAL = 600  # авто-проверка NetSchool не чаще одного раза в 10 минут
START_TIME = time.time()
LAST_CHECK_STR = "ещё не было"

HOMEWORK_ALIASES = (
    "домашнее задание",
    "домашняя работа",
    "домашнюю работу",
    "домашней работы",
    "домашка",
    "домашку",
    "дз",
)
RELATIVE_DATES = {
    "сегодня": 0,
    "завтра": 1,
    "послезавтра": 2,
    "после завтра": 2,
    "вчера": -1,
    "позавчера": -2,
}
WEEKDAY_NAMES = [
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
]
WEEKDAY_ALIASES = {
    "пн": 0, "пон": 0, "понедельник": 0,
    "вт": 1, "втор": 1, "вторник": 1,
    "ср": 2, "сред": 2, "среда": 2, "среду": 2,
    "чт": 3, "чет": 3, "четверг": 3,
    "пт": 4, "пят": 4, "пятница": 4, "пятницу": 4,
    "сб": 5, "суб": 5, "суббота": 5, "субботу": 5,
    "вс": 6, "воскр": 6, "воскресенье": 6,
}
WEEKDAY_STEMS = (
    ("понедельник", 0),
    ("вторник", 1),
    ("сред", 2),
    ("четверг", 3),
    ("пятниц", 4),
    ("суббот", 5),
    ("воскрес", 6),
)

MSK_TZ = ZoneInfo("Europe/Moscow")
AUTO_DZ_TIME = (17, 0)
AUTO_UNPIN_TIME = (9, 0)

MANUAL_REPLACEMENT_CUTOFF_HOUR = 15

REPLACEMENT_COMMANDS = (
    "замена",
    "замены",
    "расписание",
    "актуальная замена",
    "актуальные замены",
)
REPLACEMENT_TODAY_COMMANDS = (
    "замена сегодня",
    "замена на сегодня",
    "замены сегодня",
    "замены на сегодня",
    "расписание на сегодня",
    "актуальная замена сегодня",
)

FILE_LOCK = threading.RLock()

vk_session = vk_api.VkApi(token=VK_TOKEN)
vk = vk_session.get_api()

NS_HEADERS = {
    "Authorization": AUTH_TOKEN,
    "User-Agent": "okhttp/4.12.0",
    "Accept": "application/json"
}

BOT_COMMANDS = {
    "сюда", "автозамена", "привязать",
    "в тг", "переслать",
    *REPLACEMENT_COMMANDS, *REPLACEMENT_TODAY_COMMANDS,
    "проверить", "обнови", "обновить",
    "звонки", "расписание звонков",
    "статус", "пинг", "ping",
    "помощь", "команды", "help",
    *HOMEWORK_ALIASES,
}

def now_msk():
    return datetime.now(MSK_TZ)

def log(message):
    stamp = datetime.now(MSK_TZ).strftime("%d.%m.%Y %H:%M:%S")
    print(f"[{stamp} MSK] {message}", flush=True)


def ns_get(url, timeout=30):
    return requests.get(url, headers=NS_HEADERS, timeout=timeout)

def atomic_write(path, content):
    with FILE_LOCK:
        tmp = f"{path}.tmp.{threading.get_ident()}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)

def split_text(text, limit):
    text = text or ""
    if len(text) <= limit:
        return [text]
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks or [""]

def safe_filename(name):
    name = re.sub(r'[\\/:*?"<>|]+', '_', name or "file")
    name = name.replace("..", "_").strip() or "file"
    return name[:180]

# ---------- Файлы состояния ----------
def get_target_peer_id():
    with FILE_LOCK:
        if os.path.exists(CHAT_FILE):
            try:
                with open(CHAT_FILE, "r", encoding="utf-8") as f:
                    val = f.read().strip()
                    if val.lstrip("-").isdigit():
                        return int(val)
            except Exception:
                pass
    return DEFAULT_PEER_ID

def set_target_peer_id(peer_id):
    atomic_write(CHAT_FILE, str(peer_id))

def get_tg_chat_id():
    with FILE_LOCK:
        if os.path.exists(TG_CHAT_FILE):
            try:
                with open(TG_CHAT_FILE, "r", encoding="utf-8") as f:
                    val = f.read().strip()
                    if val.lstrip("-").isdigit():
                        return int(val)
            except Exception:
                pass
    if TG_CHAT_ID:
        try:
            return int(TG_CHAT_ID)
        except Exception:
            return TG_CHAT_ID
    return None

def set_tg_chat_id(chat_id):
    atomic_write(TG_CHAT_FILE, str(chat_id))

# ---------- Состояние рассылки замен ----------
# Формат v2:
# {
#   "version": 2,
#   "announcements": {"<announcementId>": "<signature>"},   # прочие объявления (не замены)
#   "replacements": {
#     "YYYY-MM-DD": {
#       "<sha256 docx>": {
#         "replacement_date": "YYYY-MM-DD",
#         "announcement_id": "...",
#         "attachment_id": "...",
#         "file_name": "...",
#         "title": "...",
#         "date_source": "title|filename|title+filename",
#         "status": "pending|partial|sent|failed",
#         "vk_status": "pending|sent|failed",
#         "tg_status": "pending|sent|failed|skipped",
#         "sha256": "...",
#         "first_seen": "...",
#         "updated_at": "...",
#         "last_error": "..."
#       }
#     }
#   }
# }
STATE_VERSION = 2
MAX_STATE_DATES = 30
MAX_STATE_ANNOUNCEMENTS = 300

def _empty_state():
    return {"version": STATE_VERSION, "announcements": {}, "replacements": {}}

def _normalize_state_record(date_iso, sha256, raw):
    rec = dict(raw) if isinstance(raw, dict) else {}
    rec.setdefault("replacement_date", date_iso)
    rec.setdefault("sha256", sha256)
    rec.setdefault("announcement_id", "")
    rec.setdefault("attachment_id", "")
    rec.setdefault("file_name", "")
    rec.setdefault("title", "")
    rec.setdefault("date_source", "")
    rec.setdefault("status", "pending")
    rec.setdefault("vk_status", "pending")
    rec.setdefault("tg_status", "pending")
    rec.setdefault("first_seen", "")
    rec.setdefault("updated_at", "")
    rec.setdefault("last_error", "")
    return rec

def _migrate_state(raw):
    if isinstance(raw, list):
        log(f"🔄 Миграция seen_announcements.json (список из {len(raw)} записей) в формат v{STATE_VERSION}")
        return {"version": STATE_VERSION, "announcements": {str(k): "" for k in raw}, "replacements": {}}
    if not isinstance(raw, dict):
        return _empty_state()
    if "announcements" in raw or "replacements" in raw or raw.get("version"):
        state = _empty_state()
        announcements = raw.get("announcements")
        if isinstance(announcements, dict):
            state["announcements"] = {str(k): str(v) for k, v in announcements.items()}
        replacements = raw.get("replacements")
        if isinstance(replacements, dict):
            for date_iso, records in replacements.items():
                if not isinstance(records, dict):
                    continue
                bucket = {}
                for sha, rec in records.items():
                    if isinstance(rec, dict):
                        bucket[str(sha)] = _normalize_state_record(str(date_iso), str(sha), rec)
                state["replacements"][str(date_iso)] = bucket
        return state
    # Старый плоский формат {"<announcementId>": "<signature>"}
    log(f"🔄 Миграция старого формата seen_announcements.json ({len(raw)} записей) в формат v{STATE_VERSION}")
    return {"version": STATE_VERSION, "announcements": {str(k): str(v) for k, v in raw.items()}, "replacements": {}}

def load_state():
    with FILE_LOCK:
        raw = None
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except Exception as e:
                log(f"⚠️ Не удалось прочитать {STATE_FILE}: {e}")
                raw = None
    return _migrate_state(raw)

def _prune_state(state):
    replacements = state.get("replacements") or {}
    if len(replacements) > MAX_STATE_DATES:
        keep = sorted(replacements)[-MAX_STATE_DATES:]
        state["replacements"] = {k: replacements[k] for k in keep}
    announcements = state.get("announcements") or {}
    if len(announcements) > MAX_STATE_ANNOUNCEMENTS:
        def _sort_key(item):
            try:
                return int(item[0])
            except Exception:
                return 0
        keep_ids = {k for k, _ in sorted(announcements.items(), key=_sort_key)[-MAX_STATE_ANNOUNCEMENTS:]}
        state["announcements"] = {k: v for k, v in announcements.items() if k in keep_ids}

def save_state(state):
    with FILE_LOCK:
        _prune_state(state)
        atomic_write(STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2))

def get_state_record(state, date_iso, sha256):
    return (state.get("replacements") or {}).get(date_iso, {}).get(sha256)

def load_seen():
    """Совместимость: карта id объявления -> подпись (без замен)."""
    state = load_state()
    return dict(state.get("announcements") or {}), False

def save_seen(seen_dict):
    """Совместимость: сохраняет карту объявлений в формате v2."""
    state = load_state()
    state["announcements"] = {str(k): str(v) for k, v in (seen_dict or {}).items()}
    save_state(state)

def load_pinned_info():
    with FILE_LOCK:
        if os.path.exists(PIN_FILE):
            try:
                with open(PIN_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
    return {}

def update_pin_state(vk_peer=None, vk_msg=None, tg_chat=None, tg_msg=None):
    with FILE_LOCK:
        info = {}
        if os.path.exists(PIN_FILE):
            try:
                with open(PIN_FILE, "r", encoding="utf-8") as f:
                    info = json.load(f)
            except Exception:
                info = {}
        info["date"] = datetime.now(MSK_TZ).strftime("%Y-%m-%d")
        if vk_peer is not None:
            info["vk_peer_id"] = vk_peer
        if vk_msg is not None:
            info["vk_msg_id"] = vk_msg
        if tg_chat is not None:
            info["tg_chat_id"] = tg_chat
        if tg_msg is not None:
            info["tg_msg_id"] = tg_msg
        atomic_write(PIN_FILE, json.dumps(info, ensure_ascii=False))

def clear_pinned_info():
    with FILE_LOCK:
        if os.path.exists(PIN_FILE):
            try:
                os.remove(PIN_FILE)
            except Exception:
                pass

def load_sched_state():
    with FILE_LOCK:
        if os.path.exists(SCHED_STATE_FILE):
            try:
                with open(SCHED_STATE_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
    return {}

def save_sched_state(state):
    atomic_write(SCHED_STATE_FILE, json.dumps(state, ensure_ascii=False))

# ---------- Telegram ----------
def tg_send_text(text, chat_id=None):
    cid = chat_id or get_tg_chat_id()
    if not TG_API or not cid:
        return None
    first_id = None
    for chunk in split_text(text, 4096):
        try:
            resp = requests.post(
                f"{TG_API}/sendMessage",
                json={"chat_id": cid, "text": chunk, "disable_web_page_preview": True},
                timeout=30
            ).json()
            if resp.get("ok") and first_id is None:
                first_id = resp.get("result", {}).get("message_id")
        except Exception as e:
            print(f"⚠️ Ошибка отправки в ТГ: {e}", flush=True)
    return first_id

def tg_send_file(file_bytes, filename, caption=None, chat_id=None):
    cid = chat_id or get_tg_chat_id()
    if not TG_API or not cid:
        return None
    try:
        files = {"document": (safe_filename(filename), file_bytes)}
        data = {"chat_id": cid}
        if caption:
            data["caption"] = caption[:1024]
        resp = requests.post(f"{TG_API}/sendDocument", data=data, files=files, timeout=60)
        return resp.json()
    except Exception as e:
        print(f"⚠️ Ошибка отправки файла в ТГ: {e}", flush=True)
        return None

def tg_pin_message(chat_id, message_id):
    if not TG_API or not chat_id or not message_id:
        return
    try:
        requests.post(
            f"{TG_API}/pinChatMessage",
            json={"chat_id": chat_id, "message_id": message_id, "disable_notification": True},
            timeout=30
        )
    except Exception as e:
        print(f"⚠️ Не удалось закрепить в ТГ: {e}", flush=True)

def tg_unpin_message(chat_id, message_id=None):
    if not TG_API or not chat_id:
        return
    try:
        payload = {"chat_id": chat_id}
        if message_id:
            payload["message_id"] = message_id
        requests.post(f"{TG_API}/unpinChatMessage", json=payload, timeout=30)
    except Exception as e:
        print(f"⚠️ Не удалось открепить в ТГ: {e}", flush=True)

# ---------- ВК ----------
def send_vk_message(peer_id, text, attachments=None):
    first_id = None
    for idx, chunk in enumerate(split_text(text, 4000)):
        try:
            resp = vk.messages.send(
                peer_id=peer_id,
                message=chunk,
                attachment=",".join(attachments) if attachments and idx == 0 else None,
                random_id=get_random_id()
            )
            if first_id is None:
                first_id = resp if isinstance(resp, int) else resp.get("message_id")
        except Exception as e:
            print(f"⚠️ Ошибка отправки в ВК: {e}", flush=True)
    return first_id

def send_and_pin_vk_message(peer_id, text, attachments=None):
    msg_id = send_vk_message(peer_id, text, attachments=attachments)
    if msg_id:
        try:
            vk.messages.pin(peer_id=peer_id, message_id=msg_id)
        except Exception as e:
            print(f"⚠️ Не удалось закрепить в ВК: {e}", flush=True)
    return msg_id

def upload_bytes_to_vk(peer_id, file_bytes, filename):
    filename = safe_filename(filename)
    ext = filename.lower()
    if ext.endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp")):
        upload_url = vk.photos.getMessagesUploadServer(peer_id=peer_id)["upload_url"]
        resp = requests.post(upload_url, files={"photo": (filename, file_bytes)}, timeout=60).json()
        saved = vk.photos.saveMessagesPhoto(
            photo=resp["photo"],
            server=resp["server"],
            hash=resp["hash"]
        )[0]
        return f"photo{saved['owner_id']}_{saved['id']}"
    else:
        upload_url = vk.docs.getMessagesUploadServer(type="doc", peer_id=peer_id)["upload_url"]
        resp = requests.post(upload_url, files={"file": (filename, file_bytes)}, timeout=60).json()
        saved = vk.docs.save(file=resp["file"], title=filename)["doc"]
        return f"doc{saved['owner_id']}_{saved['id']}"

# ---------- Парсинг замен ----------
def extract_class_10_from_docx(file_bytes):
    doc = Document(BytesIO(file_bytes))
    results = []
    target_headers = {"10", "10а", "10 а", "10a", "10 a"}

    for table in doc.tables:
        rows = table.rows
        for r_idx, row in enumerate(rows):
            for c_idx, cell in enumerate(row.cells):
                header_text = re.sub(r'\s+', ' ', cell.text.strip().lower())
                if header_text in target_headers:
                    if r_idx + 1 < len(rows) and c_idx < len(rows[r_idx + 1].cells):
                        lessons_text = rows[r_idx + 1].cells[c_idx].text.strip()
                        if lessons_text:
                            class_label = cell.text.strip()
                            results.append(f"📚 Класс {class_label}:\n{lessons_text}")

    return "\n\n".join(dict.fromkeys(results))

def extract_day_phrase(title):
    m = re.search(r'(на\s+[а-яё]+\s*[\d.]*)', title, flags=re.IGNORECASE)
    return m.group(1).strip() if m else title

def is_replacement_ann(ann):
    title = (ann.get("title") or "").lower()
    return "замен" in title or "расписан" in title

# ---------- Определение даты замены ----------
TITLE_PHRASE_RE = re.compile(r"замен\w*\s+уроков", re.IGNORECASE)
WEEKDAY_RE = re.compile(
    r"(понедельник\w*|вторник\w*|сред\w*|четверг\w*|пятниц\w*|суббот\w*|воскрес\w*)",
    re.IGNORECASE,
)
DATE_RE = re.compile(r"(?<!\d)(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?(?!\d)")

def _as_date(value):
    if isinstance(value, datetime):
        return value.astimezone(MSK_TZ).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    raise TypeError(f"Ожидалась дата, получено: {type(value).__name__}")

def _normalize_text(value):
    text = str(value or "").replace("\u00a0", " ")
    text = text.lower().replace("ё", "е")
    return re.sub(r"\s+", " ", text).strip()

def _find_weekday_index(text):
    match = WEEKDAY_RE.search(text)
    if not match:
        return None
    word = match.group(1)
    for stem, idx in WEEKDAY_STEMS:
        if word.startswith(stem):
            return idx
    return WEEKDAY_ALIASES.get(word)

def _extract_date_parts(text):
    match = DATE_RE.search(text)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), match.group(3)

def _safe_date(year, month, day):
    try:
        return date(year, month, day)
    except ValueError:
        return None

def _resolve_date(day, month, year_token, hint):
    if year_token is not None and (len(year_token) >= 4 or int(year_token) >= 100):
        return _safe_date(int(year_token), month, day)
    if year_token is not None:
        short = int(year_token)
        years = [y for y in (hint.year - 1, hint.year, hint.year + 1) if y % 100 == short]
        if not years:
            years = [2000 + short, 1900 + short]
    else:
        years = [hint.year - 1, hint.year, hint.year + 1]
    candidates = [d for d in (_safe_date(y, month, day) for y in years) if d is not None]
    if not candidates:
        return None
    return min(candidates, key=lambda d: (abs((d - hint).days), d))

def _parse_dated_label(text, hint, source_where, source_from):
    parts = _extract_date_parts(text)
    weekday_idx = _find_weekday_index(text)
    if not parts:
        log(f"Дата в {source_where} не найдена: «{text}»")
        return None
    day, month, year_token = parts
    resolved = _resolve_date(day, month, year_token, hint)
    if resolved is None:
        log(f"Некорректная дата в {source_where}: «{text}»")
        return None
    if weekday_idx is not None:
        if resolved.weekday() != weekday_idx:
            log(
                f"❌ День недели не совпадает с датой в {source_where}: «{text}» -> "
                f"{resolved:%d.%m.%Y} это {WEEKDAY_NAMES[resolved.weekday()]}, "
                f"а указан {WEEKDAY_NAMES[weekday_idx]}"
            )
            return None
        log(
            f"📅 Дата из {source_from}: «{text}» -> {resolved:%d.%m.%Y} "
            f"({WEEKDAY_NAMES[resolved.weekday()]}) — день недели совпадает"
        )
    else:
        log(f"📅 Дата из {source_from} (день недели не указан): «{text}» -> {resolved:%d.%m.%Y}")
    return resolved

def parse_replacement_title(title, target_date=None):
    """Дата замены из заголовка объявления NetSchool.

    Требует фразу «замена уроков», извлекает день недели и дату,
    проверяет корректность даты и соответствие дня недели.
    Возвращает datetime.date или None.
    """
    hint = _as_date(target_date) if target_date is not None else now_msk().date()
    text = _normalize_text(title)
    if not text:
        return None
    if not TITLE_PHRASE_RE.search(text):
        log(f"Заголовок не содержит фразы «замена уроков»: «{title}»")
        return None
    return _parse_dated_label(text, hint, "заголовке", "заголовка")

def parse_replacement_filename(filename, target_date=None):
    """Дата замены из имени вложения DOCX.

    Поддерживает «Замена понедельник число 07.12.docx», «Замена пятница 18.12.docx»,
    «замена четверг 17.12.2026.docx» и т.п. Возвращает datetime.date или None.
    """
    hint = _as_date(target_date) if target_date is not None else now_msk().date()
    name = os.path.basename(str(filename or "").strip())
    if not name:
        return None
    stem, ext = os.path.splitext(name)
    if ext.lower() != ".docx":
        log(f"Вложение не DOCX, дату из имени не беру: «{name}»")
        return None
    text = _normalize_text(stem)
    if "замен" not in text:
        log(f"Имя файла не похоже на замену: «{name}»")
        return None
    return _parse_dated_label(text, hint, "имени файла", "имени файла")

def get_replacement_target_date(now=None):
    """Целевая дата ручных команд поиска замены (по московскому времени).

    До 15:00 (включительно 14:59:59) — сегодня, с 15:00:00 — завтра.
    """
    current = now or now_msk()
    if isinstance(current, datetime):
        if current.tzinfo is None:
            current = current.replace(tzinfo=MSK_TZ)
        current = current.astimezone(MSK_TZ)
        today = current.date()
        hour = current.hour
    elif isinstance(current, date):
        today = current
        hour = 0
    else:
        raise TypeError(f"Ожидалась дата/время, получено: {type(current).__name__}")
    if hour >= MANUAL_REPLACEMENT_CUTOFF_HOUR:
        return today + timedelta(days=1)
    return today

def resolve_manual_replacement_date(explicit_today=False, now=None):
    """Целевая дата ручной команды. Явное «замена сегодня» всегда даёт сегодняшнюю дату."""
    current = now or now_msk()
    if not isinstance(current, datetime):
        current = datetime.combine(current, datetime.min.time(), tzinfo=MSK_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=MSK_TZ)
    current = current.astimezone(MSK_TZ)
    if explicit_today:
        return current.date()
    return get_replacement_target_date(current)

def is_replacement_today_command(cmd):
    return (cmd or "").strip() in REPLACEMENT_TODAY_COMMANDS

def is_replacement_command(cmd):
    cmd = (cmd or "").strip()
    return cmd in REPLACEMENT_COMMANDS or cmd in REPLACEMENT_TODAY_COMMANDS

class ReplacementLookupError(Exception):
    """Не удалось получить или скачать данные замены из NetSchool."""

@dataclass
class FoundReplacement:
    replacement_date: date
    announcement_id: str
    title: str
    attachment_id: str
    file_name: str
    sha256: str
    download_url: str
    date_source: str
    lessons_text: str = field(default="", repr=False)
    file_bytes: bytes = field(default=b"", repr=False)
    announcement: dict = field(default_factory=dict, repr=False)
    attachment: dict = field(default_factory=dict, repr=False)

    @property
    def date_iso(self):
        return self.replacement_date.isoformat()

    @property
    def date_label(self):
        return self.replacement_date.strftime("%d.%m.%Y")

def replacement_announcement(found):
    """Копия объявления, у которой единственное вложение — выбранный DOCX."""
    ann = dict(found.announcement or {})
    if found.attachment:
        ann["attachments"] = [found.attachment]
    return ann

def download_attachment(attachment_id, timeout=30):
    url = f"{BASE_HOST}/api/mobile/attachments/{attachment_id}"
    try:
        resp = ns_get(url, timeout=timeout)
    except Exception as e:
        raise ReplacementLookupError(f"ошибка скачивания вложения {attachment_id}: {e}")
    if resp.status_code != 200:
        raise ReplacementLookupError(
            f"NetSchool вернул HTTP {resp.status_code} для вложения {attachment_id}"
        )
    return resp.content

def find_replacement_in_announcement(ann, target_date):
    """Совместная сверка заголовка и имён DOCX-вложений для одной целевой даты.

    Возвращает FoundReplacement (с уже скачанным DOCX и SHA-256) или None.
    При ошибке скачивания выбранного вложения поднимает ReplacementLookupError.
    """
    target = _as_date(target_date)
    if not is_replacement_ann(ann):
        return None

    ann_id = str(ann.get("announcementId", ""))
    title = (ann.get("title") or "").strip()
    log(f"Объявление {ann_id}: заголовок «{title}»")

    title_date = parse_replacement_title(title, target)
    if title_date is not None and title_date != target:
        log(
            f"⏭ Объявление {ann_id}: дата из заголовка {title_date:%d.%m.%Y} "
            f"не равна целевой {target:%d.%m.%Y} — пропуск"
        )
        return None

    docx_atts = [
        a for a in (ann.get("attachments") or [])
        if (a.get("fileName") or "").lower().endswith(".docx")
    ]
    if not docx_atts:
        log(f"⏭ Объявление {ann_id}: DOCX-вложений нет — пропуск")
        return None

    dated = []
    undated = []
    for att in docx_atts:
        fname = att.get("fileName") or ""
        log(f"Объявление {ann_id}: проверяю вложение «{fname}» (id {att.get('attachmentId')})")
        parsed = parse_replacement_filename(fname, target)
        if parsed is None:
            undated.append(att)
        else:
            dated.append((att, parsed))

    matching = [(a, d) for a, d in dated if d == target]
    conflicting = [(a, d) for a, d in dated if d != target]

    chosen = None
    source = None
    if matching:
        chosen = matching[0][0]
        source = "title+filename" if title_date else "filename"
        if conflicting:
            log(
                f"⚠️ Объявление {ann_id}: у части вложений другая дата "
                f"({', '.join(f'{d:%d.%m.%Y}' for _, d in conflicting)}), "
                f"выбрано вложение с датой {target:%d.%m.%Y}: «{chosen.get('fileName')}»"
            )
    elif conflicting:
        log(
            f"⚠️ Конфликт дат в объявлении {ann_id}: заголовок "
            f"{f'{title_date:%d.%m.%Y}' if title_date else 'без даты'}, "
            f"вложения: {', '.join(f'{d:%d.%m.%Y}' for _, d in conflicting)}; "
            f"целевая дата {target:%d.%m.%Y} — не отправляю"
        )
        return None
    elif title_date == target and len(docx_atts) == 1:
        chosen = docx_atts[0]
        source = "title"
        log(
            f"Объявление {ann_id}: в имени файла «{chosen.get('fileName')}» нет даты, "
            f"беру дату из заголовка {title_date:%d.%m.%Y} (DOCX один)"
        )
    elif title_date == target:
        log(
            f"⚠️ Объявление {ann_id}: дата в заголовке {title_date:%d.%m.%Y}, но в объявлении "
            f"{len(docx_atts)} DOCX без даты в имени — однозначно выбрать нельзя, не отправляю"
        )
        return None
    else:
        reason = "несколько DOCX без даты" if len(docx_atts) > 1 else "дата не найдена"
        log(f"⏭ Объявление {ann_id}: не удалось определить дату замены ({reason}) — пропуск")
        return None

    att_id = str(chosen.get("attachmentId") or "")
    file_name = chosen.get("fileName") or "zamena.docx"
    if not att_id:
        log(f"⚠️ Объявление {ann_id}: у выбранного вложения нет attachmentId — пропуск")
        return None

    content = download_attachment(att_id)
    try:
        lessons_text = extract_class_10_from_docx(content)
    except Exception as e:
        raise ReplacementLookupError(
            f"не удалось разобрать DOCX «{file_name}» (id {att_id}): {e}"
        )
    digest = hashlib.sha256(content).hexdigest()
    log(
        f"✅ Выбрано вложение «{file_name}» (id {att_id}) объявления {ann_id}, "
        f"дата {target:%d.%m.%Y}, источник: {source}, sha256={digest}"
    )
    return FoundReplacement(
        replacement_date=target,
        announcement_id=ann_id,
        title=title,
        attachment_id=att_id,
        file_name=file_name,
        sha256=digest,
        download_url=f"{BASE_HOST}/api/mobile/attachments/{att_id}",
        date_source=source,
        lessons_text=lessons_text,
        file_bytes=content,
        announcement=ann,
        attachment=chosen,
    )

def find_replacement_for_date(target_date, announcements=None):
    """Ищет замену на указанную дату среди объявлений (новые первыми)."""
    target = _as_date(target_date)
    anns = announcements if announcements is not None else fetch_sorted_announcements()
    log(f"🔎 Поиск замены на {target:%d.%m.%Y} среди {len(anns)} объявлений")
    for ann in anns:
        found = find_replacement_in_announcement(ann, target)
        if found is not None:
            log(
                f"🎯 Найдена замена на {found.date_label}: объявление {found.announcement_id}, "
                f"файл «{found.file_name}», sha256={found.sha256[:16]}…"
            )
            return found
    log(f"📭 Замена на {target:%d.%m.%Y} не найдена")
    return None

def compute_ann_signature(ann, file_bytes=None):
    parts = [
        str(ann.get("announcementId", "")),
        str(ann.get("title", "")),
        str((ann.get("author") or {}).get("name", ""))
    ]
    for att in ann.get("attachments") or []:
        parts.append(f"{att.get('attachmentId')}:{att.get('fileName')}")
    if file_bytes is not None:
        parts.append(hashlib.sha256(file_bytes).hexdigest())
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()

def build_ann_text(ann, prefix="🔔", preloaded_bytes=None, attachment=None, preloaded_text=None):
    title = (ann.get("title") or "Замена уроков").strip()
    author_name = ann.get("author", {}).get("name", "Администрация")
    attachments = ann.get("attachments") or []

    parsed_lessons = ""
    download_failed = False

    if preloaded_text is not None:
        parsed_lessons = preloaded_text
    elif attachment or attachments:
        att = attachment or attachments[0]
        att_id = att.get("attachmentId")
        file_name = att.get("fileName") or "zamena.docx"
        dl_url = f"{BASE_HOST}/api/mobile/attachments/{att_id}"
        try:
            if preloaded_bytes is not None:
                content = preloaded_bytes
                ok = True
            else:
                dl_resp = ns_get(dl_url, timeout=30)
                ok = dl_resp.status_code == 200
                content = dl_resp.content if ok else b""
            if ok:
                if file_name.lower().endswith(".docx"):
                    parsed_lessons = extract_class_10_from_docx(content)
            else:
                download_failed = True
        except Exception as e:
            download_failed = True
            print(f"⚠️ Ошибка скачивания файла: {e}", flush=True)

    day_phrase = extract_day_phrase(title)

    if download_failed:
        return f"{prefix} {title}\n👤 {author_name}\n\n⚠️ Не удалось скачать файл с заменами. Попробуй через минуту."
    elif parsed_lessons:
        return f"{prefix} {title}\n👤 {author_name}\n\n{parsed_lessons}"
    else:
        return f"{prefix} {title}\n👤 {author_name}\n\n✅ Замены {day_phrase} для 10/10а класса нету."

def send_ann_to_vk(ann, peer_id, prefix="🔔", pin=False, preloaded_bytes=None, attachment=None,
                   preloaded_text=None):
    msg_text = build_ann_text(
        ann, prefix=prefix, preloaded_bytes=preloaded_bytes,
        attachment=attachment, preloaded_text=preloaded_text
    )
    if pin:
        msg_id = send_and_pin_vk_message(peer_id, msg_text)
        if msg_id:
            update_pin_state(vk_peer=peer_id, vk_msg=msg_id)
    else:
        msg_id = send_vk_message(peer_id, msg_text)
    return msg_id

def send_ann_to_tg(ann, chat_id=None, prefix="🔔", pin=False, preloaded_bytes=None, attachment=None,
                   preloaded_text=None):
    cid = chat_id or get_tg_chat_id()
    if not (TG_API and cid):
        return None
    msg_text = build_ann_text(
        ann, prefix=prefix, preloaded_bytes=preloaded_bytes,
        attachment=attachment, preloaded_text=preloaded_text
    )
    msg_id = tg_send_text(msg_text, chat_id=cid)
    if pin and msg_id:
        old = load_pinned_info()
        if old.get("tg_msg_id") and old.get("tg_msg_id") != msg_id and old.get("tg_chat_id") == cid:
            tg_unpin_message(cid, old.get("tg_msg_id"))
        tg_pin_message(cid, msg_id)
        update_pin_state(tg_chat=cid, tg_msg=msg_id)
    return msg_id

def process_and_send_ann(ann, peer_id=None, prefix="🔔", pin=False, to_tg=True, preloaded_bytes=None,
                         attachment=None, to_vk=True, preloaded_text=None, on_platform_sent=None):
    target_vk = peer_id if peer_id is not None else get_target_peer_id()
    results = {"vk": None, "tg": None}
    if to_vk:
        results["vk"] = send_ann_to_vk(
            ann, target_vk, prefix=prefix, pin=pin,
            preloaded_bytes=preloaded_bytes, attachment=attachment, preloaded_text=preloaded_text
        )
        if on_platform_sent:
            on_platform_sent("vk", results["vk"])
    if to_tg and TG_API and get_tg_chat_id():
        results["tg"] = send_ann_to_tg(
            ann, get_tg_chat_id(), prefix=prefix, pin=pin,
            preloaded_bytes=preloaded_bytes, attachment=attachment, preloaded_text=preloaded_text
        )
        if on_platform_sent:
            on_platform_sent("tg", results["tg"])
    return results

def fetch_sorted_announcements():
    url = f"{BASE_HOST}/api/mobile/announcements?studentId={STUDENT_ID}&lng=ru&appVersion=2.0.6"
    resp = ns_get(url, timeout=30)
    resp.raise_for_status()
    return sorted(resp.json(), key=lambda x: int(x.get("announcementId", 0)), reverse=True)

def _overall_status(record):
    statuses = [record.get("vk_status"), record.get("tg_status")]
    if all(s in ("sent", "skipped") for s in statuses):
        return "sent"
    if any(s == "sent" for s in statuses):
        return "partial"
    if all(s == "failed" for s in statuses):
        return "failed"
    return "pending"

def _coerce_msk_datetime(value):
    current = value or now_msk()
    if not isinstance(current, datetime):
        current = datetime.combine(current, datetime.min.time(), tzinfo=MSK_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=MSK_TZ)
    return current.astimezone(MSK_TZ)

def check_new_announcements(force_notify_peer=None, now=None):
    """Автоматический мониторинг: ищет замену строго на завтра (по МСК).

    Отправляет сразу после обнаружения, независимо от времени суток.
    Повторная отправка — только если изменилось содержимое DOCX (SHA-256).
    """
    global LAST_CHECK_STR
    current = _coerce_msk_datetime(now)
    tomorrow = current.date() + timedelta(days=1)
    LAST_CHECK_STR = current.strftime("%d.%m %H:%M:%S")

    log(
        f"🔍 Проверка NetSchool: сейчас {current:%d.%m.%Y %H:%M:%S} MSK, "
        f"цель авто-рассылки {tomorrow:%d.%m.%Y}"
    )

    state = load_state()
    announcements = fetch_sorted_announcements()
    log(f"Получено объявлений: {len(announcements)}")

    state_changed = False
    for ann in announcements:
        if is_replacement_ann(ann):
            continue
        ann_id = str(ann.get("announcementId"))
        sig = compute_ann_signature(ann)
        if state["announcements"].get(ann_id) != sig:
            state["announcements"][ann_id] = sig
            state_changed = True

    tg_configured = bool(TG_API and get_tg_chat_id())
    found_new = False

    for ann in reversed(announcements):
        if not is_replacement_ann(ann):
            continue
        ann_id = str(ann.get("announcementId"))
        title = (ann.get("title") or "").strip()
        log(
            f"Объявление {ann_id}: «{title}», вложений: "
            f"{len(ann.get('attachments') or [])}"
        )
        try:
            found = find_replacement_in_announcement(ann, tomorrow)
        except ReplacementLookupError as e:
            log(
                f"⚠️ Объявление {ann_id}: {e}; файл не отмечен обработанным, "
                f"повторю на следующей проверке"
            )
            continue
        if found is None:
            continue

        records = state["replacements"].setdefault(found.date_iso, {})
        record = records.get(found.sha256)
        is_update = bool(records) and record is None
        vk_done = bool(record) and record.get("vk_status") == "sent"
        tg_done = (not tg_configured) or (
            bool(record) and record.get("tg_status") in ("sent", "skipped")
        )

        if vk_done and tg_done:
            log(
                f"↩️ Замена на {found.date_label} (sha256={found.sha256[:16]}…) "
                f"уже отправлена — пропуск"
            )
            continue

        prefix = "🔄 Замена обновлена!" if is_update else "🚨 Вышла новая замена!"
        log(
            f"{'🔄 Обнаружена обновлённая' if is_update else '🆕 Обнаружена новая'} замена "
            f"на {found.date_label}: объявление {found.announcement_id}, "
            f"вложение {found.attachment_id} «{found.file_name}», "
            f"sha256={found.sha256[:16]}…, источник даты: {found.date_source}"
        )

        if record is None:
            record = _normalize_state_record(found.date_iso, found.sha256, {})
            records[found.sha256] = record
            record["first_seen"] = current.isoformat()
        record.update({
            "announcement_id": found.announcement_id,
            "attachment_id": found.attachment_id,
            "file_name": found.file_name,
            "title": found.title,
            "date_source": found.date_source,
            "updated_at": current.isoformat(),
        })
        if not tg_configured:
            record["tg_status"] = "skipped"
        record["status"] = _overall_status(record)
        save_state(state)

        def on_platform_sent(platform, msg_id, record=record, found=found, state=state, current=current):
            platform_name = "ВК" if platform == "vk" else "Telegram"
            record[f"{platform}_status"] = "sent" if msg_id else "failed"
            if msg_id:
                record["last_error"] = ""
                log(
                    f"✅ Замена на {found.date_label} отправлена в {platform_name} "
                    f"(msg_id={msg_id}, sha256={found.sha256[:16]}…)"
                )
            else:
                record["last_error"] = f"не удалось отправить в {platform_name}"
                log(
                    f"❌ Ошибка отправки замены на {found.date_label} в {platform_name} "
                    f"(sha256={found.sha256[:16]}…)"
                )
            record["status"] = _overall_status(record)
            record["updated_at"] = current.isoformat()
            save_state(state)

        process_and_send_ann(
            replacement_announcement(found),
            peer_id=None,
            prefix=prefix,
            pin=True,
            to_vk=not vk_done,
            to_tg=tg_configured and not tg_done,
            preloaded_bytes=found.file_bytes,
            preloaded_text=found.lessons_text,
            attachment=found.attachment,
            on_platform_sent=on_platform_sent,
        )
        found_new = True

    if state_changed:
        save_state(state)
    if force_notify_peer and not found_new:
        send_vk_message(force_notify_peer, "✅ Новых замен в NetSchool пока нет.")
    return found_new

# ---------- ДЗ ----------
def get_assignment_attachments(assignment_id):
    endpoints = [
        f"{BASE_HOST}/api/mobile/assignments/{assignment_id}/attachments?studentId={STUDENT_ID}&lng=ru&appVersion=2.0.6",
        f"{BASE_HOST}/api/mobile/assignments/{assignment_id}?studentId={STUDENT_ID}&lng=ru&appVersion=2.0.6"
    ]
    files_data = []
    for ep in endpoints:
        try:
            r = ns_get(ep, timeout=25)
            if r.status_code == 200:
                data = r.json()
                att_list = data if isinstance(data, list) else data.get("attachments", [])
                for att in att_list:
                    att_id = att.get("attachmentId") or att.get("id")
                    fname = att.get("fileName") or att.get("name") or f"dz_{att_id}.file"
                    if att_id:
                        dl = ns_get(f"{BASE_HOST}/api/mobile/attachments/{att_id}", timeout=30)
                        if dl.status_code == 200:
                            files_data.append((safe_filename(fname), dl.content))
                if files_data:
                    break
        except Exception as e:
            print(f"⚠️ Ошибка вложений ДЗ {assignment_id}: {e}", flush=True)
    return files_data

def build_homework_data(target_date, vk_peer_id=None, upload_to_vk=False, note=None):
    date_str = target_date.strftime("%Y-%m-%d")
    display_date = target_date.strftime("%d.%m.%Y")
    weekdays = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
    weekday = weekdays[target_date.weekday()]
    note_suffix = f" ({note})" if note else ""

    cm_url = f"{BASE_HOST}/api/mobile/classmeetings?studentIds={STUDENT_ID}&startDate={date_str}&endDate={date_str}&lng=ru&appVersion=2.0.6"
    cm_resp = ns_get(cm_url, timeout=30)
    cm_resp.raise_for_status()
    lessons = cm_resp.json()

    if not lessons:
        return f"📭 {weekday}, {display_date}{note_suffix}\n\nУроков в расписании нет (выходной или каникулы).", [], []

    assignment_ids = []
    for lesson in lessons:
        a_ids = lesson.get("assignmentId") or []
        if isinstance(a_ids, list):
            assignment_ids.extend(a_ids)
        elif a_ids:
            assignment_ids.append(a_ids)

    assignments_by_cm = {}
    if assignment_ids:
        params_str = "&".join(f"assignmentId={aid}" for aid in assignment_ids)
        as_url = f"{BASE_HOST}/api/mobile/assignments?studentId={STUDENT_ID}&{params_str}&lng=ru&appVersion=2.0.6"
        as_resp = ns_get(as_url, timeout=30)
        as_resp.raise_for_status()
        for item in as_resp.json():
            cm_id = item.get("classmeetingId")
            assignments_by_cm.setdefault(cm_id, []).append(item)

    with_hw = []
    without_hw = []
    vk_attachments = []
    tg_files = []
    att_counter = 0

    for lesson in lessons:
        subj = (lesson.get("subjectName") or "Предмет").strip()
        cm_id = lesson.get("classmeetingId")
        lesson_tasks = assignments_by_cm.get(cm_id, [])

        valid_tasks = []
        lesson_atts = []

        for item in lesson_tasks:
            name = (item.get("assignmentName") or "").strip()
            desc = (item.get("description") or "").strip()
            has_att = item.get("attachmentsExists", False)
            aid = item.get("assignmentId")

            if name and name.lower() not in ["не задано", "не предусмотрено"]:
                task_lines = [name]
                if desc and desc != name:
                    task_lines.append(desc)

                if has_att and aid:
                    files = get_assignment_attachments(aid)
                    if files:
                        task_lines.append(f"📎 Файлов: {len(files)}")
                        for fname, fbytes in files:
                            try:
                                att_counter += 1
                                if upload_to_vk and vk_peer_id is not None:
                                    vk_att = upload_bytes_to_vk(vk_peer_id, fbytes, f"{subj}_{fname}")
                                    vk_attachments.append(vk_att)
                                lesson_atts.append(att_counter)
                                tg_files.append((f"{subj}_{fname}", fbytes))
                            except Exception as e:
                                print(f"⚠️ Ошибка загрузки файла ДЗ в ВК: {e}", flush=True)

                valid_tasks.append("\n   ".join(task_lines))

        if valid_tasks:
            block = f"📘 {subj}\n   " + "\n\n   ".join(valid_tasks)
            if lesson_atts:
                block += f"\n   📎 Вложения: {', '.join(f'[{i}]' for i in lesson_atts)}"
            with_hw.append(block)
        else:
            without_hw.append(subj)

    header = f"📚 Домашнее задание\n🗓 {weekday}, {display_date}{note_suffix}"

    if not with_hw:
        msg_text = f"{header}\n\n✅ Домашнего задания нет ни по одному предмету."
    else:
        parts = [header, "", "— Домашнее задание —", ""]
        parts.append("\n\n".join(with_hw))
        if without_hw:
            parts.append("")
            parts.append("— Без ДЗ —")
            parts.append(", ".join(without_hw))
        msg_text = "\n".join(parts)

    return msg_text, vk_attachments, tg_files

def fetch_and_send_homework(peer_id, target_date, to_tg=False, note=None):
    msg_text, vk_attachments, tg_files = build_homework_data(
        target_date, vk_peer_id=peer_id, upload_to_vk=True, note=note
    )
    send_vk_message(peer_id, msg_text, attachments=vk_attachments[:10])
    if to_tg and TG_API and get_tg_chat_id():
        tg_send_text(msg_text)
        for fname, fbytes in tg_files[:10]:
            tg_send_file(fbytes, fname)

def send_homework_to_tg(chat_id, target_date, note=None):
    msg_text, _, tg_files = build_homework_data(
        target_date, vk_peer_id=None, upload_to_vk=False, note=note
    )
    tg_send_text(msg_text, chat_id=chat_id)
    for fname, fbytes in tg_files[:10]:
        try:
            tg_send_file(fbytes, fname, chat_id=chat_id)
        except Exception as e:
            print(f"⚠️ Ошибка файла ТГ: {e}", flush=True)

def normalize_date_expr(expr):
    expr = (expr or "").strip().lower().replace("ё", "е")
    expr = re.sub(r"\s+", " ", expr)
    expr = re.sub(r"[\s.,!?;:]+$", "", expr)
    expr = re.sub(r"^(?:на|в|во)\s+", "", expr)
    expr = re.sub(r"\s+(?:числа|число)$", "", expr)
    return expr

def make_date_label(target_date, note=None):
    label = target_date.strftime("%d.%m.%Y")
    if note:
        label += f" ({WEEKDAY_NAMES[target_date.weekday()]} {note})"
    return label

def resolve_date_expr(expr, today=None, default_offset=1, command_hint="дз"):
    today = today or datetime.now(MSK_TZ).date()
    expr = normalize_date_expr(expr)

    if not expr:
        return today + timedelta(days=default_offset), None

    if expr in RELATIVE_DATES:
        return today + timedelta(days=RELATIVE_DATES[expr]), None

    weekday_idx = WEEKDAY_ALIASES.get(expr)
    if weekday_idx is None:
        for stem, idx in WEEKDAY_STEMS:
            if expr.startswith(stem):
                weekday_idx = idx
                break

    if weekday_idx is not None:
        monday = today - timedelta(days=today.weekday())
        return monday + timedelta(days=weekday_idx), "текущей недели"

    m = re.fullmatch(r"(\d{1,2})(?:[./-](\d{1,2})(?:[./-](\d{2,4}))?)?", expr)
    if not m:
        raise ValueError(
            f"Не понял дату. Примеры: {command_hint} 15.12, {command_hint} 15.12.2026, "
            f"{command_hint} на понедельник, {command_hint} послезавтра."
        )

    day = int(m.group(1))
    month = int(m.group(2)) if m.group(2) else today.month
    if m.group(3):
        year = int(m.group(3))
        if year < 100:
            year += 2000
    else:
        year = today.year

    try:
        return date(year, month, day), None
    except ValueError:
        raise ValueError(f"Такой даты нет: {day:02d}.{month:02d}.{year}.")

def resolve_homework_date(expr, today=None):
    return resolve_date_expr(expr, today=today, default_offset=1, command_hint="дз")

def extract_command_expr(text, aliases):
    for alias in sorted(aliases, key=len, reverse=True):
        if text == alias:
            return ""
        if text.startswith(alias + " "):
            return text[len(alias):].strip()
    return None

def extract_homework_expr(text):
    return extract_command_expr(text, HOMEWORK_ALIASES)

def handle_homework_request(peer_id, expr):
    try:
        target_date, note = resolve_date_expr(expr, default_offset=1, command_hint="дз")
    except ValueError as e:
        send_vk_message(peer_id, f"❌ {e}")
        return

    date_label = make_date_label(target_date, note)
    send_vk_message(peer_id, f"⏳ Получаю домашнее задание на {date_label}...")
    try:
        fetch_and_send_homework(peer_id, target_date, to_tg=False, note=note)
    except Exception as e:
        send_vk_message(peer_id, f"❌ Ошибка получения ДЗ: {e}")

# ---------- Проверка 3 уроков ----------
def count_lessons_from_text(text):
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    if not lines:
        return 0
    nums = [l for l in lines if re.match(r'^\d+[\s.)-]', l)]
    if nums:
        return len(nums)
    return len([l for l in lines if not l.startswith("📚")])

def is_three_lessons_today():
    try:
        found = find_replacement_for_date(now_msk().date())
        if found and found.lessons_text:
            return count_lessons_from_text(found.lessons_text) == 3
    except Exception as e:
        print(f"⚠️ Ошибка проверки замен на 3 урока: {e}", flush=True)
    try:
        today = datetime.now(MSK_TZ).strftime("%Y-%m-%d")
        cm_url = f"{BASE_HOST}/api/mobile/classmeetings?studentIds={STUDENT_ID}&startDate={today}&endDate={today}&lng=ru&appVersion=2.0.6"
        cm_resp = ns_get(cm_url, timeout=30)
        if cm_resp.status_code == 200:
            return len(cm_resp.json()) == 3
    except Exception as e:
        print(f"⚠️ Ошибка проверки расписания: {e}", flush=True)
    return False

# ---------- Пересылка ВК -> ТГ ----------
def forward_vk_to_tg(msg):
    tg_cid = get_tg_chat_id()
    if not (TG_API and tg_cid):
        return False
    from_id = msg.get("from_id")
    sender = "Пользователь ВК"
    if from_id and from_id > 0:
        try:
            u = vk.users.get(user_ids=from_id)[0]
            sender = f"{u.get('first_name','')} {u.get('last_name','')}".strip() or sender
        except Exception:
            pass
    elif from_id is not None and from_id < 0:
        sender = "Сообщество ВК"
    text = (msg.get("text") or "").strip()
    atts = msg.get("attachments") or []
    sent_something = False
    sent_photo = False
    for att in atts:
        if att.get("type") == "photo":
            sizes = (att.get("photo") or {}).get("sizes") or []
            if sizes:
                url = sizes[-1].get("url")
                if url:
                    try:
                        caption = f"💬 Из ВК | {sender}" + (f"\n{text}" if text else "")
                        resp = requests.post(
                            f"{TG_API}/sendPhoto",
                            json={"chat_id": tg_cid, "photo": url, "caption": caption[:1024]},
                            timeout=30
                        ).json()
                        if resp.get("ok"):
                            sent_photo = True
                            sent_something = True
                            text = ""
                    except Exception:
                        pass
    extras = []
    for att in atts:
        t = att.get("type")
        if t == "doc":
            doc = att.get("doc") or {}
            extras.append(f"📎 {doc.get('title', 'Документ')}")
        elif t == "audio":
            extras.append("🎵 Аудио")
        elif t == "video":
            extras.append("🎬 Видео")
        elif t and t != "photo":
            extras.append(f"📎 {t}")
    if extras:
        text = (text + "\n" if text else "") + " ".join(extras)
    if text:
        result = tg_send_text(f"💬 Из ВК | {sender}:\n{text}", chat_id=tg_cid)
        if result is not None:
            sent_something = True
    return sent_something

def parse_vk_forward_command(clean_cmd):
    for alias in ("в тг", "переслать"):
        if clean_cmd == alias:
            return ""
        if clean_cmd.startswith(alias + " "):
            return clean_cmd[len(alias):].strip()
    return None

def handle_vk_forward_command(msg, payload_text):
    reply = msg.get("reply_message")
    if reply:
        target = dict(reply)
        if payload_text:
            reply_text = (reply.get("text") or "").strip()
            target["text"] = (reply_text + "\n" if reply_text else "") + payload_text
        return forward_vk_to_tg(target)
    if payload_text or (msg.get("attachments") or []):
        return forward_vk_to_tg({
            "from_id": msg.get("from_id"),
            "text": payload_text or "",
            "attachments": msg.get("attachments") or [],
        })
    return False

# ---------- Мониторинг и планировщик ----------
def background_monitor():
    print(
        f"🚀 Фоновый мониторинг NetSchool запущен! Интервал проверки: {CHECK_INTERVAL} сек",
        flush=True,
    )
    while True:
        try:
            check_new_announcements()
        except Exception as e:
            print(f"❌ Ошибка проверки: {e}", flush=True)
        time.sleep(CHECK_INTERVAL)

def scheduler_loop():
    print("⏰ Планировщик (09:00 открепление / 10:30 3 урока / 11:30 обед / 17:00 ДЗ) запущен!", flush=True)
    while True:
        try:
            now = datetime.now(MSK_TZ)
            today = now.strftime("%Y-%m-%d")
            state = load_sched_state()
            changed = False

            if now.hour == 9 and state.get("unpin_date") != today:
                info = load_pinned_info()
                if info:
                    if info.get("vk_peer_id") and info.get("vk_msg_id"):
                        try:
                            vk.messages.unpin(peer_id=info["vk_peer_id"], message_id=info["vk_msg_id"])
                            print(f"📌 Открепил ВК {info['vk_msg_id']}", flush=True)
                        except Exception as e:
                            print(f"⚠️ Не удалось открепить ВК: {e}", flush=True)
                    if info.get("tg_chat_id") and info.get("tg_msg_id"):
                        tg_unpin_message(info["tg_chat_id"], info["tg_msg_id"])
                        print(f"📌 Открепил ТГ {info['tg_msg_id']}", flush=True)
                    clear_pinned_info()
                state["unpin_date"] = today
                changed = True

            if now.weekday() < 5 and now.hour == 10 and now.minute >= 30 and state.get("three_lessons_checked") != today:
                if is_three_lessons_today():
                    text = "⏰ Сегодня всего 3 урока! Скоро будем кушать — приятного аппетита! 🍽"
                    send_vk_message(get_target_peer_id(), text)
                    tg_send_text(text)
                    print("🍽 Отправил напоминание про 3 урока и приятного аппетита", flush=True)
                state["three_lessons_checked"] = today
                changed = True

            if now.weekday() < 5 and now.hour == 11 and now.minute >= 30 and state.get("lunch_date") != today:
                text = "🍽 Скоро будем кушать! Приятного аппетита!"
                send_vk_message(get_target_peer_id(), text)
                tg_send_text(text)
                state["lunch_date"] = today
                changed = True
                print("🍽 Отправил обеденное напоминание", flush=True)

            if now.hour == 17 and state.get("dz_date") != today:
                target_peer = get_target_peer_id()
                try:
                    tomorrow = now + timedelta(days=1)
                    fetch_and_send_homework(target_peer, tomorrow, to_tg=True)
                    print(f"📚 Отправил ДЗ на {tomorrow.strftime('%d.%m.%Y')} в ВК и ТГ", flush=True)
                except Exception as e:
                    print(f"⚠️ Ошибка авто-ДЗ: {e}", flush=True)
                state["dz_date"] = today
                changed = True

            if changed:
                save_sched_state(state)
        except Exception as e:
            print(f"⚠️ Ошибка планировщика: {e}", flush=True)
        time.sleep(20)

# ---------- Админ-проверки ----------
def can_bind_vk(user_id, peer_id):
    if VK_ADMIN_IDS:
        return user_id in VK_ADMIN_IDS
    return (not os.path.exists(CHAT_FILE)) or (peer_id == get_target_peer_id())

def can_bind_tg(user_id, chat_id):
    if TG_ADMIN_IDS:
        return user_id in TG_ADMIN_IDS
    return (not os.path.exists(TG_CHAT_FILE)) or (chat_id == get_tg_chat_id())

# ---------- Ручной поиск замены ----------
def handle_manual_replacement_request(send_text, clean_cmd, send_found):
    """Общая логика ручных команд поиска замены (ВК и ТГ).

    До 15:00 по МСК ищет замену на сегодня, с 15:00 — на завтра.
    Явное «замена сегодня» / «замена на сегодня» всегда ищет на сегодня.
    Автоматический мониторинг эту функцию не использует (у него всегда завтра).
    """
    explicit_today = is_replacement_today_command(clean_cmd)
    target = resolve_manual_replacement_date(explicit_today=explicit_today)
    log(
        f"📨 Ручной запрос «{clean_cmd}»: целевая дата {target:%d.%m.%Y} "
        f"(сейчас {now_msk():%d.%m.%Y %H:%M:%S} MSK, явно сегодня: {explicit_today})"
    )
    send_text(f"⏳ Ищу замену на {target:%d.%m.%Y}...")
    try:
        found = find_replacement_for_date(target)
    except ReplacementLookupError as e:
        log(f"❌ Ручной поиск на {target:%d.%m.%Y}: {e}")
        send_text(f"❌ Ошибка получения замены: {e}")
        return
    if found:
        send_found(found)
    else:
        send_text(f"📭 Замена на {target:%d.%m.%Y} пока не опубликована.")

# ---------- ВК-команды + пересылка ВК->ТГ ----------
def listen_vk_commands():
    group_id = vk.groups.getById()[0]["id"]
    longpoll = VkBotLongPoll(vk_session, group_id)
    print("💬 Слушатель команд ВК запущен!", flush=True)

    for event in longpoll.listen():
        if event.type != VkBotEventType.MESSAGE_NEW:
            continue

        msg = event.object.message
        peer_id = msg.get("peer_id")
        from_id = msg.get("from_id")
        raw_text = (msg.get("text") or "").strip().lower()
        clean_cmd = raw_text.lstrip("/!.")

        homework_expr = extract_homework_expr(clean_cmd)
        forward_expr = parse_vk_forward_command(clean_cmd)

        if forward_expr is not None:
            if peer_id != get_target_peer_id():
                send_vk_message(peer_id, "⚠️ Пересылка в ТГ доступна только из привязанного чата.")
            else:
                try:
                    forwarded = handle_vk_forward_command(msg, forward_expr)
                except Exception as e:
                    print(f"⚠️ Ошибка пересылки ВК->ТГ: {e}", flush=True)
                    forwarded = False
                if forwarded:
                    send_vk_message(peer_id, "✅ Переслано в ТГ.")
                else:
                    send_vk_message(peer_id, "⚠️ Нечего пересылать. Ответь на сообщение или добавь текст после команды.")
            continue

        if clean_cmd in ["сюда", "автозамена", "привязать"]:
            if can_bind_vk(from_id, peer_id):
                set_target_peer_id(peer_id)
                send_vk_message(peer_id, f"✅ Чат сохранён (ID: {peer_id})! Все новые замены будут автоматически прилетать сюда.")
            else:
                send_vk_message(peer_id, f"⛔ Нет прав на привязку чата. Твой ID: {from_id}. Добавь его в VK_ADMIN_IDS.")

        elif is_replacement_command(clean_cmd):
            handle_manual_replacement_request(
                lambda text: send_vk_message(peer_id, text),
                clean_cmd,
                lambda found: send_ann_to_vk(
                    found.announcement, peer_id, prefix="📋", pin=True,
                    preloaded_bytes=found.file_bytes, preloaded_text=found.lessons_text,
                    attachment=found.attachment
                ),
            )

        elif homework_expr is not None:
            handle_homework_request(peer_id, homework_expr)

        elif clean_cmd in ["проверить", "обнови", "обновить"]:
            send_vk_message(peer_id, "⏳ Проверяю свежие объявления в NetSchool...")
            try:
                check_new_announcements(force_notify_peer=peer_id)
            except Exception as e:
                send_vk_message(peer_id, f"❌ Ошибка проверки: {e}")

        elif clean_cmd in ["звонки", "расписание звонков"]:
            bells = (
                "⏰ Расписание звонков:\n"
                "1 урок: 08:00 – 08:40\n"
                "2 урок: 08:55 – 09:35\n"
                "3 урок: 09:55 – 10:35\n"
                "4 урок: 10:55 – 11:35\n"
                "5 урок: 11:55 – 12:35\n"
                "6 урок: 12:45 – 13:25\n"
                "7 урок: 13:35 – 14:15"
            )
            send_vk_message(peer_id, bells)

        elif clean_cmd in ["статус", "пинг", "ping"]:
            uptime_min = int((time.time() - START_TIME) // 60)
            auto_target = now_msk().date() + timedelta(days=1)
            manual_target = get_replacement_target_date()
            status_msg = (
                f"🟢 Бот в сети!\n"
                f"⏱ Аптайм: {uptime_min} мин.\n"
                f"🔄 Последняя проверка NetSchool: {LAST_CHECK_STR}\n"
                f"🗓 Авто-цель (завтра): {auto_target:%d.%m.%Y}\n"
                f"🗓 Ручной поиск: {manual_target:%d.%m.%Y}\n"
                f"💬 Чат автозамен: {get_target_peer_id()}"
            )
            send_vk_message(peer_id, status_msg)

        elif clean_cmd in ["помощь", "команды", "help"]:
            help_text = (
                "🤖 Команды бота 10а:\n"
                "• замена / расписание — актуальная замена (до 15:00 МСК — на сегодня, с 15:00 — на завтра)\n"
                "• замена сегодня / замена на сегодня — замена на сегодня\n"
                "• дз / домашка / домашнее задание — ДЗ на завтра\n"
                "• дз сегодня / завтра / послезавтра / вчера / позавчера\n"
                "• дз на понедельник — ДЗ на день текущей недели\n"
                "• дз 17 / дз 17.12 / дз 17.12.26 / дз 17.12.2026 — ДЗ на дату\n"
                "• ответь «в тг» или «переслать» — переслать сообщение в Telegram\n"
                "• звонки — расписание звонков\n"
                "• проверить — проверить новые замены\n"
                "• статус — проверить работу бота\n"
                "• сюда — привязать чат (админ)"
            )
            send_vk_message(peer_id, help_text)

# ---------- ТГ-команды ----------
def listen_tg_commands():
    if not TG_API:
        return
    print("💬 Слушатель команд Telegram запущен!", flush=True)
    offset = None
    while True:
        try:
            params = {"timeout": 30}
            if offset is not None:
                params["offset"] = offset
            resp = requests.get(f"{TG_API}/getUpdates", params=params, timeout=40).json()
            if not resp.get("ok"):
                time.sleep(5)
                continue
            for upd in resp.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                if msg.get("from", {}).get("is_bot"):
                    continue
                chat_id = (msg.get("chat") or {}).get("id")
                user_id = (msg.get("from") or {}).get("id")
                text = (msg.get("text") or "").strip().lower()
                if not chat_id or not text:
                    continue

                clean_cmd = text.lstrip("/!.")
                if clean_cmd.startswith("@"):
                    parts = clean_cmd.split()
                    clean_cmd = " ".join(parts[1:]) if len(parts) > 1 else ""
                homework_expr = extract_homework_expr(clean_cmd)

                if clean_cmd in ["сюда", "привязать"]:
                    if can_bind_tg(user_id, chat_id):
                        set_tg_chat_id(chat_id)
                        tg_send_text(f"✅ Этот Telegram-чат сохранён (ID: {chat_id}).", chat_id=chat_id)
                    else:
                        tg_send_text(f"⛔ Нет прав. Твой ID: {user_id}", chat_id=chat_id)

                elif is_replacement_command(clean_cmd):
                    handle_manual_replacement_request(
                        lambda text: tg_send_text(text, chat_id=chat_id),
                        clean_cmd,
                        lambda found: send_ann_to_tg(
                            found.announcement, chat_id=chat_id, prefix="📋", pin=True,
                            preloaded_bytes=found.file_bytes, preloaded_text=found.lessons_text,
                            attachment=found.attachment
                        ),
                    )

                elif homework_expr is not None:
                    try:
                        target_date, note = resolve_date_expr(homework_expr, default_offset=1, command_hint="дз")
                    except ValueError as e:
                        tg_send_text(f"❌ {e}", chat_id=chat_id)
                    else:
                        date_label = make_date_label(target_date, note)
                        tg_send_text(f"⏳ Получаю ДЗ на {date_label}...", chat_id=chat_id)
                        try:
                            send_homework_to_tg(chat_id, target_date, note=note)
                        except Exception as e:
                            tg_send_text(f"❌ Ошибка: {e}", chat_id=chat_id)

                elif clean_cmd in ["звонки", "расписание звонков"]:
                    bells = (
                        "⏰ Расписание звонков:\n"
                        "1 урок: 08:00 – 08:40\n"
                        "2 урок: 08:55 – 09:35\n"
                        "3 урок: 09:55 – 10:35\n"
                        "4 урок: 10:55 – 11:35\n"
                        "5 урок: 11:55 – 12:35\n"
                        "6 урок: 12:45 – 13:25\n"
                        "7 урок: 13:35 – 14:15"
                    )
                    tg_send_text(bells, chat_id=chat_id)

                elif clean_cmd in ["помощь", "команды", "help"]:
                    help_text = (
                        "🤖 Команды бота 10а:\n"
                        "• замена / расписание — актуальная замена (до 15:00 МСК — на сегодня, с 15:00 — на завтра)\n"
                        "• замена сегодня / замена на сегодня — замена на сегодня\n"
                        "• дз / домашка / домашнее задание — ДЗ на завтра\n"
                        "• дз сегодня / завтра / послезавтра / вчера / позавчера\n"
                        "• дз на понедельник — ДЗ на день текущей недели\n"
                        "• дз 17 / дз 17.12 / дз 17.12.26 / дз 17.12.2026 — ДЗ на дату\n"
                        "• звонки — расписание звонков\n"
                        "• сюда — привязать этот чат"
                    )
                    tg_send_text(help_text, chat_id=chat_id)

        except Exception as e:
            print(f"⚠️ Ошибка ТГ-слушателя: {e}", flush=True)
            time.sleep(5)

if __name__ == "__main__":
    t1 = threading.Thread(target=background_monitor, daemon=True)
    t2 = threading.Thread(target=scheduler_loop, daemon=True)
    t3 = threading.Thread(target=listen_tg_commands, daemon=True)
    t1.start()
    t2.start()
    t3.start()
    while True:
        try:
            listen_vk_commands()
        except Exception as e:
            print(f"⚠️ Обрыв связи с ВК ({e}), переподключаюсь через 5 сек...", flush=True)
            time.sleep(5)
