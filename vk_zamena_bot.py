# импорт зависимостей
import time
import json
import os
import re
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

# --- Telegram ---
TG_TOKEN = os.getenv("TG_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")
TG_ADMIN_IDS = [int(x) for x in os.getenv("TG_ADMIN_IDS", "").split(",") if x.strip().isdigit()]
TG_API = f"https://api.telegram.org/bot{TG_TOKEN}" if TG_TOKEN else None

DATA_DIR = os.getenv("DATA_DIR", "/app/data" if os.path.exists("/app/data") else ".")
os.makedirs(DATA_DIR, exist_ok=True)

BASE_HOST = "https://giseo.rkomi.ru"
STATE_FILE = os.path.join(DATA_DIR, "seen_announcements.json")
CHAT_FILE = os.path.join(DATA_DIR, "target_chat.txt")
TG_CHAT_FILE = os.path.join(DATA_DIR, "tg_chat.txt")
CHECK_INTERVAL = 60
START_TIME = time.time()
LAST_CHECK_STR = "ещё не было"

MSK_TZ = ZoneInfo("Europe/Moscow")
PIN_FILE = os.path.join(DATA_DIR, "pinned_announcement.txt")
AUTO_DZ_TIME = (17, 0)   # 17:00 МСК — отправка ДЗ на завтра
AUTO_UNPIN_TIME = (9, 0) # 09:00 МСК — открепление замены

vk_session = vk_api.VkApi(token=VK_TOKEN)
vk = vk_session.get_api()

NS_HEADERS = {
    "Authorization": AUTH_TOKEN,
    "User-Agent": "okhttp/4.12.0",
    "Accept": "application/json"
}

def ns_get(url, timeout=30):
    return requests.get(url, headers=NS_HEADERS, timeout=timeout)

# ---------- ВК ----------
def get_target_peer_id():
    if os.path.exists(CHAT_FILE):
        try:
            with open(CHAT_FILE, "r", encoding="utf-8") as f:
                val = f.read().strip()
                if val.isdigit():
                    return int(val)
        except Exception:
            pass
    return DEFAULT_PEER_ID

def set_target_peer_id(peer_id):
    with open(CHAT_FILE, "w", encoding="utf-8") as f:
        f.write(str(peer_id))

def load_seen():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except Exception:
            pass
    return set()

def save_seen(seen_set):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(list(seen_set), f, ensure_ascii=False)

# ---------- ТГ ----------
def get_tg_chat_id():
    if os.path.exists(TG_CHAT_FILE):
        try:
            with open(TG_CHAT_FILE, "r", encoding="utf-8") as f:
                val = f.read().strip()
                if val:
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
    with open(TG_CHAT_FILE, "w", encoding="utf-8") as f:
        f.write(str(chat_id))

def tg_send_text(text, chat_id=None):
    cid = chat_id or get_tg_chat_id()
    if not TG_API or not cid:
        return None
    try:
        resp = requests.post(
            f"{TG_API}/sendMessage",
            json={"chat_id": cid, "text": text[:4096], "disable_web_page_preview": True},
            timeout=30
        )
        return resp.json()
    except Exception as e:
        print(f"⚠️ Ошибка отправки в ТГ: {e}", flush=True)
        return None

def tg_send_file(file_bytes, filename, caption=None, chat_id=None):
    cid = chat_id or get_tg_chat_id()
    if not TG_API or not cid:
        return None
    try:
        files = {"document": (filename, file_bytes)}
        data = {"chat_id": cid}
        if caption:
            data["caption"] = caption[:1024]
        resp = requests.post(f"{TG_API}/sendDocument", data=data, files=files, timeout=60)
        return resp.json()
    except Exception as e:
        print(f"⚠️ Ошибка отправки файла в ТГ: {e}", flush=True)
        return None

# ---------- Общие функции ----------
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

def upload_bytes_to_vk(peer_id, file_bytes, filename):
    ext = filename.lower()
    if ext.endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp")):
        upload_url = vk.photos.getMessagesUploadServer(peer_id=peer_id)["upload_url"]
        resp = requests.post(upload_url, files={"photo": (filename, file_bytes)}).json()
        saved = vk.photos.saveMessagesPhoto(
            photo=resp["photo"],
            server=resp["server"],
            hash=resp["hash"]
        )[0]
        return f"photo{saved['owner_id']}_{saved['id']}"
    else:
        upload_url = vk.docs.getMessagesUploadServer(type="doc", peer_id=peer_id)["upload_url"]
        resp = requests.post(upload_url, files={"file": (filename, file_bytes)}).json()
        saved = vk.docs.save(file=resp["file"], title=filename)["doc"]
        return f"doc{saved['owner_id']}_{saved['id']}"

def send_vk_message(peer_id, text, attachments=None):
    vk.messages.send(
        peer_id=peer_id,
        message=text[:4000],
        attachment=",".join(attachments) if attachments else None,
        random_id=get_random_id()
    )

def save_pinned_info(peer_id, cmid):
    with open(PIN_FILE, "w", encoding="utf-8") as f:
        json.dump({"peer_id": peer_id, "cmid": cmid, "date": datetime.now(MSK_TZ).strftime("%Y-%m-%d")}, f)

def load_pinned_info():
    if os.path.exists(PIN_FILE):
        try:
            with open(PIN_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return None

def clear_pinned_info():
    if os.path.exists(PIN_FILE):
        try:
            os.remove(PIN_FILE)
        except Exception:
            pass

def send_and_pin_vk_message(peer_id, text, attachments=None):
    """Отправляет сообщение и закрепляет его. Возвращает message_id."""
    resp = vk.messages.send(
        peer_id=peer_id,
        message=text[:4000],
        attachment=",".join(attachments) if attachments else None,
        random_id=get_random_id()
    )
    try:
        msg_id = resp if isinstance(resp, int) else resp.get("message_id")
    except Exception:
        msg_id = None

    if msg_id:
        try:
            vk.messages.pin(peer_id=peer_id, message_id=msg_id)
        except Exception as e:
            print(f"⚠️ Не удалось закрепить сообщение: {e}", flush=True)
    return msg_id

def build_ann_text(ann, prefix="🔔"):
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
            dl_resp = ns_get(dl_url, timeout=30)
            if dl_resp.status_code == 200:
                if file_name.lower().endswith(".docx"):
                    parsed_lessons = extract_class_10_from_docx(dl_resp.content)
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

def process_and_send_ann(ann, peer_id=None, prefix="🔔", pin=False, to_tg=True):
    msg_text = build_ann_text(ann, prefix=prefix)

    target = peer_id if peer_id is not None else get_target_peer_id()

    if pin:
        msg_id = send_and_pin_vk_message(target, msg_text)
        if msg_id:
            save_pinned_info(target, msg_id)
    else:
        send_vk_message(target, msg_text)

    if to_tg and TG_API and get_tg_chat_id():
        tg_send_text(msg_text)

def fetch_sorted_announcements():
    url = f"{BASE_HOST}/api/mobile/announcements?studentId={STUDENT_ID}&lng=ru&appVersion=2.0.6"
    resp = ns_get(url, timeout=30)
    resp.raise_for_status()
    return sorted(resp.json(), key=lambda x: int(x.get("announcementId", 0)), reverse=True)

def check_new_announcements(force_notify_peer=None):
    global LAST_CHECK_STR
    seen = load_seen()
    announcements = fetch_sorted_announcements()
    LAST_CHECK_STR = datetime.now(MSK_TZ).strftime("%d.%m %H:%M:%S")
    target_peer = get_target_peer_id()

    if not seen and announcements:
        for ann in announcements:
            seen.add(str(ann.get("announcementId")))
        save_seen(seen)
        print(f"✅ Запомнил {len(seen)} текущих объявлений. Автоотправка в чат {target_peer}.", flush=True)
        return False

    found_new = False
    for ann in reversed(announcements):
        ann_id = str(ann.get("announcementId"))
        title = ann.get("title") or ""
        if ann_id in seen:
            continue

        seen.add(ann_id)
        save_seen(seen)

        if any(w in title.lower() for w in ["замен", "расписан"]):
            found_new = True
            print(f"📢 Вышла новая замена: {title} -> отправляю в ВК и ТГ", flush=True)
            process_and_send_ann(ann, peer_id=None, prefix="🚨 Вышла новая замена!", pin=True, to_tg=True)

    if force_notify_peer and not found_new:
        send_vk_message(force_notify_peer, "✅ Новых замен в NetSchool пока нет.")
    return found_new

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
                            files_data.append((fname, dl.content))
                if files_data:
                    break
        except Exception as e:
            print(f"⚠️ Ошибка вложений ДЗ {assignment_id}: {e}", flush=True)
    return files_data

def build_homework_data(target_date, vk_peer_id=None):
    """Собирает ДЗ. Возвращает (msg_text, vk_attachments, tg_files)."""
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
                                if vk_peer_id is not None:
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

def fetch_and_send_homework(peer_id, target_date, to_tg=True):
    msg_text, vk_attachments, tg_files = build_homework_data(target_date, vk_peer_id=peer_id)
    send_vk_message(peer_id, msg_text, attachments=vk_attachments[:10])
    if to_tg and TG_API and get_tg_chat_id():
        tg_send_text(msg_text)
        for fname, fbytes in tg_files[:10]:
            tg_send_file(fbytes, fname)

def send_homework_to_tg(chat_id, target_date):
    msg_text, _, tg_files = build_homework_data(target_date, vk_peer_id=None)
    tg_send_text(msg_text, chat_id=chat_id)
    for fname, fbytes in tg_files[:10]:
        tg_send_file(fbytes, fname, chat_id=chat_id)

def parse_date_arg(text):
    """Понимает 17.11.27, 17.11.2027, 17-11-27, 17.11"""
    s = text.strip().replace("-", ".").replace("/", ".")
    parts = s.split(".")
    try:
        if len(parts) == 3:
            d, m, y = parts
            if len(y) == 2:
                y = "20" + y
            return datetime(int(y), int(m), int(d), tzinfo=MSK_TZ)
        elif len(parts) == 2:
            d, m = parts
            now = datetime.now(MSK_TZ)
            year = now.year
            dt = datetime(year, int(m), int(d), tzinfo=MSK_TZ)
            if dt.date() < now.date():
                dt = datetime(year + 1, int(m), int(d), tzinfo=MSK_TZ)
            return dt
    except Exception:
        return None
    return None

def background_monitor():
    print("🚀 Фоновый мониторинг NetSchool запущен!", flush=True)
    while True:
        try:
            check_new_announcements()
        except Exception as e:
            print(f"❌ Ошибка проверки: {e}", flush=True)
        time.sleep(CHECK_INTERVAL)

def scheduler_loop():
    print("⏰ Планировщик (09:00 открепление / 17:00 ДЗ) запущен!", flush=True)
    last_unpin_date = None
    last_dz_date = None

    while True:
        try:
            now = datetime.now(MSK_TZ)
            today = now.strftime("%Y-%m-%d")

            if now.hour == AUTO_UNPIN_TIME[0] and now.minute == AUTO_UNPIN_TIME[1] and last_unpin_date != today:
                info = load_pinned_info()
                if info:
                    try:
                        vk.messages.unpin(peer_id=info["peer_id"], message_id=info["cmid"])
                        print(f"📌 Открепил сообщение {info['cmid']} в чате {info['peer_id']}", flush=True)
                    except Exception as e:
                        print(f"⚠️ Не удалось открепить: {e}", flush=True)
                    clear_pinned_info()
                last_unpin_date = today

            if now.hour == AUTO_DZ_TIME[0] and now.minute == AUTO_DZ_TIME[1] and last_dz_date != today:
                target_peer = get_target_peer_id()
                try:
                    tomorrow = datetime.now(MSK_TZ) + timedelta(days=1)
                    fetch_and_send_homework(target_peer, tomorrow, to_tg=True)
                    print(f"📚 Отправил ДЗ на {tomorrow.strftime('%d.%m.%Y')} в ВК и ТГ", flush=True)
                except Exception as e:
                    print(f"⚠️ Ошибка авто-ДЗ: {e}", flush=True)
                last_dz_date = today

        except Exception as e:
            print(f"⚠️ Ошибка планировщика: {e}", flush=True)

        time.sleep(30)

# ---------- ВК-команды ----------
def listen_vk_commands():
    group_id = vk.groups.getById()[0]["id"]
    longpoll = VkBotLongPoll(vk_session, group_id)
    print("💬 Слушатель команд ВК запущен!", flush=True)

    for event in longpoll.listen():
        if event.type != VkBotEventType.MESSAGE_NEW:
            continue

        msg = event.object.message
        peer_id = msg.get("peer_id")
        raw_text = (msg.get("text") or "").strip().lower()
        clean_cmd = raw_text.lstrip("/!.")

        if clean_cmd in ["сюда", "автозамена", "привязать"]:
            set_target_peer_id(peer_id)
            send_vk_message(peer_id, f"✅ Чат сохранён (ID: {peer_id})! Все новые замены будут автоматически прилетать сюда.")

        elif clean_cmd in ["замена", "замены", "замена сегодня", "замена на сегодня", "расписание", "актуальная замена"]:
            send_vk_message(peer_id, "⏳ Получаю данные о заменах из NetSchool...")
            try:
                announcements = fetch_sorted_announcements()
                target_ann = next(
                    (a for a in announcements if any(w in (a.get("title") or "").lower() for w in ["замен", "расписан"])),
                    None
                )
                if target_ann:
                    process_and_send_ann(target_ann, peer_id, prefix="📋", to_tg=True)
                else:
                    send_vk_message(peer_id, "📭 Замен не найдено.")
            except Exception as e:
                send_vk_message(peer_id, f"❌ Ошибка получения замен: {e}")

        elif clean_cmd in ["дз", "домашка", "дз на завтра", "дз завтра", "домашка на завтра"]:
            send_vk_message(peer_id, "⏳ Получаю домашнее задание на завтра из дневника...")
            try:
                tomorrow = datetime.now(MSK_TZ) + timedelta(days=1)
                fetch_and_send_homework(peer_id, tomorrow, to_tg=True)
            except Exception as e:
                send_vk_message(peer_id, f"❌ Ошибка получения ДЗ: {e}")

        elif clean_cmd in ["дз сегодня", "дз на сегодня", "домашка сегодня"]:
            send_vk_message(peer_id, "⏳ Получаю домашнее задание на сегодня...")
            try:
                today = datetime.now(MSK_TZ)
                fetch_and_send_homework(peer_id, today, to_tg=True)
            except Exception as e:
                send_vk_message(peer_id, f"❌ Ошибка получения ДЗ: {e}")

        elif clean_cmd.startswith("дз ") or clean_cmd.startswith("домашка "):
            date_part = clean_cmd.split(" ", 1)[1].strip()
            dt = parse_date_arg(date_part)
            if not dt:
                send_vk_message(peer_id, "❌ Не понял дату. Пример: «дз 17.11.27» или «дз 17.11.2027»")
            else:
                send_vk_message(peer_id, f"⏳ Получаю ДЗ на {dt.strftime('%d.%m.%Y')}...")
                try:
                    fetch_and_send_homework(peer_id, dt, to_tg=True)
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
                "• замена — актуальная замена уроков для 10/10а\n"
                "• дз — домашнее задание на завтра (списком + файлы)\n"
                "• дз сегодня — домашнее задание на сегодня\n"
                "• дз 17.11.27 — ДЗ на указанную дату\n"
                "• звонки — расписание звонков\n"
                "• проверить — принудительно проверить новые замены\n"
                "• статус — проверить работу бота\n"
                "• сюда — привязать чат для автозамен"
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
                chat_id = (msg.get("chat") or {}).get("id")
                text = (msg.get("text") or "").strip().lower()
                if not chat_id or not text:
                    continue

                clean_cmd = text.lstrip("/!.")
                if text.startswith("@") or " " in text and text.split()[0].startswith("@"):
                    parts = text.split()
                    clean_cmd = " ".join(parts[1:]) if len(parts) > 1 else ""

                if clean_cmd in ["сюда", "привязать"] and (not TG_ADMIN_IDS or msg.get("from", {}).get("id") in TG_ADMIN_IDS):
                    set_tg_chat_id(chat_id)
                    tg_send_text(f"✅ Этот Telegram-чат сохранён (ID: {chat_id}).", chat_id=chat_id)

                elif clean_cmd in ["замена", "замены", "расписание", "актуальная замена"]:
                    tg_send_text("⏳ Получаю данные о заменах...", chat_id=chat_id)
                    try:
                        announcements = fetch_sorted_announcements()
                        target_ann = next(
                            (a for a in announcements if any(w in (a.get("title") or "").lower() for w in ["замен", "расписан"])),
                            None
                        )
                        if target_ann:
                            msg_txt = build_ann_text(target_ann, prefix="📋")
                            tg_send_text(msg_txt, chat_id=chat_id)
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

                elif clean_cmd.startswith("дз ") or clean_cmd.startswith("домашка "):
                    date_part = clean_cmd.split(" ", 1)[1].strip()
                    dt = parse_date_arg(date_part)
                    if not dt:
                        tg_send_text("❌ Не понял дату. Пример: «дз 17.11.27»", chat_id=chat_id)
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
                        "• замена — актуальная замена\n"
                        "• дз — ДЗ на завтра\n"
                        "• дз сегодня — ДЗ на сегодня\n"
                        "• дз 17.11.27 — ДЗ на дату\n"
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
