"""Owner-only updates screen: the request file, status parsing and soft failures.

The real service paths are never touched: every test points the module
constants at a temporary directory.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from bot.config import config
from bot.handlers import admin_panel as panel
from bot.services import updater

OWNER, ADMIN = 1, 2

OLD = "2026-11-27T10:00:00+00:00"
NEW = "2026-11-28T10:00:00+00:00"


def _callback(user_id: int = OWNER, data: str = "adm:upd") -> SimpleNamespace:
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(chat=SimpleNamespace(id=user_id, type="private")),
    )


class TestAdminUpdates(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.request_path = root / "update-request"
        self.status_path = root / "update-status"
        for holder, name, value in (
            (updater, "REQUEST_PATH", self.request_path),
            (updater, "STATUS_PATH", self.status_path),
            (config, "owner_ids", [OWNER]),
            (config, "extra_admin_ids", {ADMIN}),
        ):
            patcher = patch.object(holder, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.show = AsyncMock()
        self.answer = AsyncMock()
        for patcher in (
            patch.object(panel, "_show", self.show),
            patch.object(panel, "safe_answer_callback", self.answer),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        panel._awaiting.clear()
        self.addCleanup(panel._awaiting.clear)
        panel._test_state.clear()
        self.addCleanup(panel._test_state.clear)

    def _write_status(
        self,
        checked: str = OLD,
        mode: str = "auto",
        bot: tuple[str, str, str, str] | None = None,
        brain: tuple[str, str, str, str] | None = None,
    ) -> None:
        lines = [f"checked_at\t{checked}", f"mode\t{mode}"]
        for name, item in (("bot", bot), ("brain", brain)):
            if item is not None:
                lines.append("\t".join((name, *item)))
        self.status_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_home_button_is_owner_only(self) -> None:
        owner = {
            button.callback_data
            for row in panel._home_markup(OWNER).inline_keyboard
            for button in row
        }
        admin = {
            button.callback_data
            for row in panel._home_markup(ADMIN).inline_keyboard
            for button in row
        }
        self.assertIn("adm:upd", owner)
        self.assertNotIn("adm:upd", admin)

    async def test_non_owner_gets_alert_and_no_request(self) -> None:
        with patch.object(updater, "request") as request:
            await panel.cb_admin(_callback(ADMIN, "adm:upd"))
        request.assert_not_called()
        self.assertFalse(self.request_path.exists())
        self.assertIn("Owners only", self.answer.await_args.args[1])
        self.show.assert_not_awaited()

    async def test_status_parser_reads_all_fields(self) -> None:
        self._write_status(
            NEW, "update", bot=("updated", "abc1234", "def5678", "restarted")
        )
        status = updater.read_status()
        self.assertEqual(status["checked_at"], NEW)
        self.assertEqual(status["mode"], "update")
        self.assertEqual(
            status["bot"],
            {
                "result": "updated",
                "head": "abc1234",
                "remote": "def5678",
                "detail": "restarted",
            },
        )
        self.assertNotIn("brain", status)

    async def test_long_status_fields_are_clipped(self) -> None:
        self._write_status(
            "c" * 500,
            "m" * 500,
            bot=("r" * 500, "h" * 500, "o" * 500, "d" * 500),
        )
        status = updater.read_status()
        self.assertEqual(len(status["checked_at"]), updater.MAX_FIELD_CHARS)
        self.assertEqual(len(status["mode"]), updater.MAX_FIELD_CHARS)
        for key in ("result", "head", "remote"):
            self.assertEqual(len(status["bot"][key]), updater.MAX_FIELD_CHARS)
        self.assertEqual(len(status["bot"]["detail"]), updater.MAX_DETAIL_CHARS)

    async def test_oversized_status_file_is_bounded(self) -> None:
        self.status_path.write_text(
            "checked_at\t" + "x" * (updater.MAX_STATUS_CHARS * 4) + "\n"
            "mode\tupdate\n",
            encoding="utf-8",
        )
        status = updater.read_status()
        self.assertEqual(len(status["checked_at"]), updater.MAX_FIELD_CHARS)
        # Строки за лимитом чтения не разбираются, но и не ломают экран.
        self.assertNotIn("mode", status)

    async def test_screen_fits_with_hostile_details(self) -> None:
        hostile = "&" * 300
        self._write_status(
            hostile,
            hostile,
            bot=(hostile, hostile, hostile, hostile),
            brain=(hostile, hostile, hostile, hostile),
        )
        text, markup = panel._updates_screen(updater.read_status())
        self.assertLessEqual(len(text), panel.MAX_UPDATES_SCREEN_CHARS)
        self.assertEqual(text.count("<i>"), text.count("</i>"))
        buttons = {b.callback_data for row in markup.inline_keyboard for b in row}
        self.assertEqual(buttons, {"adm:updc", "adm:updu", "adm:home"})

    async def test_check_requests_and_shows_the_new_status(self) -> None:
        self._write_status()

        def updater_runs(*_args) -> None:
            self._write_status(
                NEW,
                "check",
                bot=("update-available", "abc1234", "def5678", "Linux x86_64"),
                brain=("blocked", "abc1234", "def5678", "local commit blocks pull"),
            )

        with (
            patch.object(updater, "request", Mock(side_effect=updater_runs)) as request,
            patch.object(panel, "asyncio", SimpleNamespace(sleep=AsyncMock())),
        ):
            await panel.cb_admin(_callback(OWNER, "adm:updc"))

        request.assert_called_once_with("check")
        text = self.show.await_args.args[1]
        self.assertIn("update available", text)
        self.assertIn("blocked", text)
        self.assertIn("abc1234 → def5678", text)
        self.assertIn("Linux x86_64", text)
        self.assertIn(NEW, text)
        self.assertIn("check", text)

    async def test_update_request_tolerates_a_restart(self) -> None:
        self._write_status()
        with patch.object(panel, "asyncio", SimpleNamespace(sleep=AsyncMock())):
            await panel.cb_admin(_callback(OWNER, "adm:updu"))
            # A second tap rewrites the same request instead of piling up.
            await panel.cb_admin(_callback(OWNER, "adm:updu"))

        self.assertEqual(self.request_path.read_text(encoding="utf-8"), "update\n")
        text = self.show.await_args.args[1]
        self.assertIn("Update requested", text)
        self.assertIn("result will arrive in Telegram", text)
        self.assertIn("next check", text)

    def test_request_is_written_atomically(self) -> None:
        real_replace = Path.replace
        self.request_path.write_text("check\n", encoding="utf-8")
        seen: dict[str, str] = {}

        def replace_after_read(src: Path, dst: Path) -> None:
            seen["tmp"] = src.read_text(encoding="utf-8")
            real_replace(src, dst)

        with patch.object(
            Path, "replace", autospec=True, side_effect=replace_after_read
        ) as replace:
            updater.request("update")

        replace.assert_called_once()
        # Временный файл рядом, а не сама заявка: root читает только её.
        self.assertEqual(replace.call_args.args[0].name, "update-request.tmp")
        self.assertEqual(replace.call_args.args[1], self.request_path)
        self.assertEqual(seen["tmp"], "update\n")
        self.assertEqual(self.request_path.read_text(encoding="utf-8"), "update\n")

    def test_failed_request_replace_keeps_the_old_request(self) -> None:
        self.request_path.write_text("check\n", encoding="utf-8")
        with (
            patch.object(Path, "replace", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            updater.request("update")

        self.assertEqual(self.request_path.read_text(encoding="utf-8"), "check\n")

    async def test_missing_status_and_polling_timeout(self) -> None:
        sleep = AsyncMock()
        with patch.object(panel, "asyncio", SimpleNamespace(sleep=sleep)):
            await panel.cb_admin(_callback(OWNER, "adm:upd"))
        self.assertIn("No data yet", self.show.await_args.args[1])

        self.show.reset_mock()
        sleep.reset_mock()
        with (
            patch.object(panel, "asyncio", SimpleNamespace(sleep=sleep)),
            patch.object(panel, "UPDATE_POLL_TIMEOUT", 3.0),
            patch.object(panel, "UPDATE_POLL_STEP", 1.0),
        ):
            await panel.cb_admin(_callback(OWNER, "adm:updc"))

        self.assertEqual(sleep.await_count, 3)
        text = self.show.await_args.args[1]
        self.assertIn("did not answer", text)
        self.assertIn("No data yet", text)

    async def test_broken_status_file_is_soft(self) -> None:
        self.status_path.write_bytes(b"\xff\xfe junk\x00\nbot\tshort\n")
        await panel.cb_admin(_callback(OWNER, "adm:upd"))
        self.assertIn("No data yet", self.show.await_args.args[1])

    async def test_partial_status_shows_what_parsed(self) -> None:
        self.status_path.write_text(
            f"checked_at\t{NEW}\nbot\tupdate-available\n", encoding="utf-8"
        )
        await panel.cb_admin(_callback(OWNER, "adm:upd"))
        text = self.show.await_args.args[1]
        self.assertIn(NEW, text)
        self.assertIn("no data", text)

    async def test_request_permission_error_is_reported(self) -> None:
        with patch.object(updater, "request", side_effect=PermissionError):
            await panel.cb_admin(_callback(OWNER, "adm:updc"))

        self.assertIn(
            "Updater is not available on this server",
            self.answer.await_args.args[1],
        )
        self.assertIn(
            "Updater is not available on this server",
            self.show.await_args.args[1],
        )

    async def test_detail_is_html_escaped(self) -> None:
        self._write_status(
            NEW,
            "check",
            bot=("failed", "abc1234", "def5678", "git <pull> & merge > conflict"),
            brain=("up-to-date", "abc1234", "abc1234", ""),
        )
        await panel.cb_admin(_callback(OWNER, "adm:upd"))
        text = self.show.await_args.args[1]
        self.assertIn("git &lt;pull&gt; &amp; merge &gt; conflict", text)
        self.assertNotIn("<pull>", text)
        self.assertIn("up to date", text)
