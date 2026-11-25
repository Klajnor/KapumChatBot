from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramAPIError

from bot.config import config
from bot.handlers import chat
from bot.keyboards.inline import get_files_keyboard
from bot.services.outgoing_files import (
    FILE_INTENT_HINT,
    apply_file_hint,
    file_intent_hint,
    files_tool,
    prepare_files,
    safe_filename,
)


def _args(*names: str, content: str = "data") -> dict:
    return {"files": [{"filename": n, "content": content} for n in names]}


def _callback_data(markup) -> list[str]:
    return [
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
    ]


class SafeFilenameTests(unittest.TestCase):
    def test_allowed_extensions(self) -> None:
        for name in ("a.json", "B.XML", "n.txt", "r.md", "t.csv", "c.yaml"):
            self.assertIsNotNone(safe_filename(name), name)

    def test_executables_and_active_content_rejected(self) -> None:
        for name in (
            "a.exe", "a.bat", "a.sh", "a.ps1", "a.py", "a.js", "a.vbs",
            "a.html", "a.svg", "a.zip", "a.lnk", "a.jar", "noext", "",
            "a.txt.exe", "a.exe ", "a.exe.",
        ):
            self.assertIsNone(safe_filename(name), name)

    def test_path_and_double_extension_sanitized(self) -> None:
        self.assertEqual(safe_filename("../../etc/x.txt"), "x.txt")
        self.assertEqual(safe_filename("C:\\dir\\y.md"), "y.md")
        self.assertEqual(safe_filename("report.exe.txt"), "report_exe.txt")

    def test_bidi_override_stripped(self) -> None:
        # U+202E разворачивает отображение: «txt.exe» не должно проскочить.
        self.assertIsNone(safe_filename("a\u202etxt.exe"))


class PrepareFilesTests(unittest.TestCase):
    def test_limit_keeps_configured_count_and_counts_rest(self) -> None:
        names = [f"f{i}.txt" for i in range(13)]
        with patch.object(config, "reply_files_max", 10):
            prepared = prepare_files(_args(*names))
        self.assertEqual(len(prepared.files), 10)
        self.assertEqual(prepared.over_limit, 3)
        self.assertEqual(prepared.files[0][0], "f0.txt")

    def test_duplicate_names_made_unique(self) -> None:
        prepared = prepare_files(_args("a.txt", "a.txt", "A.txt"))
        self.assertEqual(
            [n for n, _ in prepared.files], ["a.txt", "a_2.txt", "A_3.txt"]
        )

    def test_invalid_entries_are_skipped(self) -> None:
        arguments = {
            "files": [
                {"filename": "ok.json", "content": "{}"},
                {"filename": "bad.exe", "content": "x"},
                {"filename": "empty.txt", "content": "  "},
                {"filename": "nul.txt", "content": "a\x00b"},
                {"filename": "num.txt", "content": 5},
                "junk",
            ]
        }
        prepared = prepare_files(arguments)
        self.assertEqual([n for n, _ in prepared.files], ["ok.json"])
        self.assertEqual(len(prepared.rejected), 4)

    def test_size_limit(self) -> None:
        with patch.object(config, "reply_file_max_bytes", 10):
            prepared = prepare_files(_args("a.txt", content="x" * 11))
        self.assertEqual(prepared.files, [])

    def test_malformed_arguments(self) -> None:
        self.assertEqual(prepare_files({}).files, [])
        self.assertEqual(prepare_files({"files": "a.txt"}).files, [])


class FileHintTests(unittest.TestCase):
    def test_hint_points_to_tool_and_safe_extensions(self) -> None:
        self.assertIn("send_files", FILE_INTENT_HINT)
        self.assertIn("txt", FILE_INTENT_HINT)
        self.assertIn("sql", FILE_INTENT_HINT)
        # Подсказка предупреждает о неразрешённых форматах.
        self.assertIn("неразрешённый формат", FILE_INTENT_HINT)

    def test_formatted_hint_carries_the_limit(self) -> None:
        hint = file_intent_hint()
        self.assertIn(str(config.reply_files_max), hint)
        self.assertNotIn("{limit}", hint)

    def test_applied_once_to_system_prompt(self) -> None:
        messages = [
            {"role": "system", "content": "Базовый промпт."},
            {"role": "user", "content": "дай файл"},
        ]
        apply_file_hint(messages)
        first = messages[0]["content"]
        self.assertTrue(first.endswith(file_intent_hint()))
        apply_file_hint(messages)  # идемпотентно
        self.assertEqual(messages[0]["content"], first)

    def test_no_system_entry_is_left_untouched(self) -> None:
        messages = [{"role": "user", "content": "дай файл"}]
        apply_file_hint(messages)
        self.assertEqual(messages[0]["content"], "дай файл")


class FilesKeyboardTests(unittest.TestCase):
    def test_empty_list_gives_none(self) -> None:
        self.assertIsNone(get_files_keyboard([], 1))

    def test_buttons_carry_batch_and_index_and_shorten_long_names(self) -> None:
        markup = get_files_keyboard(
            [("a.txt", "fid-0"), ("x" * 80 + ".txt", "fid-1")], 7
        )
        assert markup is not None
        self.assertEqual(_callback_data(markup), ["fdl:7:0", "fdl:7:1"])
        texts = [button.text for row in markup.inline_keyboard for button in row]
        self.assertEqual(texts[0], "⬇️ a.txt")
        self.assertTrue(texts[1].endswith("…"))
        self.assertLessEqual(len(texts[1]), len("⬇️ ") + 40)


class FilesToolTests(unittest.TestCase):
    def test_description_carries_the_limit(self) -> None:
        description = files_tool()["function"]["description"]
        self.assertNotIn("{limit}", description)
        self.assertIn(str(config.reply_files_max), description)


class SendReplyFilesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        chat._pending_files.clear()
        self.addCleanup(chat._pending_files.clear)

    def _message(self) -> SimpleNamespace:
        sent: list[SimpleNamespace] = []

        def _sent_document(*_args, **_kwargs) -> SimpleNamespace:
            sent_message = SimpleNamespace(
                document=SimpleNamespace(file_id=f"fid-{len(sent)}"),
                edit_reply_markup=AsyncMock(),
            )
            sent.append(sent_message)
            return sent_message

        return SimpleNamespace(
            chat=SimpleNamespace(id=1),
            bot=SimpleNamespace(send_chat_action=AsyncMock()),
            answer_document=AsyncMock(side_effect=_sent_document),
            sent=sent,
        )

    async def test_sends_five_of_eight_and_warns_over_limit(self) -> None:
        message = self._message()
        names = [f"f{i}.txt" for i in range(8)]
        with (
            patch.object(config, "reply_files_max", 5),
            patch.object(chat, "safe_answer", AsyncMock()) as notice,
            patch.object(chat.throttle, "wait", AsyncMock()),
        ):
            ok = await chat.send_reply_files(message, _args(*names))
        self.assertTrue(ok)
        self.assertEqual(message.answer_document.await_count, 5)
        text = notice.await_args.args[1]
        self.assertIn("limit exceeded", text)
        self.assertIn("skipped 3", text)

    async def test_last_sent_file_gets_download_buttons(self) -> None:
        message = self._message()
        names = [f"f{i}.txt" for i in range(3)]
        with (
            patch.object(config, "reply_files_max", 5),
            patch.object(chat, "safe_answer", AsyncMock()),
            patch.object(chat.throttle, "wait", AsyncMock()),
        ):
            await chat.send_reply_files(message, _args(*names))

        self.assertEqual(len(message.sent), 3)
        token = chat._pending_files[1]["token"]
        last = message.sent[-1]
        last.edit_reply_markup.assert_awaited_once()
        markup = last.edit_reply_markup.await_args.kwargs["reply_markup"]
        self.assertEqual(
            _callback_data(markup),
            [f"fdl:{token}:0", f"fdl:{token}:1", f"fdl:{token}:2"],
        )
        self.assertEqual(
            [file_id for _name, file_id in chat._pending_files[1]["files"]],
            ["fid-0", "fid-1", "fid-2"],
        )

    async def test_partial_failure_buttons_only_for_sent_files(self) -> None:
        message = self._message()
        first = SimpleNamespace(
            document=SimpleNamespace(file_id="fid-0"), edit_reply_markup=AsyncMock()
        )
        third = SimpleNamespace(
            document=SimpleNamespace(file_id="fid-2"), edit_reply_markup=AsyncMock()
        )
        message.answer_document = AsyncMock(side_effect=[first, None, third])
        with (
            patch.object(config, "reply_files_max", 5),
            patch.object(chat, "safe_answer", AsyncMock()) as notice,
            patch.object(chat.throttle, "wait", AsyncMock()),
        ):
            ok = await chat.send_reply_files(
                message, _args("a.txt", "b.txt", "c.txt")
            )
        self.assertTrue(ok)
        token = chat._pending_files[1]["token"]
        third.edit_reply_markup.assert_awaited_once()
        first.edit_reply_markup.assert_not_awaited()
        markup = third.edit_reply_markup.await_args.kwargs["reply_markup"]
        self.assertEqual(
            _callback_data(markup), [f"fdl:{token}:0", f"fdl:{token}:1"]
        )
        self.assertEqual(
            [name for name, _file_id in chat._pending_files[1]["files"]],
            ["a.txt", "c.txt"],
        )
        self.assertIn("could not be sent", notice.await_args.args[1])

    async def test_api_error_marks_the_file_unsent(self) -> None:
        message = self._message()
        message.answer_document = AsyncMock(
            side_effect=TelegramAPIError("sendDocument", "boom")
        )
        with (
            patch.object(chat, "safe_answer", AsyncMock()) as notice,
            patch.object(chat.throttle, "wait", AsyncMock()),
        ):
            ok = await chat.send_reply_files(message, _args("a.txt"))
        self.assertFalse(ok)
        self.assertIn("could not be sent", notice.await_args.args[1])
        self.assertNotIn(1, chat._pending_files)

    async def test_keyboard_failure_does_not_break_sending(self) -> None:
        message = self._message()
        sent_message = SimpleNamespace(
            document=SimpleNamespace(file_id="fid-0"),
            edit_reply_markup=AsyncMock(
                side_effect=TelegramAPIError("editMessageReplyMarkup", "boom")
            ),
        )
        message.answer_document = AsyncMock(return_value=sent_message)
        with (
            patch.object(chat, "safe_answer", AsyncMock()),
            patch.object(chat.throttle, "wait", AsyncMock()),
        ):
            ok = await chat.send_reply_files(message, _args("a.txt"))
        self.assertTrue(ok)

    async def test_nothing_safe_sends_nothing(self) -> None:
        message = self._message()
        with patch.object(chat, "safe_answer", AsyncMock()) as notice:
            ok = await chat.send_reply_files(message, _args("virus.exe"))
        self.assertFalse(ok)
        message.answer_document.assert_not_awaited()
        notice.assert_awaited_once()


class DownloadCallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        chat._pending_files.clear()
        self.addCleanup(chat._pending_files.clear)

    def _callback(self, data: str = "fdl:1:0") -> SimpleNamespace:
        return SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=1, full_name="Test"),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=1),
                answer_document=AsyncMock(
                    return_value=SimpleNamespace(document=SimpleNamespace(file_id="x"))
                ),
            ),
            answer=AsyncMock(),
        )

    async def test_resends_file_by_saved_file_id(self) -> None:
        token = chat._remember_files(1, [("a.txt", "fid-0"), ("b.txt", "fid-1")])
        callback = self._callback(f"fdl:{token}:1")
        with patch.object(chat.throttle, "wait", AsyncMock()):
            await chat.cb_download_file(callback)
        callback.message.answer_document.assert_awaited_once_with("fid-1")
        # Ровно один ответ на callback — после отправки.
        callback.answer.assert_awaited_once()
        self.assertEqual(callback.answer.await_args.args[0], "Sent b.txt")

    async def test_failed_send_alerts_once(self) -> None:
        token = chat._remember_files(1, [("a.txt", "fid-0")])
        callback = self._callback(f"fdl:{token}:0")
        with patch.object(
            chat, "_answer_document_with_retry", AsyncMock(return_value=None)
        ):
            await chat.cb_download_file(callback)
        callback.answer.assert_awaited_once()
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_expired_entry_asks_to_repeat(self) -> None:
        with patch.object(chat, "_PENDING_FILES_TTL_SECONDS", 0):
            token = chat._remember_files(1, [("a.txt", "fid-0")])
        callback = self._callback(f"fdl:{token}:0")
        await chat.cb_download_file(callback)
        callback.message.answer_document.assert_not_awaited()
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
        self.assertNotIn(1, chat._pending_files)

    async def test_missing_entry_alert(self) -> None:
        callback = self._callback("fdl:1:0")
        await chat.cb_download_file(callback)
        callback.message.answer_document.assert_not_awaited()
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_foreign_batch_token_alert_keeps_new_entry(self) -> None:
        token = chat._remember_files(1, [("a.txt", "fid-0")])
        callback = self._callback(f"fdl:{token - 1}:0")
        await chat.cb_download_file(callback)
        callback.message.answer_document.assert_not_awaited()
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
        self.assertEqual(chat._pending_files[1]["token"], token)

    async def test_index_out_of_range_sends_nothing(self) -> None:
        token = chat._remember_files(1, [("a.txt", "fid-0")])
        callback = self._callback(f"fdl:{token}:5")
        await chat.cb_download_file(callback)
        callback.message.answer_document.assert_not_awaited()
        self.assertFalse(callback.answer.await_args.kwargs.get("show_alert", False))

    async def test_malformed_callback_data_sends_nothing(self) -> None:
        token = chat._remember_files(1, [("a.txt", "fid-0")])
        for data in ("fdl:oops", "fdl:1:oops", "fdl", f"fdl:{token}"):
            callback = self._callback(data)
            await chat.cb_download_file(callback)
            callback.message.answer_document.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
