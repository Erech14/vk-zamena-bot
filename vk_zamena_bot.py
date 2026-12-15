import os
from dotenv import load_dotenv
load_dotenv()
import time
import json
import os
import re
import threading
import requests
import vk_api
from vk_api.utils import get_random_id
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from io import BytesIO
from docx import Document
import os
from dotenv import load_dotenv

load_dotenv()  # Загружает переменные из файла .env

STUDENT_ID = os.getenv("STUDENT_ID")
AUTH_TOKEN = os.getenv("AUTH_TOKEN")
VK_TOKEN = os.getenv("VK_TOKEN")

# --- НАСТРОЙКИ ---
STUDENT_ID = os.getenv("STUDENT_ID")
AUTH_TOKEN = os.getenv("AUTH_TOKEN")

VK_TOKEN = os.getenv("VK_TOKEN")
DEFAULT_PEER_ID = 2000000001

BASE_HOST = "https://giseo." + "rkomi.ru"
STATE_FILE = "seen_announcements.json"
CHAT_FILE = "target_chat.txt"
CHECK_INTERVAL = 60  # Проверка каждую 1 минуту (60 сек)

vk_session = vk_api.VkApi(token=VK_TOKEN)
vk = vk_session.get_api()

MY_SOCKS_PROXY = {"http": "socks5h://5.129.194.48:1080", "https": "socks5h://5.129.194.48:1080"}

def ns_get(url, timeout=45):
    try:
        return requests.get(url, headers=NS_HEADERS, timeout=8)
    except Exception:
        pass
    return requests.get(url, headers=NS_HEADERS, proxies=MY_SOCKS_PROXY, timeout=timeout)

NS_HEADERS = {
    "Authorization": AUTH_TOKEN,
    "User-Agent": "okhttp/4.12.0",
    "Accept": "application/json"
}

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

    unique_results = list(dict.fromkeys(results))
    return "\n\n".join(unique_results)

def extract_day_phrase(title):
    m = re.search(r'(на\s+[а-яё]+\s*[\d.]*)', title, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return title

def send_vk_message_with_file(peer_id, text, file_bytes=None, filename="zamena.docx"):
    attachment_str = None
    if file_bytes:
        try:
            upload_url = vk.docs.getMessagesUploadServer(type="doc", peer_id=peer_id)["upload_url"]
            resp = requests.post(upload_url, files={"file": (filename, file_bytes)}).json()
            saved = vk.docs.save(file=resp["file"], title=filename)["doc"]
            attachment_str = f"doc{saved['owner_id']}_{saved['id']}"
        except Exception as e:
            print(f"⚠️ Не удалось прикрепить файл в ВК: {e}", flush=True)

    vk.messages.send(
        peer_id=peer_id,
        message=text[:4000],
        attachment=attachment_str,
        random_id=get_random_id()
    )

def process_and_send_ann(ann, peer_id, prefix="🔔"):
    title = (ann.get("title") or "Замена уроков").strip()
    author_name = ann.get("author", {}).get("name", "Администрация")
    attachments = ann.get("attachments") or []

    file_bytes = None
    file_name = "zamena.docx"
    parsed_lessons = ""

    if attachments:
        att = attachments[0]
        att_id = att.get("attachmentId")
        file_name = att.get("fileName") or "zamena.docx"
        dl_url = f"{BASE_HOST}/api/mobile/attachments/{att_id}"
        try:
            dl_resp = ns_get(dl_url, timeout=45)
            if dl_resp.status_code == 200:
                file_bytes = dl_resp.content
                if file_name.lower().endswith(".docx"):
                    parsed_lessons = extract_class_10_from_docx(file_bytes)
        except Exception as e:
            print(f"⚠️ Ошибка скачивания файла: {e}", flush=True)

    day_phrase = extract_day_phrase(title)

    if parsed_lessons:
        msg_text = (
            f"{prefix} {title}\n"
            f"👤 {author_name}\n\n"
            f"{parsed_lessons}"
        )
    else:
        msg_text = (
            f"{prefix} {title}\n"
            f"👤 {author_name}\n\n"
            f"✅ Замены {day_phrase} для 10/10а класса нету."
        )

    send_vk_message_with_file(peer_id, msg_text, None)

def fetch_sorted_announcements():
    url = f"{BASE_HOST}/api/mobile/announcements?studentId={STUDENT_ID}&lng=ru&appVersion=2.0.6"
    resp = ns_get(url, timeout=45)
    resp.raise_for_status()
    return sorted(resp.json(), key=lambda x: int(x.get("announcementId", 0)), reverse=True)

def check_new_announcements(force_notify_peer=None):
    seen = load_seen()
    announcements = fetch_sorted_announcements()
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
        vk.messages.send(
            peer_id=force_notify_peer,
            message="✅ Новых замен в NetSchool пока нет.",
            random_id=get_random_id()
        )
    return found_new

def background_monitor():
    print("🚀 Фоновый мониторинг NetSchool запущен (проверка каждую 1 мин)!", flush=True)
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
            vk.messages.send(
                peer_id=peer_id,
                message=f"✅ Чат сохранён (ID: {peer_id})! Теперь все новые замены из NetSchool будут автоматически прилетать сюда.",
                random_id=get_random_id()
            )

        elif clean_cmd in ["замена", "замены", "замена сегодня", "замена на сегодня", "расписание", "актуальная замена"]:
            try:
                announcements = fetch_sorted_announcements()
                target_ann = next(
                    (a for a in announcements if any(w in (a.get("title") or "").lower() for w in ["замен", "расписан"])),
                    None
                )
                if target_ann:
                    process_and_send_ann(target_ann, peer_id, prefix="📋")
                else:
                    vk.messages.send(peer_id=peer_id, message="📭 Замен не найдено.", random_id=get_random_id())
            except Exception as e:
                vk.messages.send(peer_id=peer_id, message=f"❌ Ошибка: {e}", random_id=get_random_id())

        elif clean_cmd in ["проверить", "обнови", "обновить"]:
            try:
                check_new_announcements(force_notify_peer=peer_id)
            except Exception as e:
                vk.messages.send(peer_id=peer_id, message=f"❌ Ошибка: {e}", random_id=get_random_id())

        elif clean_cmd in ["помощь", "команды", "help"]:
            help_text = (
                "🤖 Команды бота расписания:\n"
                "• замена — показать актуальную замену для 10/10а и файл\n"
                "• проверить — проверить новые замены прямо сейчас\n"
                "• сюда — выбрать этот чат для автоматической отправки новых замен\n"
                "• помощь — показать список команд"
            )
            vk.messages.send(peer_id=peer_id, message=help_text, random_id=get_random_id())

if __name__ == "__main__":
    t = threading.Thread(target=background_monitor, daemon=True)
    t.start()
    while True:
        try:
            listen_vk_commands()
        except Exception as e:
            print(f"⚠️ Обрыв связи с ВК ({e}), переподключаюсь через 5 сек...", flush=True)
            time.sleep(5)
