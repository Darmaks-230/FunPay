"""
Запуск всех ботов одной командой (см. start.bat).

- main.py              — Discord-таблица, отдельный процесс
- FunPay_commands.py   — команды /money, /info, /help + проверка фарма
- FunPay_messages.py   — пересылка сообщений FunPay в Discord
- auto_raise.py        — автоподнятие лотов
- Starvell_bot.py      — то же для Starvell: команды, сообщения в Discord,
                         продажи в общую таблицу, автоподнятие

Все FunPay-модули работают через ОДНО подключение к FunPay
(funpay_shared.py): один опрос событий вместо двух и одна сессия
для поднятия. Если какой-то бот упадёт, он перезапустится сам,
остальные продолжат работать.

Дополнительные аккаунты FunPay/Starvell (FUNPAY_GOLDEN_KEY_2,
STARVELL_SESSION_2, ... в .env, см. accounts.py) запускаются отдельными
процессами: run_all.py --account 2. Таблица и Discord у них общие.
"""

import argparse
import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dotenv import load_dotenv
from funpaybotengine.runner.config import RunnerConfig

import accounts


def parse_account() -> str:
    parser = argparse.ArgumentParser()
    parser.add_argument("--account", default=accounts.MAIN_ACCOUNT)
    return parser.parse_args().account


# Настройки аккаунта подменяются до импорта ботов: они читают .env при импорте
load_dotenv(Path(__file__).resolve().parent / ".env")
accounts.use_account(parse_account())

from funpay_shared import (  # noqa: E402
    BASE_DIR,
    FUNPAY_ENABLED,
    POLL_SECONDS,
    bot,
    chat_storage,
    dispatcher,
    login_ok,
    wait_for_login,
)

import FunPay_commands  # noqa: E402
import FunPay_messages  # noqa: E402
import FunPay_sales  # noqa: E402
import Starvell_bot  # noqa: E402
import auto_raise  # noqa: E402
import lot_descriptions  # noqa: E402
import offer_copy  # noqa: E402


RESTART_DELAY_SECONDS = 15

# Даём основному опросу FunPay подключиться, потом поднимаем лоты
RAISE_START_DELAY_SECONDS = 20


def setup_logging() -> None:
    log_dir = BASE_DIR / "logs"
    log_dir.mkdir(exist_ok=True)

    file_handler = RotatingFileHandler(
        # У каждого аккаунта свой файл: несколько процессов не могут
        # по очереди переименовывать один и тот же лог
        accounts.state_file("logs/bots.log"),
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        handlers=[
            file_handler,
            logging.StreamHandler(),
        ],
    )

    # discord.py очень разговорчив на INFO
    logging.getLogger("discord").setLevel(logging.WARNING)
    # Каждый запрос опроса FunPay («Making POST request to .../runner/»)
    logging.getLogger("funpaybotengine.session").setLevel(logging.WARNING)


async def supervise(name, start_coroutine, start_delay: float = 0) -> None:
    """Запускает задачу и перезапускает её, если она упала или завершилась."""

    logger = logging.getLogger("run_all")

    if start_delay:
        await asyncio.sleep(start_delay)

    while True:
        try:
            logger.info("▶ %s запущен", name)
            await start_coroutine()
            logger.warning("%s завершился", name)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("%s упал", name)

        logger.info(
            "%s будет перезапущен через %s сек.",
            name,
            RESTART_DELAY_SECONDS,
        )
        await asyncio.sleep(RESTART_DELAY_SECONDS)


async def run_main_table_bot() -> None:
    """main.py вызывает bot.run() при импорте, поэтому идёт отдельным процессом."""

    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        str(BASE_DIR / "main.py"),
        cwd=str(BASE_DIR),
    )

    try:
        return_code = await process.wait()
        logging.getLogger("run_all").warning(
            "main.py завершился с кодом %s",
            return_code,
        )
    finally:
        if process.returncode is None:
            process.terminate()
            await process.wait()


async def run_funpay_polling() -> None:
    """Опрос FunPay. С неработающим ключом ждёт, а не падает каждые 15 секунд."""

    await wait_for_login()

    try:
        await bot.listen_events(
            dispatcher,
            config=RunnerConfig(interval=POLL_SECONDS),
            session_storage=chat_storage,
        )
    finally:
        # Опрос остановился (например, ключ перестал работать) — при
        # перезапуске сначала снова проверим вход
        login_ok.clear()


async def run_extra_account(number: str) -> None:
    """Дополнительный аккаунт — отдельный процесс со своими настройками."""

    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        str(BASE_DIR / "run_all.py"),
        "--account",
        number,
        cwd=str(BASE_DIR),
    )

    try:
        return_code = await process.wait()
        logging.getLogger("run_all").warning(
            "Аккаунт %s завершился с кодом %s",
            number,
            return_code,
        )
    finally:
        if process.returncode is None:
            process.terminate()
            await process.wait()


async def run_funpay_messages_discord() -> None:
    client = FunPay_messages.discord_client

    if client.is_closed():
        client.clear()

    await client.start(FunPay_messages.DISCORD_TOKEN)


async def main() -> None:
    setup_logging()

    FunPay_commands.setup()

    dispatcher.connect_routers(
        FunPay_commands.router,
        FunPay_messages.router,
        FunPay_sales.router,
    )

    label = accounts.label()
    tasks = [
        supervise(f"Discord для сообщений{label}", run_funpay_messages_discord),
        supervise(f"Starvell{label}", Starvell_bot.run),
    ]

    if FUNPAY_ENABLED:
        tasks += [
            supervise(f"Опрос FunPay{label}", run_funpay_polling),
            supervise(f"Очистка старых каналов{label}", FunPay_messages.cleanup_inactive_channels),
            supervise(f"Проверка фарма{label}", FunPay_commands.farm_checker),
            supervise(
                f"Автоподнятие{label}",
                auto_raise.raise_loop,
                start_delay=RAISE_START_DELAY_SECONDS,
            ),
        ]

    # Таблица и смена описаний — одни на все аккаунты
    if accounts.is_main():
        tasks += [
            supervise("Discord-таблица (main.py)", run_main_table_bot),
            supervise("Описания лотов", lot_descriptions.jobs_loop),
            supervise(
                "Копирование лотов на другие аккаунты",
                offer_copy.copy_loop,
                start_delay=RAISE_START_DELAY_SECONDS,
            ),
        ]
        tasks += [
            supervise(f"Аккаунт {number}", lambda number=number: run_extra_account(number))
            for number in accounts.extra_accounts()
        ]

    await asyncio.gather(*tasks)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Все боты остановлены.")
