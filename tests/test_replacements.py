"""Тесты поиска замен, дат и идемпотентной рассылки.

Сеть и реальные отправки подменяются mock/stub; состояние пишется во временную папку.
"""

import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

import requests

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

_TMP_DATA = tempfile.mkdtemp(prefix="vkz-tests-")
os.environ["DATA_DIR"] = _TMP_DATA
os.environ["VK_TOKEN"] = "test-vk-token"
os.environ["AUTH_TOKEN"] = "test-auth-token"
os.environ["TG_TOKEN"] = ""
os.environ.pop("TG_CHAT_ID", None)
os.environ.pop("VK_ADMIN_IDS", None)
os.environ.pop("TG_ADMIN_IDS", None)

import vk_zamena_bot as bot  # noqa: E402

MSK = bot.MSK_TZ


def msk(year, month, day, hour=12, minute=0, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=MSK)


def make_ann(ann_id, title, attachments, author="Администрация"):
    return {
        "announcementId": ann_id,
        "title": title,
        "author": {"name": author},
        "attachments": [
            {"attachmentId": str(aid), "fileName": fname}
            for aid, fname in attachments
        ],
    }


def make_found(docx=b"docx-v1", day=18, ann_id="359625", att_id="77",
               title="Замена уроков на пятницу 18.12.26",
               file_name="Замена пятница 18.12.docx",
               lessons_text="📚 Класс 10а:\n1. Математика"):
    ann = make_ann(ann_id, title, [(att_id, file_name)])
    attachment = ann["attachments"][0]
    return bot.FoundReplacement(
        replacement_date=date(2026, 12, day),
        announcement_id=str(ann_id),
        title=title,
        author_name="Администрация",
        attachment_id=str(att_id),
        file_name=file_name,
        sha256=hashlib.sha256(docx).hexdigest(),
        lessons_text=lessons_text,
        file_bytes=docx,
        announcement=ann,
        attachment=attachment,
    )


class ManualTargetDateTests(unittest.TestCase):
    def test_rule_before_15_is_today(self):
        for now, expected in [
            (msk(2026, 12, 1, 1, 0), date(2026, 12, 1)),
            (msk(2026, 12, 1, 6, 30), date(2026, 12, 1)),
            (msk(2026, 12, 1, 12, 0), date(2026, 12, 1)),
            (msk(2026, 12, 1, 14, 59), date(2026, 12, 1)),
        ]:
            with self.subTest(now=now):
                self.assertEqual(bot.get_replacement_target_date(now), expected)

    def test_rule_from_15_is_tomorrow(self):
        for now, expected in [
            (msk(2026, 12, 1, 15, 0), date(2026, 12, 2)),
            (msk(2026, 12, 1, 18, 0), date(2026, 12, 2)),
            (msk(2026, 12, 1, 23, 30), date(2026, 12, 2)),
            (msk(2026, 12, 2, 0, 30), date(2026, 12, 2)),
        ]:
            with self.subTest(now=now):
                self.assertEqual(bot.get_replacement_target_date(now), expected)

    def test_month_and_year_transition(self):
        self.assertEqual(bot.get_replacement_target_date(msk(2026, 12, 31, 15, 0)), date(2027, 1, 1))
        self.assertEqual(bot.get_replacement_target_date(msk(2027, 1, 1, 0, 30)), date(2027, 1, 1))

    def test_command_predicates(self):
        for cmd in ("замена", "замены", "расписание", "актуальная замена"):
            self.assertTrue(bot.is_replacement_command(cmd))
            self.assertFalse(bot.is_replacement_today_command(cmd))
        for cmd in ("замена сегодня", "замена на сегодня"):
            self.assertTrue(bot.is_replacement_command(cmd))
            self.assertTrue(bot.is_replacement_today_command(cmd))
        self.assertFalse(bot.is_replacement_command("звонки"))


class ParsingTests(unittest.TestCase):
    HINT = date(2026, 12, 17)

    def test_title_dates(self):
        self.assertEqual(bot.parse_replacement_title("Замена уроков на пятницу 18.12.26", self.HINT), date(2026, 12, 18))
        self.assertEqual(bot.parse_replacement_title("Замена уроков на пятницу 18.12.2026", self.HINT), date(2026, 12, 18))
        self.assertEqual(bot.parse_replacement_title("замена уроков на пятницу 18.12.26", self.HINT), date(2026, 12, 18))
        self.assertIsNone(bot.parse_replacement_title("Объявление на пятницу 18.12.26", self.HINT))
        self.assertIsNone(bot.parse_replacement_title("Замена уроков на понедельник 18.12.26", self.HINT))

    def test_filename_dates(self):
        self.assertEqual(bot.parse_replacement_filename("Замена понедельник число 07.12.docx", date(2026, 12, 18)), date(2026, 12, 7))
        self.assertEqual(bot.parse_replacement_filename("Замена пятница 18.12.2026.docx", self.HINT), date(2026, 12, 18))
        self.assertIsNone(bot.parse_replacement_filename("Замена.docx", self.HINT))
        self.assertIsNone(bot.parse_replacement_filename("Замена пятница 18.12.pdf", self.HINT))
        self.assertIsNone(bot.parse_replacement_filename("Замена пятница 32.12.docx", self.HINT))


class LookupTests(unittest.TestCase):
    TARGET = date(2026, 12, 18)

    def _find(self, ann, target=None, docx=b"docx-bytes"):
        with mock.patch.object(bot, "download_attachment", return_value=docx) as dl, \
                mock.patch.object(bot, "extract_class_10_from_docx", return_value="📚 Класс 10а:\n1. Математика"):
            found = bot.find_replacement_in_announcement(ann, target or self.TARGET)
        return found, dl

    def test_title_and_filename_match(self):
        ann = make_ann(1, "Замена уроков на пятницу 18.12.26", [(10, "Замена пятница 18.12.docx")])
        found, dl = self._find(ann)
        self.assertIsNotNone(found)
        self.assertEqual(found.attachment_id, "10")
        self.assertEqual(found.sha256, hashlib.sha256(b"docx-bytes").hexdigest())
        dl.assert_called_once_with("10")

    def test_title_and_filename_conflict(self):
        ann = make_ann(2, "Замена уроков на пятницу 18.12.26", [(10, "Замена четверг 17.12.docx")])
        found, dl = self._find(ann)
        self.assertIsNone(found)
        dl.assert_not_called()

    def test_filename_date_without_title_date(self):
        ann = make_ann(4, "Замена уроков", [(10, "Замена пятница 18.12.docx")])
        found, _ = self._find(ann)
        self.assertIsNotNone(found)
        self.assertEqual(found.replacement_date, self.TARGET)

    def test_single_undated_docx_uses_title_date(self):
        ann = make_ann(3, "Замена уроков на пятницу 18.12.26", [(10, "Замена без даты.docx")])
        found, _ = self._find(ann)
        self.assertIsNotNone(found)
        self.assertEqual(found.attachment_id, "10")

    def test_other_target_date_skipped(self):
        ann = make_ann(6, "Замена уроков на пятницу 18.12.26", [(10, "Замена пятница 18.12.docx")])
        found, dl = self._find(ann, target=date(2026, 12, 19))
        self.assertIsNone(found)
        dl.assert_not_called()

    def test_picks_needed_attachment(self):
        ann = make_ann(7, "Замена уроков на пятницу 18.12.26", [
            (11, "Приказ.docx"),
            (12, "Замена пятница 18.12.docx"),
        ])
        found, dl = self._find(ann)
        self.assertIsNotNone(found)
        self.assertEqual(found.attachment_id, "12")
        dl.assert_called_once_with("12")


class SendResultTests(unittest.TestCase):
    def test_vk_success_without_message_id_is_sent(self):
        fake_vk = mock.Mock()
        fake_vk.messages.send.return_value = [{"peer_id": 111}]
        with mock.patch.object(bot, "vk", fake_vk):
            res = bot.send_vk_message_result(111, "hello")
        self.assertEqual(res.status, "sent")
        self.assertIsNone(res.message_id)

    def test_vk_explicit_error_is_failed(self):
        fake_vk = mock.Mock()
        fake_vk.messages.send.return_value = [{"error": {"error_code": 100, "error_msg": "bad"}}]
        with mock.patch.object(bot, "vk", fake_vk):
            res = bot.send_vk_message_result(111, "hello")
        self.assertEqual(res.status, "failed")

    def test_vk_read_timeout_is_unknown(self):
        fake_vk = mock.Mock()
        fake_vk.messages.send.side_effect = requests.exceptions.ReadTimeout("timeout")
        with mock.patch.object(bot, "vk", fake_vk):
            res = bot.send_vk_message_result(111, "hello")
        self.assertEqual(res.status, "unknown")

    def test_vk_connect_timeout_is_failed(self):
        fake_vk = mock.Mock()
        fake_vk.messages.send.side_effect = requests.exceptions.ConnectTimeout("connect timeout")
        with mock.patch.object(bot, "vk", fake_vk):
            res = bot.send_vk_message_result(111, "hello")
        self.assertEqual(res.status, "failed")

    def test_tg_ok_without_message_id_is_sent(self):
        fake_resp = mock.Mock(status_code=200)
        fake_resp.json.return_value = {"ok": True, "result": {}}
        with mock.patch.object(bot, "TG_API", "https://tg.test/botTEST"), \
                mock.patch.object(bot.requests, "post", return_value=fake_resp):
            res = bot.tg_send_text_result("hi", chat_id=222)
        self.assertEqual(res.status, "sent")
        self.assertIsNone(res.message_id)

    def test_tg_rejected_is_failed(self):
        fake_resp = mock.Mock(status_code=200)
        fake_resp.json.return_value = {"ok": False, "description": "chat not found"}
        with mock.patch.object(bot, "TG_API", "https://tg.test/botTEST"), \
                mock.patch.object(bot.requests, "post", return_value=fake_resp):
            res = bot.tg_send_text_result("hi", chat_id=222)
        self.assertEqual(res.status, "failed")

    def test_tg_parse_error_after_200_is_unknown(self):
        fake_resp = mock.Mock(status_code=200)
        fake_resp.json.side_effect = ValueError("not json")
        with mock.patch.object(bot, "TG_API", "https://tg.test/botTEST"), \
                mock.patch.object(bot.requests, "post", return_value=fake_resp):
            res = bot.tg_send_text_result("hi", chat_id=222)
        self.assertEqual(res.status, "unknown")


class DeliveryTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="vkz-delivery-")
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.sent_file = os.path.join(self.tmpdir, "sent_replacements.json")
        self.pin_file = os.path.join(self.tmpdir, "pinned_announcement.json")
        self.state_file = os.path.join(self.tmpdir, "seen_announcements.json")
        self._patch("SENT_REPL_FILE", self.sent_file)
        self._patch("PIN_FILE", self.pin_file)
        self._patch("STATE_FILE", self.state_file)
        self._patch("TG_API", "https://tg.test/botTEST")
        self._patch("get_target_peer_id", lambda: 111)
        self._patch("get_tg_chat_id", lambda: 222)
        self._patch("update_pin_state", lambda *a, **k: None)
        self.vk_mock = self._patch(
            "send_ann_to_vk", mock.Mock(return_value=bot.DeliveryResult("sent", 1001))
        )
        self.tg_mock = self._patch(
            "send_ann_to_tg", mock.Mock(return_value=bot.DeliveryResult("sent", 2002))
        )

    def _patch(self, name, value):
        p = mock.patch.object(bot, name, new=value)
        p.start()
        self.addCleanup(p.stop)
        return value

    def read_state(self):
        with open(self.sent_file, "r", encoding="utf-8") as f:
            return json.load(f)

    def write_state(self, data):
        with open(self.sent_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def record(self, found):
        return self.read_state()[found.date_iso]


class IdempotentDeliveryTests(DeliveryTestCase):
    def test_repeated_checks_send_once(self):
        found = make_found()
        t0 = msk(2026, 12, 17, 10, 0)
        self.assertTrue(bot.deliver_replacement(found, t0))
        self.assertFalse(bot.deliver_replacement(found, t0 + timedelta(minutes=1)))
        self.assertFalse(bot.deliver_replacement(found, t0 + timedelta(minutes=2)))
        self.assertEqual(self.vk_mock.call_count, 1)
        self.assertEqual(self.tg_mock.call_count, 1)
        rec = self.record(found)
        self.assertEqual(rec["vk_status"], "sent")
        self.assertEqual(rec["tg_status"], "sent")
        self.assertEqual(rec["vk_attempts"], 1)
        self.assertEqual(rec["vk_msg_id"], 1001)
        self.assertEqual(rec["tg_msg_id"], 2002)

    def test_restart_with_saved_state_does_not_resend(self):
        found = make_found()
        t0 = msk(2026, 12, 17, 10, 0)
        bot.deliver_replacement(found, t0)
        self.assertTrue(os.path.exists(self.sent_file))
        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        # Функция каждый раз читает состояние с диска — как после перезапуска процесса.
        self.assertFalse(bot.deliver_replacement(found, t0 + timedelta(minutes=1)))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()

    def test_success_without_message_id_not_retried(self):
        self.vk_mock.return_value = bot.DeliveryResult("sent", None, "")
        self.tg_mock.return_value = bot.DeliveryResult("sent", None, "")
        found = make_found()
        t0 = msk(2026, 12, 17, 10, 0)
        self.assertTrue(bot.deliver_replacement(found, t0))
        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        self.assertFalse(bot.deliver_replacement(found, t0 + timedelta(minutes=1)))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()
        rec = self.record(found)
        self.assertEqual(rec["vk_status"], "sent")
        self.assertTrue(rec["vk_sent"])
        self.assertIsNone(rec["vk_msg_id"])
        self.assertEqual(rec["tg_status"], "sent")
        self.assertTrue(rec["tg_sent"])

    def test_failed_vk_backoff_and_attempt_limit(self):
        self.vk_mock.return_value = bot.DeliveryResult("failed", None, "HTTP 500")
        found = make_found()
        t = msk(2026, 12, 17, 10, 0)
        self.assertTrue(bot.deliver_replacement(found, t))
        rec = self.record(found)
        self.assertEqual(rec["vk_attempts"], 1)
        self.assertEqual(rec["vk_status"], "failed")
        self.assertAlmostEqual(rec["vk_next_retry_at"], t.timestamp() + 60)

        # До наступления backoff повтора нет.
        self.assertFalse(bot.deliver_replacement(found, t + timedelta(seconds=30)))
        self.assertEqual(self.vk_mock.call_count, 1)

        for attempt in range(2, bot.MAX_SEND_ATTEMPTS + 1):
            retry_at = rec["vk_next_retry_at"]
            t = datetime.fromtimestamp(retry_at, MSK)
            self.assertTrue(bot.deliver_replacement(found, t))
            rec = self.record(found)
            self.assertEqual(rec["vk_attempts"], attempt)
            self.assertEqual(rec["vk_status"], "failed")

        self.assertEqual(self.vk_mock.call_count, bot.MAX_SEND_ATTEMPTS)
        self.assertIsNone(rec["vk_next_retry_at"])
        self.assertFalse(bot.deliver_replacement(found, t + timedelta(hours=1)))
        self.assertEqual(self.vk_mock.call_count, bot.MAX_SEND_ATTEMPTS)
        # Telegram уже отправлен и не дублируется при ретраях ВК.
        self.assertEqual(self.tg_mock.call_count, 1)

    def test_failed_tg_retried_without_vk_duplicate(self):
        self.tg_mock.return_value = bot.DeliveryResult("failed", None, "HTTP 500")
        found = make_found()
        t0 = msk(2026, 12, 17, 10, 0)
        self.assertTrue(bot.deliver_replacement(found, t0))
        self.assertEqual(self.vk_mock.call_count, 1)
        self.assertEqual(self.tg_mock.call_count, 1)
        rec = self.record(found)
        self.assertEqual(rec["vk_status"], "sent")
        self.assertEqual(rec["tg_status"], "failed")

        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        self.tg_mock.return_value = bot.DeliveryResult("sent", 2002, "")
        retry_time = datetime.fromtimestamp(rec["tg_next_retry_at"], MSK)
        self.assertTrue(bot.deliver_replacement(found, retry_time))
        self.vk_mock.assert_not_called()
        self.assertEqual(self.tg_mock.call_count, 1)
        rec = self.record(found)
        self.assertEqual(rec["vk_status"], "sent")
        self.assertEqual(rec["tg_status"], "sent")

    def test_unknown_send_never_retried(self):
        self.vk_mock.return_value = bot.DeliveryResult("unknown", None, "ReadTimeout")
        found = make_found()
        t0 = msk(2026, 12, 17, 10, 0)
        self.assertTrue(bot.deliver_replacement(found, t0))
        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        for minutes in (1, 10, 120):
            self.assertFalse(bot.deliver_replacement(found, t0 + timedelta(minutes=minutes)))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()
        rec = self.record(found)
        self.assertEqual(rec["vk_status"], "unknown")
        self.assertEqual(rec["vk_attempts"], 1)
        self.assertEqual(rec["tg_status"], "sent")

    def test_pending_after_crash_becomes_unknown_no_resend(self):
        found = make_found()
        sig = bot.compute_content_sig(found.title, found.author_name, found.lessons_text)
        self.write_state({
            found.date_iso: {
                "content_sig": sig,
                "sha256": found.sha256,
                "title": found.title,
                "announcement_id": found.announcement_id,
                "file_name": found.file_name,
                "vk_status": "pending",
                "vk_attempts": 1,
                "vk_sent": False,
                "tg_status": "sent",
                "tg_attempts": 1,
                "tg_sent": True,
                "sent_at": msk(2026, 12, 17, 10, 0).isoformat(),
            }
        })
        t0 = msk(2026, 12, 17, 10, 1)
        self.assertFalse(bot.deliver_replacement(found, t0))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()
        rec = self.record(found)
        self.assertEqual(rec["vk_status"], "unknown")
        self.assertEqual(rec["vk_attempts"], 1)
        self.assertIn("прервана", rec["vk_error"])

    def test_changed_file_sends_one_update_then_stops(self):
        first = make_found(docx=b"docx-v1")
        t0 = msk(2026, 12, 17, 10, 0)
        self.assertTrue(bot.deliver_replacement(first, t0))
        self.assertEqual(self.vk_mock.call_args.kwargs["prefix"], "🚨 Вышла новая замена!")

        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        updated = make_found(docx=b"docx-v2")
        self.assertTrue(bot.deliver_replacement(updated, t0 + timedelta(minutes=5)))
        self.assertEqual(self.vk_mock.call_args.kwargs["prefix"], "🔄 Замена замены!")
        self.assertTrue(self.tg_mock.call_args.kwargs["prefix"] == "🔄 Замена замены!")
        rec = self.record(updated)
        self.assertEqual(rec["sha256"], updated.sha256)
        self.assertEqual(rec["vk_status"], "sent")
        self.assertEqual(rec["vk_attempts"], 1)

        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        self.assertFalse(bot.deliver_replacement(updated, t0 + timedelta(minutes=6)))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()

    def test_announcement_id_change_same_content_not_resent(self):
        first = make_found(docx=b"docx-v1", ann_id="1", att_id="10")
        t0 = msk(2026, 12, 17, 10, 0)
        bot.deliver_replacement(first, t0)
        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        renamed_ids = make_found(docx=b"docx-v1", ann_id="2", att_id="20")
        self.assertFalse(bot.deliver_replacement(renamed_ids, t0 + timedelta(minutes=1)))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()

    def test_different_dates_are_independent(self):
        day18 = make_found(day=18)
        day19 = make_found(
            day=19, ann_id="359626", att_id="78", docx=b"docx-19",
            title="Замена уроков на субботу 19.12.26",
            file_name="Замена суббота 19.12.docx",
        )
        t0 = msk(2026, 12, 17, 10, 0)
        self.assertTrue(bot.deliver_replacement(day18, t0))
        self.assertTrue(bot.deliver_replacement(day19, t0 + timedelta(seconds=5)))
        self.assertEqual(self.vk_mock.call_count, 2)
        self.assertEqual(self.tg_mock.call_count, 2)
        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        self.assertFalse(bot.deliver_replacement(day18, t0 + timedelta(minutes=1)))
        self.assertFalse(bot.deliver_replacement(day19, t0 + timedelta(minutes=1)))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()

    def test_tg_not_configured_marks_skipped(self):
        self._patch("get_tg_chat_id", lambda: None)
        found = make_found()
        t0 = msk(2026, 12, 17, 10, 0)
        self.assertTrue(bot.deliver_replacement(found, t0))
        self.assertEqual(self.vk_mock.call_count, 1)
        self.tg_mock.assert_not_called()
        rec = self.record(found)
        self.assertEqual(rec["vk_status"], "sent")
        self.assertEqual(rec["tg_status"], "skipped")
        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        # Даже если Telegram потом настроят, старая замена повторно не рассылается.
        with mock.patch.object(bot, "get_tg_chat_id", return_value=222):
            self.assertFalse(bot.deliver_replacement(found, t0 + timedelta(minutes=1)))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()

    def test_legacy_sent_flags_not_resent(self):
        found = make_found()
        sig = bot.compute_content_sig(found.title, found.author_name, found.lessons_text)
        self.write_state({
            found.date_iso: {
                "content_sig": sig,
                "vk_sent": True,
                "tg_sent": True,
                "sent_at": msk(2026, 12, 17, 10, 0).isoformat(),
            }
        })
        self.assertFalse(bot.deliver_replacement(found, msk(2026, 12, 17, 10, 1)))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()
        rec = self.record(found)
        self.assertEqual(rec["vk_status"], "sent")
        self.assertEqual(rec["tg_status"], "sent")
        self.assertEqual(rec["sha256"], found.sha256)

    def test_legacy_failed_flag_retried_once_then_saved(self):
        found = make_found()
        sig = bot.compute_content_sig(found.title, found.author_name, found.lessons_text)
        self.write_state({
            found.date_iso: {
                "content_sig": sig,
                "vk_sent": False,
                "tg_sent": True,
                "sent_at": msk(2026, 12, 17, 10, 0).isoformat(),
            }
        })
        t0 = msk(2026, 12, 17, 10, 1)
        self.assertTrue(bot.deliver_replacement(found, t0))
        self.assertEqual(self.vk_mock.call_count, 1)
        self.tg_mock.assert_not_called()
        self.vk_mock.reset_mock()
        self.assertFalse(bot.deliver_replacement(found, t0 + timedelta(minutes=1)))
        self.vk_mock.assert_not_called()

    def test_migration_from_seen_announcements_does_not_resend(self):
        found = make_found()
        with open(self.state_file, "w", encoding="utf-8") as f:
            json.dump({"replacements": {
                found.date_iso: {
                    found.announcement_id: {
                        "vk_status": "sent",
                        "title": found.title,
                        "file_name": found.file_name,
                        "first_seen": "2026-12-17T10:00:00+03:00",
                    }
                }
            }}, f, ensure_ascii=False)
        self.assertFalse(bot.deliver_replacement(found, msk(2026, 12, 17, 10, 5)))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()
        rec = self.record(found)
        self.assertEqual(rec["vk_status"], "sent")
        self.assertEqual(rec["tg_status"], "sent")
        self.assertEqual(rec["sha256"], found.sha256)


class CheckLoopTests(DeliveryTestCase):
    def test_check_new_announcements_sends_found_replacement_once(self):
        ann = make_ann(359625, "Замена уроков на пятницу 18.12.26", [(77, "Замена пятница 18.12.docx")])
        now = msk(2026, 12, 17, 10, 0)
        with mock.patch.object(bot, "now_msk", return_value=now), \
                mock.patch.object(bot, "fetch_sorted_announcements", return_value=[ann]), \
                mock.patch.object(bot, "download_attachment", return_value=b"docx-v1"), \
                mock.patch.object(bot, "extract_class_10_from_docx", return_value="📚 Класс 10а:\n1. Математика"):
            self.assertTrue(bot.check_new_announcements())
            self.assertFalse(bot.check_new_announcements())
        self.assertEqual(self.vk_mock.call_count, 1)
        self.assertEqual(self.tg_mock.call_count, 1)

    def test_found_for_today_sent_before_15(self):
        ann = make_ann(501, "Замена уроков на четверг 17.12.26", [(78, "Замена четверг 17.12.docx")])
        now = msk(2026, 12, 17, 10, 0)
        with mock.patch.object(bot, "now_msk", return_value=now), \
                mock.patch.object(bot, "fetch_sorted_announcements", return_value=[ann]), \
                mock.patch.object(bot, "download_attachment", return_value=b"docx-17"), \
                mock.patch.object(bot, "extract_class_10_from_docx", return_value="lessons"):
            self.assertTrue(bot.check_new_announcements())
            self.assertFalse(bot.check_new_announcements())
        self.assertEqual(self.vk_mock.call_count, 1)
        self.assertEqual(self.tg_mock.call_count, 1)

    def test_today_replacement_ignored_after_15(self):
        ann = make_ann(501, "Замена уроков на четверг 17.12.26", [(78, "Замена четверг 17.12.docx")])
        now = msk(2026, 12, 17, 16, 0)
        with mock.patch.object(bot, "now_msk", return_value=now), \
                mock.patch.object(bot, "fetch_sorted_announcements", return_value=[ann]), \
                mock.patch.object(bot, "download_attachment", return_value=b"docx-17"), \
                mock.patch.object(bot, "extract_class_10_from_docx", return_value="lessons"):
            self.assertFalse(bot.check_new_announcements())
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
