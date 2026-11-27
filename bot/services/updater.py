"""Заявки на автообновление и чтение статуса корневого апдейтера.

Каталог — StateDirectory=kapum-chatbot из ``chat_bot.service``: бот работает от
пользователя brain, а корневой апдейтер (``kapum-update.*``) читает заявку,
удаляет её и только он пишет статус. Пути фиксированные, поэтому новых
настроек в ``bot/config.py`` и ``.env.example`` нет.
"""

from __future__ import annotations

from pathlib import Path

# StateDirectory=kapum-chatbot в chat_bot.service (/var/lib/kapum-chatbot).
STATE_DIR = Path("/var/lib/kapum-chatbot")
REQUEST_PATH = STATE_DIR / "update-request"
STATUS_PATH = STATE_DIR / "update-status"

# Файл статуса пишет root, но каталог принадлежит brain, то есть файл можно
# перезаписать чем угодно: больше этого не читаем, чтобы экран панели не
# раздулся (лимит Telegram — 4096 символов).
MAX_STATUS_CHARS = 64 * 1024
# Поля статуса тоже недоверенные: timestamp, режим и хеши короткие, лишнее
# отбрасываем. detail апдейтер обещает до 300 символов.
MAX_FIELD_CHARS = 64
MAX_DETAIL_CHARS = 300


def request(action: str) -> None:
    """Создать или перезаписать заявку (``check`` / ``update``).

    Пишем во временный файл рядом и подменяем им заявку: root не должен
    прочитать полупустой ``update-request`` и счесть его битым.

    ``OSError`` означает, что апдейтер не установлен или недоступен для
    пользователя бота; вызывающая сторона показывает мягкое уведомление.
    """
    tmp = REQUEST_PATH.with_name(REQUEST_PATH.name + ".tmp")
    tmp.write_text(f"{action}\n", encoding="utf-8")
    tmp.replace(REQUEST_PATH)


def _field(value: str) -> str:
    return value.strip()[:MAX_FIELD_CHARS]


def read_status() -> dict:
    """Разобрать файл статуса в обычный dict.

    Читаем не больше ``MAX_STATUS_CHARS``, а поля обрезаем (``checked_at``,
    ``mode``, ``result``, ``head``, ``remote`` — до ``MAX_FIELD_CHARS``,
    ``detail`` — до ``MAX_DETAIL_CHARS``): файл недоверенный и не должен
    раздувать экран панели за лимит Telegram.

    Нет файла, нет прав на чтение или строки битые — возвращается пустой dict
    (или только то, что удалось разобрать): экран панели деградирует мягко.
    """
    try:
        with STATUS_PATH.open(encoding="utf-8", errors="replace") as handle:
            raw = handle.read(MAX_STATUS_CHARS)
    except OSError:
        return {}
    status: dict = {}
    for line in raw.splitlines():
        parts = line.split("\t")
        key = parts[0]
        if key in ("checked_at", "mode") and len(parts) > 1:
            status[key] = _field(parts[1])
        elif key in ("bot", "brain") and len(parts) > 4:
            status[key] = {
                "result": _field(parts[1]),
                "head": _field(parts[2]),
                "remote": _field(parts[3]),
                "detail": parts[4][:MAX_DETAIL_CHARS],
            }
    return status
