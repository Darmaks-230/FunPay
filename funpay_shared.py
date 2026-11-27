"""
Общий FunPay-клиент для всех ботов.

Раньше каждый бот создавал свой Bot и сам опрашивал FunPay,
из-за чего с одним golden_key шло 2-3 параллельных потока
запросов и FunPay начинал тормозить. Теперь у всех модулей
одна сессия и один поток событий (listen_events), а каждый
модуль подключает к нему свой Router.
"""

import asyncio
import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from funpaybotengine import Bot, Dispatcher
from funpaybotengine.exceptions.bot_exceptions import BotUnauthenticatedError
from funpaybotengine.exceptions.session_exceptions import RateLimitExceededError
from funpaybotengine.storage.inmemory import InMemoryStorage

import accounts


BASE_DIR = Path(__file__).resolve().parent

load_dotenv(BASE_DIR / ".env")

GOLDEN_KEY = os.getenv("FUNPAY_GOLDEN_KEY", "").strip()

# У дополнительного аккаунта может быть только Starvell
FUNPAY_ENABLED = bool(GOLDEN_KEY)

if not FUNPAY_ENABLED and accounts.is_main():
    raise RuntimeError("Не найден FUNPAY_GOLDEN_KEY в файле .env")


# Прокси для FunPay (если FunPay не пускает сервер):
# FUNPAY_PROXY=http://логин:пароль@адрес:порт или socks5://...
PROXY = os.getenv("FUNPAY_PROXY", "").strip() or None

# Как часто спрашивать FunPay о новых сообщениях. Чаще 4 секунд нельзя:
# FunPay начинает отвечать «слишком много запросов» и блокирует сервер
POLL_SECONDS = max(float(os.getenv("FUNPAY_POLL_SECONDS", "") or 8), 4)

bot = Bot(golden_key=GOLDEN_KEY, proxy=PROXY)
dispatcher = Dispatcher()

# Превью чатов из опроса FunPay: по chat_id даёт ник собеседника.
# Передаётся в listen_events(..., session_storage=chat_storage).
chat_storage = InMemoryStorage()

# Пока ключ не работает, повторяем вход раз в 5 минут
LOGIN_RETRY_SECONDS = 5 * 60
# FunPay просит подождать (слишком много запросов): пауза растёт до 10 минут
RATE_LIMIT_FIRST_SECONDS = 60
RATE_LIMIT_MAX_SECONDS = 10 * 60

# Ключ FunPay работает: опрос, проверка фарма и поднятие ждут этого,
# а не падают с ошибкой каждые 15 секунд
login_ok = asyncio.Event()


def key_setting_name() -> str:
    return "FUNPAY_GOLDEN_KEY" + ("" if accounts.is_main() else f"_{accounts.current()}")


async def wait_for_login() -> None:
    """Ждёт, пока FunPay примет golden_key. Пишет в лог один раз."""
    log = logging.getLogger("funpay")
    warned = False
    rate_limit_wait = 0

    while True:
        try:
            await bot.update()
        except RateLimitExceededError:
            login_ok.clear()
            if not rate_limit_wait:
                log.warning(
                    "FunPay%s: слишком много запросов, FunPay просит подождать. Жду и пробую снова.",
                    accounts.label(),
                )
            rate_limit_wait = min(
                max(rate_limit_wait * 2, RATE_LIMIT_FIRST_SECONDS),
                RATE_LIMIT_MAX_SECONDS,
            )
            await asyncio.sleep(rate_limit_wait)
            continue
        except BotUnauthenticatedError:
            login_ok.clear()
            if not warned:
                log.error(
                    "FunPay не принимает ключ %s — ключ устарел. Возьмите новый golden_key "
                    "из браузера, вставьте в .env и перезапустите ботов. Пока жду.",
                    key_setting_name(),
                )
                warned = True
            await asyncio.sleep(LOGIN_RETRY_SECONDS)
            continue

        if warned or rate_limit_wait:
            log.info("FunPay%s снова отвечает", accounts.label())
        login_ok.set()
        return
