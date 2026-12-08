"""Local launch guards. No tokens are persisted by this module."""

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path


def verify_identity(identity, expected):
    if identity.get("username", "").casefold() != expected.casefold():
        raise SystemExit(f"Неверный бот. Для этого запуска нужен @{expected}. Проверь токен BotFather.")


def verify_polling(api):
    if api.call("getWebhookInfo").get("url"):
        raise SystemExit("У бота настроен webhook. Перед polling нужно управляемо отключить прежний запуск и webhook.")


@contextmanager
def bot_instance(bot_id):
    directory = Path(tempfile.gettempdir()) / "firevpn-polling-locks"
    directory.mkdir(exist_ok=True)
    path = directory / f"{int(bot_id)}.lock"
    with path.open("a+b") as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("Этот бот уже запущен на этом компьютере. Закрой прежний экземпляр.") from None
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
