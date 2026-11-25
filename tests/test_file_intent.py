"""Намерение «дай файл»: подсказка, каталог инструментов и протокольный повтор.

Живые Telegram/MCP/API не вызываются: _single_shot, deliver_answer,
send_reply_files и chat_with_tools подменяются моками.
"""

from __future__ import annotations

import unittest
from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.config import config
from bot.handlers import chat
from bot.services.access import AccessResult
from bot.services.ai_client import ChatResult, ToolCall
from bot.services.outgoing_files import file_intent_hint
from bot.services.request_intent import Intent
from bot.services.untrusted import wrap_untrusted

QUESTION = "дай файл со скриптом для mssql который делает бэкап"


@asynccontextmanager
async def _no_wait(*args, **kwargs):
    yield SimpleNamespace()


def _names(tools) -> set[str]:
    return {
        str((tool.get("function") or {}).get("name", "")) for tool in tools or []
    }


def _message():
    return SimpleNamespace(
        chat=SimpleNamespace(id=1, type="private"),
        from_user=SimpleNamespace(id=1),
        bot=SimpleNamespace(send_chat_action=AsyncMock()),
        answer=AsyncMock(),
    )


def _service(history=None):
    return SimpleNamespace(
        get_user_settings=AsyncMock(return_value={
            "model": "m", "system_prompt": "sys",
            "temperature": 0.5, "max_tokens": 100,
        }),
        get_history=AsyncMock(return_value=history or []),
        add_message=AsyncMock(return_value=SimpleNamespace(id=1)),
    )


class FileIntentFlowTests(unittest.IsolatedAsyncioTestCase):
    async def _run(
        self,
        single,
        deliver,
        *,
        send_files=None,
        history=None,
        retry=None,
        extra=(),
    ):
        """Прогнать _answer_with_ai с подтверждённым намерением FILE."""
        message, service = _message(), _service(history)
        access = AccessResult(True, "admin")
        with ExitStack() as stack:
            for item in (
                patch.object(config, "stream_responses", False),
                patch.object(config, "request_intent", True),
                patch.object(config, "enable_image_generation", True),
                patch.object(config, "enable_file_replies", True),
                patch.object(config, "enable_web_search", False),
                patch.object(chat, "search_configured", return_value=False),
                patch.object(chat, "mcp_available", return_value=False),
                patch.object(
                    chat, "classify_request",
                    AsyncMock(return_value=Intent.FILE),
                ),
                patch.object(chat, "waiting", _no_wait),
                patch.object(chat, "_single_shot", single),
                patch.object(chat, "deliver_answer", deliver),
                patch.object(chat, "safe_answer", AsyncMock()),
                patch.object(chat, "guest_hint", return_value=None),
                patch.object(chat, "_retry_markup", return_value=None),
                patch.object(chat, "refund_access", AsyncMock()),
                *extra,
            ):
                stack.enter_context(item)
            if send_files is not None:
                stack.enter_context(
                    patch.object(chat, "send_reply_files", send_files)
                )
            if retry is not None:
                stack.enter_context(
                    patch.object(chat.ai_client, "chat_with_tools", retry)
                )
            await chat._answer_with_ai(
                message, service, QUESTION, access, intent_text=QUESTION,
            )
        return message, service

    async def test_file_intent_offers_tool_and_applies_hint(self):
        """Подтверждённое намерение: send_files предложен, картинка снята,
        системный промпт дополнен указанием отдать файл."""
        single = AsyncMock(return_value=ChatResult(content="готово", elapsed=0.1))
        deliver = AsyncMock(return_value=True)
        retry = AsyncMock(return_value=ChatResult(content="x", elapsed=0.1))
        await self._run(single, deliver, retry=retry)
        messages, _model, _settings, tools = single.await_args.args
        self.assertEqual(_names(tools), {"send_files"})
        self.assertIn(file_intent_hint(), messages[0]["content"])

    async def test_model_file_call_is_executed(self):
        """Модель вызвала send_files — файл уходит пользователю."""
        arguments = {"files": [{"filename": "backup.sql", "content": "SELECT 1;"}]}
        single = AsyncMock(return_value=ChatResult(
            content=None,
            tool_calls=[ToolCall(id="c1", name="send_files", arguments=arguments)],
            elapsed=0.1,
        ))
        deliver = AsyncMock(return_value=True)
        send_files = AsyncMock(return_value=True)
        await self._run(single, deliver, send_files=send_files)
        send_files.assert_awaited_once()
        self.assertEqual(send_files.await_args.args[1], arguments)
        deliver.assert_not_awaited()  # текста не было — только файл

    async def test_text_answer_gets_one_forced_send_files_retry(self):
        """Модель ответила текстом без вызова — один повтор принуждает
        send_files; исходный текст остаётся пользователю."""
        single = AsyncMock(return_value=ChatResult(
            content="Вот скрипт: SELECT 1;", elapsed=0.1,
        ))
        deliver = AsyncMock(return_value=True)
        send_files = AsyncMock(return_value=True)
        retry = AsyncMock(return_value=ChatResult(
            tool_calls=[ToolCall(
                id="c2", name="send_files",
                arguments={"files": [{"filename": "script.sql", "content": "SELECT 1;"}]},
            )],
            elapsed=0.2,
        ))
        await self._run(single, deliver, send_files=send_files, retry=retry)
        retry.assert_awaited_once()
        kwargs = retry.await_args.kwargs
        self.assertEqual(
            kwargs["tool_choice"],
            {"type": "function", "function": {"name": "send_files"}},
        )
        self.assertEqual(_names(kwargs["tools"]), {"send_files"})
        # Запас +50% к обычному лимиту и готовый ответ в контексте повтора.
        self.assertEqual(kwargs["max_tokens"], 150)
        self.assertEqual(kwargs["messages"][-1]["role"], "assistant")
        self.assertIn("SELECT 1", kwargs["messages"][-1]["content"])
        send_files.assert_awaited_once()
        # Текст не потерян: он доставлен до отправки файла.
        self.assertIn("SELECT 1", deliver.await_args.args[2])

    async def test_retry_happens_at_most_once(self):
        """Повтор без результата не зацикливается: один вызов chat_with_tools."""
        single = AsyncMock(return_value=ChatResult(content="ответ", elapsed=0.1))
        deliver = AsyncMock(return_value=True)
        retry = AsyncMock(return_value=ChatResult(content="no calls", elapsed=0.1))
        await self._run(single, deliver, retry=retry)
        retry.assert_awaited_once()
        self.assertIn("ответ", deliver.await_args.args[2])

    async def test_untrusted_history_disables_intent_flow(self):
        """Недоверенная история: ни подсказки, ни повтора — taint-гейт выше."""
        single = AsyncMock(return_value=ChatResult(content="готово", elapsed=0.1))
        deliver = AsyncMock(return_value=True)
        retry = AsyncMock(return_value=ChatResult(content="x", elapsed=0.1))
        history = [
            {"role": "user", "content": wrap_untrusted("document", "внешний текст")},
        ]
        await self._run(single, deliver, history=history, retry=retry)
        messages = single.await_args.args[0]
        self.assertNotIn(file_intent_hint(), messages[0]["content"])
        retry.assert_not_awaited()

    async def test_disabled_file_replies_skip_intent_flow(self):
        """ENABLE_FILE_REPLIES=false: инструмента нет, подсказки нет."""
        single = AsyncMock(return_value=ChatResult(content="готово", elapsed=0.1))
        deliver = AsyncMock(return_value=True)
        retry = AsyncMock(return_value=ChatResult(content="x", elapsed=0.1))
        await self._run(
            single, deliver, retry=retry,
            extra=(patch.object(config, "enable_file_replies", False),),
        )
        messages, _model, _settings, tools = single.await_args.args
        self.assertEqual(_names(tools), set())
        self.assertNotIn(file_intent_hint(), messages[0]["content"])
        retry.assert_not_awaited()

    async def test_file_intent_is_not_auto_combined(self):
        """Авто-сбор источников не запускается: после него синтез идёт без
        инструментов, и файл не смог бы уйти."""
        single = AsyncMock(return_value=ChatResult(content="готово", elapsed=0.1))
        deliver = AsyncMock(return_value=True)
        combined = AsyncMock()
        retry = AsyncMock(return_value=ChatResult(content="x", elapsed=0.1))
        mcp_tools = [{"function": {"name": "mcp__brain__search_notes"}}]
        await self._run(
            single, deliver, retry=retry,
            extra=(
                patch.object(chat, "search_configured", return_value=True),
                patch.object(chat, "mcp_available", return_value=True),
                patch.object(
                    chat, "mcp_manager",
                    SimpleNamespace(
                        openai_tools=AsyncMock(return_value=mcp_tools),
                        is_mcp_tool=lambda name: name.startswith("mcp__"),
                    ),
                ),
                patch.object(chat, "apply_combined_hint", combined),
            ),
        )
        combined.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
