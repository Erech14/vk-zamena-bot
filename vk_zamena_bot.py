# импорт зависимостей
import time
import json
import os
import re
import hashlib
import threading
from datetime import datetime, timedelta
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

CHECK_INTERVAL = 60
START_TIME = time.time()
LAST_CHECK_STR = "ещё не было"

MSK_TZ = ZoneInfo("Europe/Moscow")
AUTO_DZ_TIME = (17, 0)
AUTO_UNPIN_TIME = (9, 0)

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
    "замена", "замены", "замена сегодня", "замена на сегодня", "расписание", "актуальная замена",
    "дз", "домашка", "дз на завтра", "дз завтра", "домашка на завтра",
    "дз сегодня", "дз на сегодня", "домашка сегодня",
    "дз послезавтра", "дз на послезавтра", "домашка послезавтра",
    "дз вчера", "дз на вчера", "домашка вчера",
    "дз позавчера", "дз на позавчера", "домашка позавчера",
    "проверить", "обнови", "обновить",
    "звонки", "расписание звонков",
    "статус", "пинг", "ping",
    "помощь", "команды", "help"
}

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

def load_seen():
    with FILE_LOCK:
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return {str(k): str(v) for k, v in data.items()}, False
                if isinstance(data, list):
                    return {str(k): "" for k in data}, True
            except Exception:
                pass
    return {}, False

def save_seen(seen_dict):
    atomic_write(STATE_FILE, json.dumps(seen_dict, ensure_ascii=False))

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

def build_ann_text(ann, prefix="🔔", preloaded_bytes=None):
    title = (ann.get("title") or "Замена уроков").strip()
    author_name = ann.get("author", {}).get("name", "Администрация")
    attachments = ann.get("attachments") or []

    parsed_lessons = ""
    download_failed = False

    if attachments:
        att = attachments[0]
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

def send_ann_to_vk(ann, peer_id, prefix="🔔", pin=False, preloaded_bytes=None):
    msg_text = build_ann_text(ann, prefix=prefix, preloaded_bytes=preloaded_bytes)
    if pin:
        msg_id = send_and_pin_vk_message(peer_id, msg_text)
        if msg_id:
            update_pin_state(vk_peer=peer_id, vk_msg=msg_id)
    else:
        msg_id = send_vk_message(peer_id, msg_text)
    return msg_id

def send_ann_to_tg(ann, chat_id=None, prefix="🔔", pin=False, preloaded_bytes=None):
    cid = chat_id or get_tg_chat_id()
    if not (TG_API and cid):
        return None
    msg_text = build_ann_text(ann, prefix=prefix, preloaded_bytes=preloaded_bytes)
    msg_id = tg_send_text(msg_text, chat_id=cid)
    if pin and msg_id:
        old = load_pinned_info()
        if old.get("tg_msg_id") and old.get("tg_msg_id") != msg_id and old.get("tg_chat_id") == cid:
            tg_unpin_message(cid, old.get("tg_msg_id"))
        tg_pin_message(cid, msg_id)
        update_pin_state(tg_chat=cid, tg_msg=msg_id)
    return msg_id

def process_and_send_ann(ann, peer_id=None, prefix="🔔", pin=False, to_tg=True, preloaded_bytes=None):
    target_vk = peer_id if peer_id is not None else get_target_peer_id()
    send_ann_to_vk(ann, target_vk, prefix=prefix, pin=pin, preloaded_bytes=preloaded_bytes)
    if to_tg and TG_API and get_tg_chat_id():
        send_ann_to_tg(ann, get_tg_chat_id(), prefix=prefix, pin=pin, preloaded_bytes=preloaded_bytes)

def fetch_sorted_announcements():
    url = f"{BASE_HOST}/api/mobile/announcements?studentId={STUDENT_ID}&lng=ru&appVersion=2.0.6"
    resp = ns_get(url, timeout=30)
    resp.raise_for_status()
    return sorted(resp.json(), key=lambda x: int(x.get("announcementId", 0)), reverse=True)

def check_new_announcements(force_notify_peer=None):
    global LAST_CHECK_STR
    seen, is_legacy = load_seen()
    announcements = fetch_sorted_announcements()
    LAST_CHECK_STR = datetime.now(MSK_TZ).strftime("%d.%m %H:%M:%S")
    target_peer = get_target_peer_id()

    if is_legacy:
        for ann in announcements:
            ann_id = str(ann.get("announcementId"))
            preloaded = None
            atts = ann.get("attachments") or []
            if is_replacement_ann(ann) and atts:
                att_id = atts[0].get("attachmentId")
                fname = (atts[0].get("fileName") or "").lower()
                if att_id and fname.endswith(".docx"):
                    try:
                        dl = ns_get(f"{BASE_HOST}/api/mobile/attachments/{att_id}", timeout=30)
                        if dl.status_code == 200:
                            preloaded = dl.content
                    except Exception:
                        pass
            seen[ann_id] = compute_ann_signature(ann, preloaded)
        save_seen(seen)
        print("✅ Миграция seen_announcements.json на хеши выполнена.", flush=True)
        return False

    if not seen and announcements:
        for ann in announcements:
            ann_id = str(ann.get("announcementId"))
            seen[ann_id] = compute_ann_signature(ann)
        save_seen(seen)
        print(f"✅ Запомнил {len(seen)} текущих объявлений. Автоотправка в чат {target_peer}.", flush=True)
        return False

    found_new = False
    for ann in reversed(announcements):
        ann_id = str(ann.get("announcementId"))
        title = ann.get("title") or ""
        preloaded = None
        atts = ann.get("attachments") or []
        if is_replacement_ann(ann) and atts:
            att_id = atts[0].get("attachmentId")
            fname = (atts[0].get("fileName") or "").lower()
            if att_id and fname.endswith(".docx"):
                try:
                    dl = ns_get(f"{BASE_HOST}/api/mobile/attachments/{att_id}", timeout=30)
                    if dl.status_code == 200:
                        preloaded = dl.content
                except Exception:
                    pass

        sig = compute_ann_signature(ann, preloaded)
        prev_sig = seen.get(ann_id)

        if prev_sig is None:
            seen[ann_id] = sig
            save_seen(seen)
            if is_replacement_ann(ann):
                found_new = True
                print(f"📢 Новая замена: {title} -> ВК и ТГ", flush=True)
                process_and_send_ann(ann, peer_id=None, prefix="🚨 Вышла новая замена!", pin=True, to_tg=True, preloaded_bytes=preloaded)
        elif prev_sig != sig:
            seen[ann_id] = sig
            save_seen(seen)
            if is_replacement_ann(ann):
                found_new = True
                print(f"🔄 Замена обновлена: {title} -> ВК и ТГ", flush=True)
                process_and_send_ann(ann, peer_id=None, prefix="🔄 Замена обновлена!", pin=True, to_tg=True, preloaded_bytes=preloaded)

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

def build_homework_data(target_date, vk_peer_id=None, upload_to_vk=False):
    date_str = target_date.strftime("%Y-%m-%d")
    display_date = target_date.strftime("%d.%m.%Y")
    weekdays = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
    weekday = weekdays[target_date.weekday()]

    cm_url = f"{BASE_HOST}/api/mobile/classmeetings?studentIds={STUDENT_ID}&startDate={date_str}&endDate={date_str}&lng=ru&appVersion=2.0.6"
    cm_resp = ns_get(cm_url, timeout=30)
    cm_resp.raise_for_status()
    lessons = cm_resp.json()

    if not lessons:
        return f"📭 {weekday}, {display_date}\n\nУроков в расписании нет (выходной или каникулы).", [], []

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

    header = f"📚 Домашнее задание\n🗓 {weekday}, {display_date}"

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

def fetch_and_send_homework(peer_id, target_date, to_tg=False):
    msg_text, vk_attachments, tg_files = build_homework_data(target_date, vk_peer_id=peer_id, upload_to_vk=True)
    send_vk_message(peer_id, msg_text, attachments=vk_attachments[:10])
    if to_tg and TG_API and get_tg_chat_id():
        tg_send_text(msg_text)
        for fname, fbytes in tg_files[:10]:
            tg_send_file(fbytes, fname)

def send_homework_to_tg(chat_id, target_date):
    msg_text, _, tg_files = build_homework_data(target_date, vk_peer_id=None, upload_to_vk=False)
    tg_send_text(msg_text, chat_id=chat_id)
    for fname, fbytes in tg_files[:10]:
        try:
            tg_send_file(fbytes, fname, chat_id=chat_id)
        except Exception as e:
            print(f"⚠️ Ошибка файла ТГ: {e}", flush=True)

def parse_date_arg(text):
    s = text.strip().replace("-", ".").replace("/", ".")
    parts = [p for p in s.split(".") if p.strip()]
    try:
        now = datetime.now(MSK_TZ)
        if len(parts) == 1 and parts[0].isdigit():
            day = int(parts[0])
            month = now.month
            year = now.year
            dt = datetime(year, month, day, tzinfo=MSK_TZ)
            if dt.date() < now.date():
                next_month = month % 12 + 1
                next_year = year + (1 if month == 12 else 0)
                dt = datetime(next_year, next_month, day, tzinfo=MSK_TZ)
            return dt
        elif len(parts) == 2:
            d, m = parts
            year = now.year
            dt = datetime(year, int(m), int(d), tzinfo=MSK_TZ)
            if dt.date() < now.date() - timedelta(days=180):
                dt = datetime(year + 1, int(m), int(d), tzinfo=MSK_TZ)
            return dt
        elif len(parts) == 3:
            d, m, y = parts
            if len(y) == 2:
                y = "20" + y
            return datetime(int(y), int(m), int(d), tzinfo=MSK_TZ)
    except Exception:
        return None
    return None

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
        announcements = fetch_sorted_announcements()
        for ann in announcements:
            if not is_replacement_ann(ann):
                continue
            atts = ann.get("attachments") or []
            parsed = ""
            if atts:
                att_id = atts[0].get("attachmentId")
                fname = (atts[0].get("fileName") or "").lower()
                if att_id and fname.endswith(".docx"):
                    dl = ns_get(f"{BASE_HOST}/api/mobile/attachments/{att_id}", timeout=30)
                    if dl.status_code == 200:
                        parsed = extract_class_10_from_docx(dl.content)
            if parsed:
                return count_lessons_from_text(parsed) == 3
            break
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
    if not (TG_API and get_tg_chat_id()):
        return
    from_id = msg.get("from_id")
    if from_id is None or from_id <= 0:
        return
    sender = "Пользователь ВК"
    try:
        u = vk.users.get(user_ids=from_id)[0]
        sender = f"{u.get('first_name','')} {u.get('last_name','')}".strip() or sender
    except Exception:
        pass
    text = (msg.get("text") or "").strip()
    atts = msg.get("attachments") or []
    tg_cid = get_tg_chat_id()
    sent_photo = False
    for att in atts:
        if att.get("type") == "photo":
            sizes = (att.get("photo") or {}).get("sizes") or []
            if sizes:
                url = sizes[-1].get("url")
                if url:
                    try:
                        caption = f"💬 Из ВК | {sender}" + (f"\n{text}" if text else "")
                        requests.post(
                            f"{TG_API}/sendPhoto",
                            json={"chat_id": tg_cid, "photo": url, "caption": caption[:1024]},
                            timeout=30
                        )
                        sent_photo = True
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
    if text or not sent_photo:
        if text:
            tg_send_text(f"💬 Из ВК | {sender}:\n{text}", chat_id=tg_cid)

# ---------- Мониторинг и планировщик ----------
def background_monitor():
    print("🚀 Фоновый мониторинг NetSchool запущен!", flush=True)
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

        is_from_bot = (from_id is None or from_id <= 0 or (group_id and from_id == -group_id))
        is_cmd = (clean_cmd in BOT_COMMANDS) or clean_cmd.startswith("дз ") or clean_cmd.startswith("домашка ")

        # Пересылка ВК -> ТГ ТОЛЬКО из привязанного чата
        if peer_id == get_target_peer_id() and not is_from_bot and not is_cmd and not raw_text.startswith("/"):
            try:
                forward_vk_to_tg(msg)
            except Exception as e:
                print(f"⚠️ Ошибка пересылки ВК->ТГ: {e}", flush=True)

        if clean_cmd in ["сюда", "автозамена", "привязать"]:
            if can_bind_vk(from_id, peer_id):
                set_target_peer_id(peer_id)
                send_vk_message(peer_id, f"✅ Чат сохранён (ID: {peer_id})! Все новые замены будут автоматически прилетать сюда.")
            else:
                send_vk_message(peer_id, f"⛔ Нет прав на привязку чата. Твой ID: {from_id}. Добавь его в VK_ADMIN_IDS.")

        elif clean_cmd in ["замена", "замены", "замена сегодня", "замена на сегодня", "расписание", "актуальная замена"]:
            send_vk_message(peer_id, "⏳ Получаю данные о заменах из NetSchool...")
            try:
                announcements = fetch_sorted_announcements()
                target_ann = next((a for a in announcements if is_replacement_ann(a)), None)
                if target_ann:
                    send_ann_to_vk(target_ann, peer_id, prefix="📋", pin=True)
                else:
                    send_vk_message(peer_id, "📭 Замен не найдено.")
            except Exception as e:
                send_vk_message(peer_id, f"❌ Ошибка получения замен: {e}")

        elif clean_cmd in ["дз", "домашка", "дз на завтра", "дз завтра", "домашка на завтра"]:
            send_vk_message(peer_id, "⏳ Получаю домашнее задание на завтра из дневника...")
            try:
                tomorrow = datetime.now(MSK_TZ) + timedelta(days=1)
                fetch_and_send_homework(peer_id, tomorrow, to_tg=False)
            except Exception as e:
                send_vk_message(peer_id, f"❌ Ошибка получения ДЗ: {e}")

        elif clean_cmd in ["дз сегодня", "дз на сегодня", "домашка сегодня"]:
            send_vk_message(peer_id, "⏳ Получаю домашнее задание на сегодня...")
            try:
                today = datetime.now(MSK_TZ)
                fetch_and_send_homework(peer_id, today, to_tg=False)
            except Exception as e:
                send_vk_message(peer_id, f"❌ Ошибка получения ДЗ: {e}")

        elif clean_cmd in ["дз послезавтра", "дз на послезавтра", "домашка послезавтра"]:
            send_vk_message(peer_id, "⏳ Получаю домашнее задание на послезавтра...")
            try:
                dt = datetime.now(MSK_TZ) + timedelta(days=2)
                fetch_and_send_homework(peer_id, dt, to_tg=False)
            except Exception as e:
                send_vk_message(peer_id, f"❌ Ошибка получения ДЗ: {e}")

        elif clean_cmd in ["дз вчера", "дз на вчера", "домашка вчера"]:
            send_vk_message(peer_id, "⏳ Получаю домашнее задание на вчера...")
            try:
                dt = datetime.now(MSK_TZ) - timedelta(days=1)
                fetch_and_send_homework(peer_id, dt, to_tg=False)
            except Exception as e:
                send_vk_message(peer_id, f"❌ Ошибка получения ДЗ: {e}")

        elif clean_cmd in ["дз позавчера", "дз на позавчера", "домашка позавчера"]:
            send_vk_message(peer_id, "⏳ Получаю домашнее задание на позавчера...")
            try:
                dt = datetime.now(MSK_TZ) - timedelta(days=2)
                fetch_and_send_homework(peer_id, dt, to_tg=False)
            except Exception as e:
                send_vk_message(peer_id, f"❌ Ошибка получения ДЗ: {e}")

        elif clean_cmd.startswith("дз ") or clean_cmd.startswith("домашка "):
            date_part = clean_cmd.split(" ", 1)[1].strip()
            dt = parse_date_arg(date_part)
            if not dt:
                send_vk_message(peer_id, "❌ Не понял дату. Примеры: «дз 17», «дз 17.12», «дз 17.12.26»")
            else:
                send_vk_message(peer_id, f"⏳ Получаю ДЗ на {dt.strftime('%d.%m.%Y')}...")
                try:
                    fetch_and_send_homework(peer_id, dt, to_tg=False)
                except Exception as e:
                    send_vk_message(peer_id, f"❌ Ошибка получения ДЗ: {e}")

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
            status_msg = (
                f"🟢 Бот в сети!\n"
                f"⏱ Аптайм: {uptime_min} мин.\n"
                f"🔄 Последняя проверка NetSchool: {LAST_CHECK_STR}\n"
                f"💬 Чат автозамен: {get_target_peer_id()}"
            )
            send_vk_message(peer_id, status_msg)

        elif clean_cmd in ["помощь", "команды", "help"]:
            help_text = (
                "🤖 Команды бота 10а:\n"
                "• замена — актуальная замена (закрепляется)\n"
                "• дз — ДЗ на завтра\n"
                "• дз сегодня / дз вчера / дз позавчера / дз послезавтра\n"
                "• дз 17 / дз 17.12 / дз 17.12.26 — ДЗ на дату\n"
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

                if clean_cmd in ["сюда", "привязать"]:
                    if can_bind_tg(user_id, chat_id):
                        set_tg_chat_id(chat_id)
                        tg_send_text(f"✅ Этот Telegram-чат сохранён (ID: {chat_id}).", chat_id=chat_id)
                    else:
                        tg_send_text(f"⛔ Нет прав. Твой ID: {user_id}", chat_id=chat_id)

                elif clean_cmd in ["замена", "замены", "расписание", "актуальная замена"]:
                    tg_send_text("⏳ Получаю данные о заменах...", chat_id=chat_id)
                    try:
                        announcements = fetch_sorted_announcements()
                        target_ann = next((a for a in announcements if is_replacement_ann(a)), None)
                        if target_ann:
                            send_ann_to_tg(target_ann, chat_id=chat_id, prefix="📋", pin=True)
                        else:
                            tg_send_text("📭 Замен не найдено.", chat_id=chat_id)
                    except Exception as e:
                        tg_send_text(f"❌ Ошибка: {e}", chat_id=chat_id)

                elif clean_cmd in ["дз", "домашка", "дз на завтра", "дз завтра", "домашка на завтра"]:
                    tg_send_text("⏳ Получаю ДЗ на завтра...", chat_id=chat_id)
                    try:
                        tomorrow = datetime.now(MSK_TZ) + timedelta(days=1)
                        send_homework_to_tg(chat_id, tomorrow)
                    except Exception as e:
                        tg_send_text(f"❌ Ошибка: {e}", chat_id=chat_id)

                elif clean_cmd in ["дз сегодня", "дз на сегодня", "домашка сегодня"]:
                    tg_send_text("⏳ Получаю ДЗ на сегодня...", chat_id=chat_id)
                    try:
                        today = datetime.now(MSK_TZ)
                        send_homework_to_tg(chat_id, today)
                    except Exception as e:
                        tg_send_text(f"❌ Ошибка: {e}", chat_id=chat_id)

                elif clean_cmd in ["дз послезавтра", "дз на послезавтра", "домашка послезавтра"]:
                    tg_send_text("⏳ Получаю ДЗ на послезавтра...", chat_id=chat_id)
                    try:
                        dt = datetime.now(MSK_TZ) + timedelta(days=2)
                        send_homework_to_tg(chat_id, dt)
                    except Exception as e:
                        tg_send_text(f"❌ Ошибка: {e}", chat_id=chat_id)

                elif clean_cmd in ["дз вчера", "дз на вчера", "домашка вчера"]:
                    tg_send_text("⏳ Получаю ДЗ на вчера...", chat_id=chat_id)
                    try:
                        dt = datetime.now(MSK_TZ) - timedelta(days=1)
                        send_homework_to_tg(chat_id, dt)
                    except Exception as e:
                        tg_send_text(f"❌ Ошибка: {e}", chat_id=chat_id)

                elif clean_cmd in ["дз позавчера", "дз на позавчера", "домашка позавчера"]:
                    tg_send_text("⏳ Получаю ДЗ на позавчера...", chat_id=chat_id)
                    try:
                        dt = datetime.now(MSK_TZ) - timedelta(days=2)
                        send_homework_to_tg(chat_id, dt)
                    except Exception as e:
                        tg_send_text(f"❌ Ошибка: {e}", chat_id=chat_id)

                elif clean_cmd.startswith("дз ") or clean_cmd.startswith("домашка "):
                    date_part = clean_cmd.split(" ", 1)[1].strip()
                    dt = parse_date_arg(date_part)
                    if not dt:
                        tg_send_text("❌ Не понял дату. Примеры: «дз 17», «дз 17.12», «дз 17.12.26»", chat_id=chat_id)
                    else:
                        tg_send_text(f"⏳ Получаю ДЗ на {dt.strftime('%d.%m.%Y')}...", chat_id=chat_id)
                        try:
                            send_homework_to_tg(chat_id, dt)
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
                        "• замена — актуальная замена (закрепляется)\n"
                        "• дз — ДЗ на завтра\n"
                        "• дз сегодня / дз вчера / дз позавчера / дз послезавтра\n"
                        "• дз 17 / дз 17.12 / дз 17.12.26 — ДЗ на дату\n"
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
