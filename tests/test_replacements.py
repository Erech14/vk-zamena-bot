"""Тесты логики поиска, определения даты и рассылки замен.

Все тесты используют фиксированное время и не обращаются к реальным
NetSchool / VK / Telegram — сетевые и отправляющие функции подменяются mock/stub.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

_TMP_DATA = tempfile.mkdtemp(prefix="vkz-tests-")
os.environ["DATA_DIR"] = _TMP_DATA
# Жёстко отключаем реальные токены/чаты, чтобы тесты ничего не отправили.
os.environ["VK_TOKEN"] = "test-vk-token"
os.environ["AUTH_TOKEN"] = "test-auth-token"
os.environ["TG_TOKEN"] = ""
os.environ.pop("TG_CHAT_ID", None)
os.environ.pop("VK_ADMIN_IDS", None)
os.environ.pop("TG_ADMIN_IDS", None)

import vk_zamena_bot as bot  # noqa: E402

MSK = bot.MSK_TZ


def msk(year, month, day, hour=12, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=MSK)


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


class ManualTargetDateTests(unittest.TestCase):
    def test_rule_before_15_is_today(self):
        cases = [
            (msk(2026, 12, 1, 1, 0), date(2026, 12, 1)),
            (msk(2026, 12, 1, 6, 30), date(2026, 12, 1)),
            (msk(2026, 12, 1, 12, 0), date(2026, 12, 1)),
            (msk(2026, 12, 1, 14, 59), date(2026, 12, 1)),
        ]
        for now, expected in cases:
            with self.subTest(now=now):
                self.assertEqual(bot.get_replacement_target_date(now), expected)

    def test_rule_from_15_is_tomorrow(self):
        cases = [
            (msk(2026, 12, 1, 15, 0), date(2026, 12, 2)),
            (msk(2026, 12, 1, 18, 0), date(2026, 12, 2)),
            (msk(2026, 12, 1, 23, 30), date(2026, 12, 2)),
            (msk(2026, 12, 2, 0, 30), date(2026, 12, 2)),
        ]
        for now, expected in cases:
            with self.subTest(now=now):
                self.assertEqual(bot.get_replacement_target_date(now), expected)

    def test_month_transition(self):
        self.assertEqual(bot.get_replacement_target_date(msk(2026, 12, 31, 15, 0)), date(2027, 1, 1))

    def test_year_transition(self):
        self.assertEqual(bot.get_replacement_target_date(msk(2026, 12, 31, 23, 30)), date(2027, 1, 1))
        self.assertEqual(bot.get_replacement_target_date(msk(2027, 1, 1, 0, 30)), date(2027, 1, 1))

    def test_explicit_today_ignores_cutoff(self):
        now = msk(2026, 12, 1, 23, 30)
        self.assertEqual(bot.resolve_manual_replacement_date(True, now), date(2026, 12, 1))
        self.assertEqual(bot.resolve_manual_replacement_date(False, now), date(2026, 12, 2))

    def test_command_predicates(self):
        for cmd in ("замена", "замены", "расписание", "актуальная замена"):
            self.assertTrue(bot.is_replacement_command(cmd))
            self.assertFalse(bot.is_replacement_today_command(cmd))
        for cmd in ("замена сегодня", "замена на сегодня"):
            self.assertTrue(bot.is_replacement_command(cmd))
            self.assertTrue(bot.is_replacement_today_command(cmd))
        self.assertFalse(bot.is_replacement_command("звонки"))


class TitleParsingTests(unittest.TestCase):
    HINT = date(2026, 12, 17)

    def test_two_digit_year(self):
        self.assertEqual(
            bot.parse_replacement_title("Замена уроков на пятницу 18.12.26", self.HINT),
            date(2026, 12, 18),
        )

    def test_four_digit_year(self):
        self.assertEqual(
            bot.parse_replacement_title("Замена уроков на пятницу 18.12.2026", self.HINT),
            date(2026, 12, 18),
        )

    def test_lowercase(self):
        self.assertEqual(
            bot.parse_replacement_title("замена уроков на пятницу 18.12.26", self.HINT),
            date(2026, 12, 18),
        )

    def test_uppercase(self):
        self.assertEqual(
            bot.parse_replacement_title("ЗАМЕНА УРОКОВ НА ПЯТНИЦУ 18.12.26", self.HINT),
            date(2026, 12, 18),
        )

    def test_no_date(self):
        self.assertIsNone(bot.parse_replacement_title("Замена уроков", self.HINT))
        self.assertIsNone(bot.parse_replacement_title("Замена уроков на пятницу", self.HINT))

    def test_invalid_date(self):
        self.assertIsNone(bot.parse_replacement_title("Замена уроков на пятницу 32.12.26", self.HINT))
        self.assertIsNone(bot.parse_replacement_title("Замена уроков на пятницу 18.13.26", self.HINT))

    def test_wrong_weekday(self):
        self.assertIsNone(bot.parse_replacement_title("Замена уроков на понедельник 18.12.26", self.HINT))

    def test_other_date_is_parsed(self):
        self.assertEqual(
            bot.parse_replacement_title("Замена уроков на субботу 19.12.26", self.HINT),
            date(2026, 12, 19),
        )

    def test_no_phrase(self):
        self.assertIsNone(bot.parse_replacement_title("Объявление на пятницу 18.12.26", self.HINT))

    def test_two_digit_year_year_boundary(self):
        # 2026-12-18 (пятница) при подсказке в январе 2027 должно остаться 2026 годом
        self.assertEqual(
            bot.parse_replacement_title("Замена уроков на пятницу 18.12.26", date(2027, 1, 10)),
            date(2026, 12, 18),
        )
        # 01.01.27 при подсказке в декабре 2026 должно стать 2027 годом
        self.assertEqual(
            bot.parse_replacement_title("Замена уроков на пятницу 01.01.27", date(2026, 12, 30)),
            date(2027, 1, 1),
        )


class FilenameParsingTests(unittest.TestCase):
    HINT = date(2026, 12, 18)

    def test_weekday_with_chislo(self):
        self.assertEqual(
            bot.parse_replacement_filename("Замена понедельник число 07.12.docx", self.HINT),
            date(2026, 12, 7),
        )

    def test_weekday_without_chislo(self):
        self.assertEqual(
            bot.parse_replacement_filename("Замена вторник 08.12.docx", self.HINT),
            date(2026, 12, 8),
        )

    def test_lowercase(self):
        self.assertEqual(
            bot.parse_replacement_filename("замена четверг 17.12.docx", self.HINT),
            date(2026, 12, 17),
        )

    def test_uppercase(self):
        self.assertEqual(
            bot.parse_replacement_filename("ЗАМЕНА ПЯТНИЦА 18.12.DOCX", self.HINT),
            date(2026, 12, 18),
        )

    def test_wrong_format(self):
        self.assertIsNone(bot.parse_replacement_filename("Замена.docx", self.HINT))
        self.assertIsNone(bot.parse_replacement_filename("Домашнее задание 18.12.docx", self.HINT))
        self.assertIsNone(bot.parse_replacement_filename("Замена пятница 18.12.pdf", self.HINT))
        self.assertIsNone(bot.parse_replacement_filename("", self.HINT))

    def test_invalid_day(self):
        self.assertIsNone(bot.parse_replacement_filename("Замена пятница 32.12.docx", self.HINT))

    def test_invalid_month(self):
        self.assertIsNone(bot.parse_replacement_filename("Замена пятница 18.13.docx", self.HINT))

    def test_weekday_mismatch(self):
        self.assertIsNone(bot.parse_replacement_filename("Замена понедельник 18.12.docx", self.HINT))

    def test_month_transition(self):
        self.assertEqual(
            bot.parse_replacement_filename("Замена пятница 01.01.docx", date(2027, 1, 2)),
            date(2027, 1, 1),
        )
        self.assertEqual(
            bot.parse_replacement_filename("Замена четверг 31.12.docx", date(2027, 1, 2)),
            date(2026, 12, 31),
        )

    def test_year_transition(self):
        self.assertEqual(
            bot.parse_replacement_filename("Замена четверг 31.12.docx", date(2027, 1, 1)),
            date(2026, 12, 31),
        )

    def test_explicit_year(self):
        self.assertEqual(
            bot.parse_replacement_filename("Замена пятница 18.12.2026.docx", self.HINT),
            date(2026, 12, 18),
        )


class SourceCrossCheckTests(unittest.TestCase):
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
        self.assertEqual(found.replacement_date, self.TARGET)
        self.assertEqual(found.attachment_id, "10")
        self.assertEqual(found.date_source, "title+filename")
        self.assertEqual(found.sha256, __import__("hashlib").sha256(b"docx-bytes").hexdigest())
        dl.assert_called_once_with("10")

    def test_title_and_filename_conflict(self):
        ann = make_ann(2, "Замена уроков на пятницу 18.12.26", [(10, "Замена четверг 17.12.docx")])
        found, dl = self._find(ann)
        self.assertIsNone(found)
        dl.assert_not_called()

    def test_title_date_without_filename_date_single_docx(self):
        ann = make_ann(3, "Замена уроков на пятницу 18.12.26", [(10, "Замена без даты.docx")])
        found, _ = self._find(ann)
        self.assertIsNotNone(found)
        self.assertEqual(found.replacement_date, self.TARGET)
        self.assertEqual(found.date_source, "title")

    def test_filename_date_without_title_date(self):
        ann = make_ann(4, "Замена уроков", [(10, "Замена пятница 18.12.docx")])
        found, _ = self._find(ann)
        self.assertIsNotNone(found)
        self.assertEqual(found.replacement_date, self.TARGET)
        self.assertEqual(found.date_source, "filename")

    def test_both_sources_invalid(self):
        ann = make_ann(5, "Замена уроков", [(10, "Замена без даты.docx")])
        found, dl = self._find(ann)
        self.assertIsNone(found)
        dl.assert_not_called()

    def test_other_target_date_skipped(self):
        ann = make_ann(6, "Замена уроков на пятницу 18.12.26", [(10, "Замена пятница 18.12.docx")])
        found, dl = self._find(ann, target=date(2026, 12, 19))
        self.assertIsNone(found)
        dl.assert_not_called()

    def test_several_attachments_needed_is_not_first(self):
        ann = make_ann(7, "Замена уроков на пятницу 18.12.26", [
            (11, "Приказ.docx"),
            (12, "Замена пятница 18.12.docx"),
        ])
        found, dl = self._find(ann)
        self.assertIsNotNone(found)
        self.assertEqual(found.attachment_id, "12")
        self.assertEqual(found.file_name, "Замена пятница 18.12.docx")
        dl.assert_called_once_with("12")

    def test_needed_attachment_is_last_among_docx(self):
        ann = make_ann(8, "Замена уроков на пятницу 18.12.26", [
            (11, "Замена без даты.docx"),
            (12, "Замена вторник 15.12.docx"),
            (13, "Замена пятница число 18.12.docx"),
        ])
        found, dl = self._find(ann)
        self.assertIsNotNone(found)
        self.assertEqual(found.attachment_id, "13")
        dl.assert_called_once_with("13")

    def test_several_undated_docx_ambiguous(self):
        ann = make_ann(9, "Замена уроков на пятницу 18.12.26", [
            (11, "Замена 1.docx"),
            (12, "Замена 2.docx"),
        ])
        found, dl = self._find(ann)
        self.assertIsNone(found)
        dl.assert_not_called()

    def test_download_error_raises(self):
        ann = make_ann(10, "Замена уроков на пятницу 18.12.26", [(10, "Замена пятница 18.12.docx")])
        with mock.patch.object(bot, "download_attachment", side_effect=bot.ReplacementLookupError("boom")):
            with self.assertRaises(bot.ReplacementLookupError):
                bot.find_replacement_in_announcement(ann, self.TARGET)


class StateMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="vkz-state-")
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.state_file = os.path.join(self.tmpdir, "seen_announcements.json")
        patcher = mock.patch.object(bot, "STATE_FILE", self.state_file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, data):
        with open(self.state_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def test_legacy_flat_dict_migration(self):
        self._write({"100": "sig-a", "101": "sig-b"})
        state = bot.load_state()
        self.assertEqual(state["version"], 2)
        self.assertEqual(state["announcements"], {"100": "sig-a", "101": "sig-b"})
        self.assertEqual(state["replacements"], {})

    def test_legacy_list_migration(self):
        self._write(["100", "101"])
        state = bot.load_state()
        self.assertEqual(state["version"], 2)
        self.assertEqual(state["announcements"], {"100": "", "101": ""})
        self.assertEqual(state["replacements"], {})

    def test_v2_roundtrip(self):
        state = bot._empty_state()
        state["replacements"]["2026-12-18"] = {
            "abc": bot._normalize_state_record("2026-12-18", "abc", {"vk_status": "sent", "tg_status": "failed"})
        }
        bot.save_state(state)
        loaded = bot.load_state()
        rec = loaded["replacements"]["2026-12-18"]["abc"]
        self.assertEqual(rec["vk_status"], "sent")
        self.assertEqual(rec["tg_status"], "failed")
        self.assertEqual(rec["replacement_date"], "2026-12-18")

    def test_empty_state_on_missing_file(self):
        state = bot.load_state()
        self.assertEqual(state["version"], 2)
        self.assertEqual(state["replacements"], {})


class _BotTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="vkz-bot-")
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.state_file = os.path.join(self.tmpdir, "seen_announcements.json")
        self.pin_file = os.path.join(self.tmpdir, "pinned.json")
        self._patch("STATE_FILE", self.state_file)
        self._patch("PIN_FILE", self.pin_file)
        self._patch("TG_API", "https://tg.test")
        self._patch("get_target_peer_id", lambda: 111)
        self._patch("get_tg_chat_id", lambda: 222)
        self._patch("update_pin_state", lambda *a, **k: None)
        self._patch("clear_pinned_info", lambda *a, **k: None)

    def _patch(self, name, value):
        """Подменяет атрибут модуля, автоматически откатывая после теста."""
        p = mock.patch.object(bot, name, new=value)
        started = p.start()
        self.addCleanup(p.stop)
        return started

    def assertNoRealSend(self):
        # Реальные токены/адреса не используются
        self.assertNotIn("api.telegram.org", str(bot.TG_API))
        self.assertEqual(bot.VK_TOKEN, "test-vk-token")


class AutoMonitorTests(_BotTestCase):
    TITLE = "Замена уроков на пятницу 18.12.26"
    FILE = "Замена пятница 18.12.docx"

    def setUp(self):
        super().setUp()
        self.vk_mock = self._patch("send_ann_to_vk", mock.Mock(return_value=1001))
        self.tg_mock = self._patch("send_ann_to_tg", mock.Mock(return_value=2002))
        self.anns = [make_ann(500, self.TITLE, [(77, self.FILE)])]

    def run_check(self, when, announcements=None, docx=b"docx-v1", download_error=None, extract_error=None):
        anns = self.anns if announcements is None else announcements
        if download_error is not None:
            dl = mock.patch.object(bot, "download_attachment", side_effect=download_error)
        else:
            dl = mock.patch.object(bot, "download_attachment", return_value=docx)
        if extract_error is not None:
            ex = mock.patch.object(bot, "extract_class_10_from_docx", side_effect=extract_error)
        else:
            ex = mock.patch.object(
                bot, "extract_class_10_from_docx", return_value="📚 Класс 10а:\n1. Математика"
            )
        with mock.patch.object(bot, "fetch_sorted_announcements", return_value=anns), ex, dl:
            return bot.check_new_announcements(now=when)

    # --- время отправки ---

    def test_new_tomorrow_sent_at_10(self):
        self.assertTrue(self.run_check(msk(2026, 12, 17, 10, 0)))
        self.vk_mock.assert_called_once()
        self.tg_mock.assert_called_once()
        self.assertEqual(self.vk_mock.call_args.kwargs["prefix"], "🚨 Вышла новая замена!")
        self.assertEqual(self.vk_mock.call_args.kwargs["attachment"]["attachmentId"], "77")
        self.assertEqual(self.vk_mock.call_args.kwargs["preloaded_bytes"], b"docx-v1")

    def test_new_tomorrow_sent_at_12(self):
        self.assertTrue(self.run_check(msk(2026, 12, 17, 12, 0)))
        self.vk_mock.assert_called_once()
        self.tg_mock.assert_called_once()

    def test_new_tomorrow_sent_after_15(self):
        self.assertTrue(self.run_check(msk(2026, 12, 17, 20, 0)))
        self.vk_mock.assert_called_once()
        self.tg_mock.assert_called_once()
        self.assertNoRealSend()

    def test_today_replacement_not_sent(self):
        anns = [make_ann(501, "Замена уроков на четверг 17.12.26", [(78, "Замена четверг 17.12.docx")])]
        self.assertFalse(self.run_check(msk(2026, 12, 17, 10, 0), announcements=anns))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()

    def test_day_after_tomorrow_not_sent(self):
        anns = [make_ann(502, "Замена уроков на субботу 19.12.26", [(79, "Замена суббота 19.12.docx")])]
        self.assertFalse(self.run_check(msk(2026, 12, 17, 10, 0), announcements=anns))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()

    # --- дедупликация и обновления ---

    def test_unchanged_file_not_resent(self):
        self.run_check(msk(2026, 12, 17, 10, 0), docx=b"docx-v1")
        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        self.assertFalse(self.run_check(msk(2026, 12, 17, 10, 10), docx=b"docx-v1"))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()

    def test_changed_file_resent_as_update(self):
        self.run_check(msk(2026, 12, 17, 10, 0), docx=b"docx-v1")
        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        self.assertTrue(self.run_check(msk(2026, 12, 17, 12, 0), docx=b"docx-v2"))
        self.vk_mock.assert_called_once()
        self.tg_mock.assert_called_once()
        self.assertEqual(self.vk_mock.call_args.kwargs["prefix"], "🔄 Замена обновлена!")
        state = bot.load_state()
        bucket = state["replacements"]["2026-12-18"]
        self.assertEqual(len(bucket), 2)

    def test_id_change_same_content_not_resent(self):
        self.run_check(msk(2026, 12, 17, 10, 0), docx=b"docx-v1")
        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        new_anns = [make_ann(999, self.TITLE, [(888, self.FILE)])]
        self.assertFalse(self.run_check(msk(2026, 12, 17, 10, 10), announcements=new_anns, docx=b"docx-v1"))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()

    def test_new_date_not_blocked_by_old_state(self):
        self.run_check(msk(2026, 12, 17, 10, 0), docx=b"docx-v1")
        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        anns = [make_ann(503, "Замена уроков на субботу 19.12.26", [(80, "Замена суббота 19.12.docx")])]
        self.assertTrue(self.run_check(msk(2026, 12, 18, 10, 0), announcements=anns, docx=b"docx-v1"))
        self.vk_mock.assert_called_once()
        self.tg_mock.assert_called_once()

    def test_restart_no_duplicate(self):
        self.run_check(msk(2026, 12, 17, 10, 0), docx=b"docx-v1")
        # Перечитываем состояние с диска как после перезапуска
        self.assertTrue(os.path.exists(self.state_file))
        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        self.assertFalse(self.run_check(msk(2026, 12, 17, 12, 0), docx=b"docx-v1"))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()

    def test_empty_state_sends_published_tomorrow(self):
        self.assertFalse(os.path.exists(self.state_file))
        self.assertTrue(self.run_check(msk(2026, 12, 17, 10, 0), docx=b"docx-v1"))
        self.vk_mock.assert_called_once()
        self.tg_mock.assert_called_once()

    def test_download_error_not_marked_processed(self):
        self.assertFalse(self.run_check(
            msk(2026, 12, 17, 10, 0),
            download_error=bot.ReplacementLookupError("HTTP 500"),
        ))
        self.vk_mock.assert_not_called()
        state = bot.load_state()
        self.assertEqual(state["replacements"], {})
        # Следующая проверка после восстановления скачивания отправляет замену
        self.assertTrue(self.run_check(msk(2026, 12, 17, 10, 10), docx=b"docx-v1"))
        self.vk_mock.assert_called_once()

    def test_processing_error_not_marked_sent(self):
        self.assertFalse(self.run_check(
            msk(2026, 12, 17, 10, 0),
            extract_error=ValueError("битый DOCX"),
        ))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_not_called()
        self.assertEqual(bot.load_state()["replacements"], {})

    def test_tg_not_configured_marks_skipped(self):
        self._patch("get_tg_chat_id", lambda: None)
        self.assertTrue(self.run_check(msk(2026, 12, 17, 10, 0)))
        self.vk_mock.assert_called_once()
        self.tg_mock.assert_not_called()
        bucket = bot.load_state()["replacements"]["2026-12-18"]
        rec = next(iter(bucket.values()))
        self.assertEqual(rec["tg_status"], "skipped")
        self.assertEqual(rec["status"], "sent")
        self.vk_mock.reset_mock()
        self.assertFalse(self.run_check(msk(2026, 12, 17, 10, 10)))
        self.vk_mock.assert_not_called()

    def test_failed_tg_retried_without_vk_duplicate(self):
        self.tg_mock.return_value = None
        self.assertTrue(self.run_check(msk(2026, 12, 17, 10, 0)))
        self.vk_mock.assert_called_once()
        self.tg_mock.assert_called_once()
        state = bot.load_state()
        rec = next(iter(state["replacements"]["2026-12-18"].values()))
        self.assertEqual(rec["vk_status"], "sent")
        self.assertEqual(rec["tg_status"], "failed")

        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        self.tg_mock.return_value = 2002
        self.assertTrue(self.run_check(msk(2026, 12, 17, 10, 10)))
        self.vk_mock.assert_not_called()
        self.tg_mock.assert_called_once()
        rec = next(iter(bot.load_state()["replacements"]["2026-12-18"].values()))
        self.assertEqual(rec["vk_status"], "sent")
        self.assertEqual(rec["tg_status"], "sent")

    def test_failed_vk_retried_without_tg_duplicate(self):
        self.vk_mock.return_value = None
        self.assertTrue(self.run_check(msk(2026, 12, 17, 10, 0)))
        self.vk_mock.reset_mock()
        self.tg_mock.reset_mock()
        self.vk_mock.return_value = 1001
        self.assertTrue(self.run_check(msk(2026, 12, 17, 10, 10)))
        self.vk_mock.assert_called_once()
        self.tg_mock.assert_not_called()


class SendingTests(_BotTestCase):
    ANN = make_ann(600, "Замена уроков на пятницу 18.12.26", [(10, "Замена пятница 18.12.docx")])
    ATT = {"attachmentId": "10", "fileName": "Замена пятница 18.12.docx"}

    def setUp(self):
        super().setUp()
        self.vk_send = self._patch("send_vk_message", mock.Mock(return_value=9001))
        self.tg_send = self._patch("tg_send_text", mock.Mock(return_value=9002))
        self.docx = self._patch(
            "extract_class_10_from_docx",
            mock.Mock(return_value="📚 Класс 10а:\n1. Математика"),
        )

    def test_success_both(self):
        res = bot.process_and_send_ann(
            self.ANN, peer_id=111, prefix="📋", pin=False,
            preloaded_bytes=b"docx", attachment=self.ATT,
        )
        self.assertEqual(res, {"vk": 9001, "tg": 9002})
        self.vk_send.assert_called_once()
        self.tg_send.assert_called_once()
        # build_ann_text вызывается отдельно для ВК и ТГ
        self.assertEqual(self.docx.call_count, 2)
        self.docx.assert_any_call(b"docx")

    def test_vk_error_tg_success(self):
        self.vk_send.return_value = None
        res = bot.process_and_send_ann(
            self.ANN, peer_id=111, prefix="📋", pin=False,
            preloaded_bytes=b"docx", attachment=self.ATT,
        )
        self.assertIsNone(res["vk"])
        self.assertEqual(res["tg"], 9002)

    def test_tg_error_vk_success(self):
        self.tg_send.return_value = None
        res = bot.process_and_send_ann(
            self.ANN, peer_id=111, prefix="📋", pin=False,
            preloaded_bytes=b"docx", attachment=self.ATT,
        )
        self.assertEqual(res["vk"], 9001)
        self.assertIsNone(res["tg"])

    def test_uses_selected_attachment_not_first(self):
        ann = make_ann(601, "Замена уроков на пятницу 18.12.26", [
            (11, "Приказ.docx"),
            (12, "Замена пятница 18.12.docx"),
        ])
        att = {"attachmentId": "12", "fileName": "Замена пятница 18.12.docx"}
        txt = bot.build_ann_text(ann, prefix="📋", preloaded_bytes=b"selected", attachment=att)
        self.docx.assert_called_once_with(b"selected")
        self.assertIn("Класс 10а", txt)

    def test_manual_not_found_message(self):
        sent = []
        with mock.patch.object(bot, "find_replacement_for_date", return_value=None):
            bot.handle_manual_replacement_request(
                sent.append, "замена", lambda found: sent.append("FOUND"),
            )
        self.assertTrue(sent[0].startswith("⏳"))
        expected_date = bot.get_replacement_target_date().strftime("%d.%m.%Y")
        self.assertEqual(sent[-1], f"📭 Замена на {expected_date} пока не опубликована.")

    def test_manual_found_uses_attachment(self):
        found = bot.FoundReplacement(
            replacement_date=date(2026, 12, 18),
            announcement_id="600",
            title="Замена уроков на пятницу 18.12.26",
            attachment_id="10",
            file_name="Замена пятница 18.12.docx",
            sha256="x" * 64,
            download_url="https://example.test/api/mobile/attachments/10",
            date_source="title+filename",
            file_bytes=b"docx",
            announcement=self.ANN,
            attachment=self.ATT,
        )
        sent, found_out = [], []
        with mock.patch.object(bot, "find_replacement_for_date", return_value=found):
            bot.handle_manual_replacement_request(
                sent.append, "замена сегодня", found_out.append,
            )
        self.assertEqual(len(found_out), 1)
        self.assertIs(found_out[0], found)


if __name__ == "__main__":
    unittest.main()
