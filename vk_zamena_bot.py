#ммпорт зависимостей
import time
import json
import os
import re
import threading
from datetime import datetime, timedelta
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

DATA_DIR = os.getenv("DATA_DIR", "/app/data" if os.path.exists("/app/data") else ".")
os.makedirs(DATA_DIR, exist_ok=True)

BASE_HOST = "https://giseo.rkomi.ru"
STATE_FILE = os.path.join(DATA_DIR, "seen_announcements.json")
CHAT_FILE = os.path.join(DATA_DIR, "target_chat.txt")
CHECK_INTERVAL = 60
START_TIME = time.time()
LAST_CHECK_STR = "ещё не было"

vk_session = vk_api.VkApi(token=VK_TOKEN)
vk = vk_session.get_api()

NS_HEADERS = {
    "Authorization": AUTH_TOKEN,
    "User-Agent": "okhttp/4.12.0",
    "Accept": "application/json"
}

def ns_get(url, timeout=30):
    return requests.get(url, headers=NS_HEADERS, timeout=timeout)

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

def process_and_send_ann(ann, peer_id, prefix="🔔"):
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
        msg_text = f"{prefix} {title}\n👤 {author_name}\n\n⚠️ Не удалось скачать файл с заменами. Попробуй через минуту."
    elif parsed_lessons:
        msg_text = f"{prefix} {title}\n👤 {author_name}\n\n{parsed_lessons}"
    else:
        msg_text = f"{prefix} {title}\n👤 {author_name}\n\n✅ Замены {day_phrase} для 10/10а класса нету."

    send_vk_message(peer_id, msg_text)

def fetch_sorted_announcements():
    url = f"{BASE_HOST}/api/mobile/announcements?studentId={STUDENT_ID}&lng=ru&appVersion=2.0.6"
    resp = ns_get(url, timeout=30)
    resp.raise_for_status()
    return sorted(resp.json(), key=lambda x: int(x.get("announcementId", 0)), reverse=True)

def check_new_announcements(force_notify_peer=None):
    global LAST_CHECK_STR
    seen = load_seen()
    announcements = fetch_sorted_announcements()
    LAST_CHECK_STR = datetime.now().strftime("%d.%m %H:%M:%S")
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
            print(f"📢 Вышла новая замена: {title} -> отправляю в {target_peer}", flush=True)
            process_and_send_ann(ann, target_peer, prefix="🚨 Вышла новая замена!")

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

def fetch_and_send_homework(peer_id, target_date):
    date_str = target_date.strftime("%Y-%m-%d")
    display_date = target_date.strftime("%d.%m.%Y")

    cm_url = f"{BASE_HOST}/api/mobile/classmeetings?studentIds={STUDENT_ID}&startDate={date_str}&endDate={date_str}&lng=ru&appVersion=2.0.6"
    cm_resp = ns_get(cm_url, timeout=30)
    cm_resp.raise_for_status()
    lessons = cm_resp.json()

    if not lessons:
        send_vk_message(peer_id, f"📭 На {display_date} уроков в расписании нет (выходной или каникулы).")
        return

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

    lines = [f"📚 Домашнее задание на {display_date}:", ""]
    vk_attachments = []

    for idx, lesson in enumerate(lessons, start=1):
        subj = (lesson.get("subjectName") or "Предмет").strip()
        cm_id = lesson.get("classmeetingId")
        lesson_tasks = assignments_by_cm.get(cm_id, [])

        valid_tasks = []
        for item in lesson_tasks:
            name = (item.get("assignmentName") or "").strip()
            desc = (item.get("description") or "").strip()
            has_att = item.get("attachmentsExists", False)
            aid = item.get("assignmentId")

            if name and name.lower() not in ["не задано", "не предусмотрено"]:
                t_str = name
                if desc and desc != name:
                    t_str += f" ({desc})"
                if has_att:
                    t_str += " 📎"
                valid_tasks.append(t_str)

                if has_att and aid:
                    for fname, fbytes in get_assignment_attachments(aid):
                        try:
                            vk_att = upload_bytes_to_vk(peer_id, fbytes, f"{subj}_{fname}")
                            vk_attachments.append(vk_att)
                        except Exception as e:
                            print(f"⚠️ Ошибка загрузки файла ДЗ в ВК: {e}", flush=True)

        if valid_tasks:
            lines.append(f"{idx}. {subj}: {'; '.join(valid_tasks)}")
        else:
            lines.append(f"{idx}. {subj}: нету дз")

    send_vk_message(peer_id, "\n".join(lines), attachments=vk_attachments[:10])

def background_monitor():
    print("🚀 Фоновый мониторинг NetSchool запущен!", flush=True)
    while True:
        try:
            check_new_announcements()
        except Exception as e:
            print(f"❌ Ошибка проверки: {e}", flush=True)
        time.sleep(CHECK_INTERVAL)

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
                    process_and_send_ann(target_ann, peer_id, prefix="📋")
                else:
                    send_vk_message(peer_id, "📭 Замен не найдено.")
            except Exception as e:
                send_vk_message(peer_id, f"❌ Ошибка получения замен: {e}")

        elif clean_cmd in ["дз", "домашка", "дз на завтра", "дз завтра", "домашка на завтра"]:
            send_vk_message(peer_id, "⏳ Получаю домашнее задание на завтра из дневника...")
            try:
                tomorrow = datetime.now() + timedelta(days=1)
                fetch_and_send_homework(peer_id, tomorrow)
            except Exception as e:
                send_vk_message(peer_id, f"❌ Ошибка получения ДЗ: {e}")

        elif clean_cmd in ["дз сегодня", "дз на сегодня", "домашка сегодня"]:
            send_vk_message(peer_id, "⏳ Получаю домашнее задание на сегодня...")
            try:
                today = datetime.now()
                fetch_and_send_homework(peer_id, today)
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
                "• дз — домашнее задание на завтра (нумерованным списком + файлы)\n"
                "• дз сегодня — домашнее задание на сегодня\n"
                "• звонки — расписание звонков\n"
                "• проверить — принудительно проверить новые замены\n"
                "• статус — проверить работу бота\n"
                "• сюда — привязать чат для автозамен"
            )
            send_vk_message(peer_id, help_text)

if __name__ == "__main__":
    t = threading.Thread(target=background_monitor, daemon=True)
    t.start()
    while True:
        try:
            listen_vk_commands()
        except Exception as e:
            print(f"⚠️ Обрыв связи с ВК ({e}), переподключаюсь через 5 сек...", flush=True)
            time.sleep(5)
