"""Клавиатура лимита токенов: детект по finish_reason и кнопки повтора.

Живые Telegram/API не вызываются: _single_shot, deliver_answer и
_answer_with_ai подменяются моками.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from contextlib import ExitStack, asynccontextmanager, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bot.config import config
from bot.handlers import chat
from bot.keyboards.inline import get_answer_keyboard
from bot.services.access import AccessResult
from bot.services.ai_client import AIClient, ChatResult, _extract_finish_reason

QUESTION = "расскажи очень подробно про устройство квантовых компьютеров"


@asynccontextmanager
async def _no_wait(*args, **kwargs):
    yield SimpleNamespace()


def _message():
    return SimpleNamespace(
        chat=SimpleNamespace(id=1, type="private"),
        from_user=SimpleNamespace(id=1),
        bot=SimpleNamespace(send_chat_action=AsyncMock()),
        answer=AsyncMock(),
    )


def _service(**settings):
    base = {
        "model": "m", "system_prompt": "sys",
        "temperature": 0.5, "max_tokens": 100,
    }
    base.update(settings)
    return SimpleNamespace(
        get_user_settings=AsyncMock(return_value=base),
        get_history=AsyncMock(return_value=[]),
        add_message=AsyncMock(return_value=SimpleNamespace(id=1)),
    )


class FinishReasonTests(unittest.TestCase):
    def test_extract_finish_reason(self) -> None:
        data = {
            "choices": [{"finish_reason": "length", "message": {"content": "x"}}]
        }
        self.assertEqual(_extract_finish_reason(data), "length")
        self.assertIsNone(_extract_finish_reason({"choices": []}))
        self.assertIsNone(_extract_finish_reason({}))
        self.assertIsNone(
            _extract_finish_reason({"choices": [{"finish_reason": None}]})
        )
        self.assertIsNone(
            _extract_finish_reason({"choices": [{"finish_reason": "null"}]})
        )

    def test_hit_token_limit_property(self) -> None:
        self.assertTrue(ChatResult(content="x", finish_reason="Length").hit_token_limit)
        self.assertTrue(ChatResult(content="x", finish_reason="length").hit_token_limit)
        self.assertFalse(ChatResult(content="x", finish_reason="stop").hit_token_limit)
        self.assertFalse(ChatResult(content="x").hit_token_limit)

    def test_parse_result_carries_finish_reason(self) -> None:
        data = {
            "choices": [{
                "finish_reason": "length",
                "message": {"content": "обо"},
            }],
        }
        result = AIClient._parse_result(data)
        self.assertEqual(result.finish_reason, "length")
        self.assertTrue(result.hit_token_limit)


class NativeStreamFinishReasonTests(unittest.TestCase):
    def test_native_stream_emits_finish_reason(self) -> None:
        """Трансляция native SSE не должна терять finish_reason=length."""

        async def chunks():
            yield (
                b'data: {"output":{"choices":[{"message":{"content":"hello"}}],'
                b'"usage":{"output_tokens":5}}}\n'
            )
            yield (
                b'data: {"output":{"choices":[{"message":{"content":""}}],'
                b'"finish_reason":"length","usage":{"output_tokens":100}}}\n'
            )

        client = SimpleNamespace(
            _error_secrets=list,
            _normalize_content=lambda content: content,
        )
        reasons: list[str] = []

        async def collect() -> None:
            async for line in AIClient._native_stream_lines(client, chunks(), "m"):
                if not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    continue
                event = json.loads(data)
                for choice in event.get("choices") or []:
                    if choice.get("finish_reason") is not None:
                        reasons.append(choice["finish_reason"])

        asyncio.run(collect())
        self.assertIn("length", reasons)


class StreamAttemptFinishReasonTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_shaped_stream_captures_finish_reason(self) -> None:
        """Парсер SSE забирает finish_reason из чанков совместимого режима."""

        async def fake_lines(payload, model_id):
            yield 'data: {"choices":[{"delta":{"content":"обо"}}]}'
            yield (
                'data: {"choices":[{"delta":{},"finish_reason":"length"}],'
                '"usage":{"total_tokens":10}}'
            )
            yield "data: [DONE]"

        from bot.services.ai_client import ai_client

        with patch.object(ai_client, "_stream_lines", fake_lines):
            result = await ai_client._stream_attempt(
                {"model": "m", "messages": []}, None, "m"
            )
        self.assertEqual(result.content, "обо")
        self.assertEqual(result.finish_reason, "length")
        self.assertTrue(result.hit_token_limit)


class AnswerKeyboardTests(unittest.TestCase):
    def test_limit_buttons_added(self) -> None:
        markup = get_answer_keyboard(export_id=5, limit_hit=True)
        datas = [
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
        ]
        self.assertIn("limit:raise", datas)
        self.assertIn("limit:short", datas)

    def test_no_buttons_returns_none(self) -> None:
        self.assertIsNone(get_answer_keyboard(limit_hit=False))


class RaiseLadderTests(unittest.TestCase):
    def setUp(self) -> None:
        chat._limit_raises.clear()
        self.addCleanup(chat._limit_raises.clear)

    def test_each_press_adds_half_of_usual(self) -> None:
        first = chat._next_raise_limit(1, QUESTION, 1000)
        second = chat._next_raise_limit(1, QUESTION, 1000)
        self.assertEqual(first, 1500)
        self.assertEqual(second, 2000)

    def test_new_question_resets_ladder(self) -> None:
        chat._next_raise_limit(1, QUESTION, 1000)
        reset = chat._next_raise_limit(1, "другой вопрос", 1000)
        self.assertEqual(reset, 1500)


class AnswerLimitMarkupTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, result: ChatResult):
        message, service = _message(), _service()
        single = AsyncMock(return_value=result)
        deliver = AsyncMock(return_value=True)
        markup = Mock(return_value=None)
        with ExitStack() as stack:
            for item in (
                patch.object(config, "stream_responses", False),
                patch.object(config, "request_intent", False),
                patch.object(config, "enable_image_generation", False),
                patch.object(config, "enable_file_replies", False),
                patch.object(chat, "search_configured", return_value=False),
                patch.object(chat, "mcp_available", return_value=False),
                patch.object(chat, "waiting", _no_wait),
                patch.object(chat, "_single_shot", single),
                patch.object(chat, "deliver_answer", deliver),
                patch.object(chat, "safe_answer", AsyncMock()),
                patch.object(chat, "guest_hint", return_value=None),
                patch.object(chat, "_retry_markup", markup),
                patch.object(chat, "refund_access", AsyncMock()),
            ):
                stack.enter_context(item)
            await chat._answer_with_ai(
                message, service, QUESTION, AccessResult(True, "admin")
            )
        return single, deliver, markup

    async def test_truncated_answer_gets_limit_buttons(self) -> None:
        _single, _deliver, markup = await self._run(ChatResult(
            content="обо", finish_reason="length", elapsed=0.1,
        ))
        self.assertTrue(markup.call_args.kwargs["limit_hit"])

    async def test_complete_answer_has_no_limit_buttons(self) -> None:
        _single, _deliver, markup = await self._run(ChatResult(
            content="полный ответ", finish_reason="stop", elapsed=0.1,
        ))
        self.assertFalse(markup.call_args.kwargs["limit_hit"])

    async def test_empty_limit_answer_refunds_and_offers_buttons(self):
        """Размышления съели лимит до первого токена: квота возвращена,
        под уведомлением — те же кнопки повтора."""
        message, service = _message(), _service()
        single = AsyncMock(return_value=ChatResult(
            content=None, finish_reason="length", elapsed=0.1,
        ))
        markup = Mock(return_value=None)
        notice = AsyncMock(return_value=True)
        refund = AsyncMock()
        with ExitStack() as stack:
            for item in (
                patch.object(config, "stream_responses", False),
                patch.object(config, "request_intent", False),
                patch.object(config, "enable_image_generation", False),
                patch.object(config, "enable_file_replies", False),
                patch.object(chat, "search_configured", return_value=False),
                patch.object(chat, "mcp_available", return_value=False),
                patch.object(chat, "waiting", _no_wait),
                patch.object(chat, "_single_shot", single),
                patch.object(chat, "deliver_answer", AsyncMock()),
                patch.object(chat, "safe_answer", notice),
                patch.object(chat, "guest_hint", return_value=None),
                patch.object(chat, "_retry_markup", markup),
                patch.object(chat, "refund_access", refund),
            ):
                stack.enter_context(item)
            await chat._answer_with_ai(
                message, service, QUESTION, AccessResult(True, "admin")
            )
        refund.assert_awaited_once()
        self.assertTrue(markup.call_args.kwargs["limit_hit"])
        self.assertIn("token limit", notice.await_args.args[1])

    async def test_concise_and_override_reach_the_request(self) -> None:
        """Параметры повтора доходят до запроса: лимит заменён, подсказка
        добавлена, сохранённые настройки не тронуты."""
        message, service = _message(), _service(max_tokens=1000)
        single = AsyncMock(return_value=ChatResult(
            content="коротко", finish_reason="stop", elapsed=0.1,
        ))
        with ExitStack() as stack:
            for item in (
                patch.object(config, "stream_responses", False),
                patch.object(config, "request_intent", False),
                patch.object(config, "enable_image_generation", False),
                patch.object(config, "enable_file_replies", False),
                patch.object(chat, "search_configured", return_value=False),
                patch.object(chat, "mcp_available", return_value=False),
                patch.object(chat, "waiting", _no_wait),
                patch.object(chat, "_single_shot", single),
                patch.object(chat, "deliver_answer", AsyncMock(return_value=True)),
                patch.object(chat, "safe_answer", AsyncMock()),
                patch.object(chat, "guest_hint", return_value=None),
                patch.object(chat, "_retry_markup", Mock(return_value=None)),
            ):
                stack.enter_context(item)
            await chat._answer_with_ai(
                message, service, QUESTION, AccessResult(True, "admin"),
                max_tokens_override=1500, concise=True,
            )
        messages, _model, shot_settings, _tools = single.await_args.args
        self.assertEqual(shot_settings["max_tokens"], 1500)
        self.assertIn(chat.CONCISE_ANSWER_HINT, messages[0]["content"])
        # Сохранённые настройки не изменены копией для запроса.
        self.assertEqual(service.get_user_settings.return_value["max_tokens"], 1000)


def _callback(data: str, chat_type: str = "private"):
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=7),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=7, type=chat_type),
            bot=SimpleNamespace(),
            answer=AsyncMock(),
        ),
    )


@contextmanager
def _fake_slot(*args, **kwargs):
    yield True


class LimitCallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        chat._last_questions.clear()
        chat._limit_raises.clear()
        self.addCleanup(chat._last_questions.clear)
        self.addCleanup(chat._limit_raises.clear)

    async def _run(self, data: str, *, question: str | None = QUESTION):
        if question is not None:
            chat._last_questions[7] = question
        callback = _callback(data)
        ask = AsyncMock()
        service = SimpleNamespace(
            get_user_settings=AsyncMock(return_value={
                "model": "m", "system_prompt": "sys",
                "temperature": 0.5, "max_tokens": 1000,
            }),
            session=SimpleNamespace(close=AsyncMock()),
        )
        with ExitStack() as stack:
            for item in (
                patch.object(chat, "safe_answer_callback", AsyncMock()),
                patch.object(chat, "safe_edit_text", AsyncMock()),
                patch.object(chat, "safe_answer", AsyncMock()),
                patch.object(
                    chat, "limits",
                    SimpleNamespace(slot=_fake_slot, BUSY_MESSAGE="busy"),
                ),
                patch.object(
                    chat, "_open_registered_user", AsyncMock(return_value=service)
                ),
                patch.object(
                    chat, "check_access",
                    AsyncMock(return_value=AccessResult(True, "user")),
                ),
                patch.object(chat, "refund_access", AsyncMock()),
                patch.object(chat, "_answer_with_ai", ask),
            ):
                stack.enter_context(item)
            if data == "limit:raise":
                await chat.cb_raise_answer_limit(callback)
            else:
                await chat.cb_shorter_answer(callback)
        return ask

    async def test_raise_button_asks_with_150_percent(self) -> None:
        ask = await self._run("limit:raise")
        ask.assert_awaited_once()
        kwargs = ask.await_args.kwargs
        self.assertEqual(kwargs["max_tokens_override"], 1500)
        self.assertFalse(kwargs["concise"])

    async def test_raise_twice_stacks_to_200_percent(self) -> None:
        await self._run("limit:raise")
        ask = await self._run("limit:raise")
        self.assertEqual(ask.await_args.kwargs["max_tokens_override"], 2000)

    async def test_short_button_asks_concisely_without_override(self) -> None:
        ask = await self._run("limit:short")
        ask.assert_awaited_once()
        kwargs = ask.await_args.kwargs
        self.assertIsNone(kwargs["max_tokens_override"])
        self.assertTrue(kwargs["concise"])

    async def test_group_chats_are_rejected(self) -> None:
        chat._last_questions[7] = QUESTION
        callback = _callback("limit:raise", chat_type="group")
        with (
            patch.object(chat, "safe_answer_callback", AsyncMock()) as notice,
            patch.object(chat, "_answer_with_ai", AsyncMock()) as ask,
        ):
            await chat.cb_raise_answer_limit(callback)
        ask.assert_not_awaited()
        self.assertTrue(notice.await_args.kwargs.get("show_alert"))

    async def test_missing_question_asks_to_repeat(self) -> None:
        ask = await self._run("limit:raise", question=None)
        ask.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
