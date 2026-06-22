"""
NFT Gift Upgrader — Telegram userbot (Telethon / MTProto).

Что умеет:
  * видеть NFT-подарки (collectible / star gifts), которые можно улучшить
    (у них есть флаг can_upgrade и указано количество звёзд на апгрейд);
  * показывать название подарка и сколько экземпляров уже улучшено
    (выпущено) — для этого строится ссылка вида
        https://t.me/nft/<Название>-<N>
    и перебором (бинарным поиском) ищется максимальный существующий N.
    Если ссылка отдаёт страницу подарка — экземпляр существует; если
    Telegram редиректит на telegram.org — такого номера ещё нет;
  * улучшать (upgrade) принадлежащий вам подарок по его порядковому
    номеру в списке `.mygifts` — действие тратит звёзды и необратимо,
    поэтому требует подтверждения.

Это ЮЗЕРБОТ: он работает от вашего аккаунта, а не от bot-токена, и
реагирует на ваши собственные исходящие сообщения с префиксом-командой
(по умолчанию ".").

Запуск:
    export TG_API_ID=123456
    export TG_API_HASH=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
    python gift_upgrader_userbot.py
При первом запуске Telethon попросит номер телефона и код подтверждения
и создаст файл сессии (по умолчанию gift_userbot.session).

ВНИМАНИЕ: автоматизация пользовательских аккаунтов формально ограничена
правилами Telegram. Используйте на свой риск и только со своим аккаунтом.
"""

import asyncio
import os
import re
import sys

import aiohttp
from telethon import TelegramClient, events, functions
from telethon.sessions import StringSession
from telethon.tl import types

# --------------------------------------------------------------------------- #
# Конфигурация (через переменные окружения)
# --------------------------------------------------------------------------- #
API_ID = int(os.getenv("TG_API_ID", "0") or "0")
API_HASH = os.getenv("TG_API_HASH", "")
# Можно задать готовую строковую сессию, чтобы не хранить .session-файл.
STRING_SESSION = os.getenv("TG_STRING_SESSION", "")
SESSION_NAME = os.getenv("TG_SESSION_NAME", "gift_userbot")
# Префикс команд юзербота (реагирует только на ВАШИ исходящие сообщения).
PREFIX = os.getenv("TG_CMD_PREFIX", ".")

# Параметры перебора t.me/nft ссылок.
NFT_BASE = "https://t.me/nft"
HTTP_TIMEOUT = float(os.getenv("NFT_HTTP_TIMEOUT", "10"))
# Верхний предохранитель на номер экземпляра, чтобы перебор не уходил в космос.
NFT_MAX_NUM = int(os.getenv("NFT_MAX_NUM", "10000000"))
# Сколько одновременных HTTP-запросов разрешаем (вежливость к t.me).
NFT_CONCURRENCY = int(os.getenv("NFT_CONCURRENCY", "8"))
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/123.0 Safari/537.36"
)


# --------------------------------------------------------------------------- #
# Вспомогательные функции
# --------------------------------------------------------------------------- #
def slugify_title(title: str) -> str:
    """Преобразовать название подарка в slug для ссылки t.me/nft.

    Telegram использует название без пробелов и спецсимволов, например
    "Plush Pepe" -> "PlushPepe".
    """
    return re.sub(r"[^A-Za-z0-9]", "", title or "")


async def nft_exists(session: aiohttp.ClientSession, slug: str, num: int) -> bool:
    """Существует ли экземпляр подарка по ссылке t.me/nft/<slug>-<num>.

    Возвращает True, если страница отдаёт конкретный collectible (HTTP 200
    без редиректа на другой хост), и False, если Telegram редиректит на
    telegram.org (такого номера нет).
    """
    url = f"{NFT_BASE}/{slug}-{num}"
    for attempt in range(3):
        try:
            async with session.get(
                url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT)
            ) as resp:
                # 200 -> страница подарка существует.
                if resp.status == 200:
                    return True
                # 3xx -> редирект (обычно на telegram.org) -> номера нет.
                if 300 <= resp.status < 400:
                    location = resp.headers.get("Location", "")
                    # Редирект внутри t.me/nft (нормализация) считаем за существование.
                    return "/nft/" in location
                # Любой другой код трактуем как "нет".
                return False
        except (aiohttp.ClientError, asyncio.TimeoutError):
            if attempt == 2:
                raise
            await asyncio.sleep(1.0 + attempt)
    return False


async def count_upgraded(slug: str) -> int:
    """Найти максимальный существующий номер экземпляра = сколько улучшено.

    Сначала экспоненциально расширяем верхнюю границу (1, 2, 4, 8, ...),
    пока ссылка существует, затем бинарным поиском находим последний
    существующий номер. Предполагается, что номера выдаются подряд (1..N).
    """
    connector = aiohttp.TCPConnector(limit=NFT_CONCURRENCY)
    headers = {"User-Agent": USER_AGENT}
    async with aiohttp.ClientSession(connector=connector, headers=headers) as session:
        # Нет даже первого экземпляра -> 0 улучшено.
        if not await nft_exists(session, slug, 1):
            return 0

        # Экспоненциально ищем границу, где экземпляр уже не существует.
        low = 1          # известно, что существует
        high = 2         # кандидат
        while high <= NFT_MAX_NUM and await nft_exists(session, slug, high):
            low = high
            high *= 2
        if high > NFT_MAX_NUM:
            high = NFT_MAX_NUM

        # Бинарный поиск последнего существующего номера в (low, high].
        # low существует, high — нет (или предохранитель).
        while low + 1 < high:
            mid = (low + high) // 2
            if await nft_exists(session, slug, mid):
                low = mid
            else:
                high = mid
        return low


def fmt_gift_catalog(gift) -> str:
    """Красиво описать подарок из каталога (StarGift)."""
    title = getattr(gift, "title", None) or f"Gift #{getattr(gift, 'id', '?')}"
    stars = getattr(gift, "stars", None)
    upgrade_stars = getattr(gift, "upgrade_stars", None)
    total = getattr(gift, "availability_total", None)
    remains = getattr(gift, "availability_remains", None)
    slug = slugify_title(title)

    lines = [f"🎁 *{title}*  (id `{getattr(gift, 'id', '?')}`)"]
    if stars is not None:
        lines.append(f"   ⭐ цена: {stars}")
    if upgrade_stars is not None:
        lines.append(f"   🔼 апгрейд: {upgrade_stars}⭐")
    if total is not None:
        issued = total - remains if remains is not None else None
        if issued is not None:
            lines.append(f"   📦 выпущено: {issued}/{total}")
        else:
            lines.append(f"   📦 всего: {total}")
    lines.append(f"   🔗 slug: `{slug}`")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Telethon-клиент и команды
# --------------------------------------------------------------------------- #
if STRING_SESSION:
    client = TelegramClient(StringSession(STRING_SESSION), API_ID, API_HASH)
else:
    client = TelegramClient(SESSION_NAME, API_ID, API_HASH)


def cmd(name: str):
    """Зарегистрировать обработчик ИСХОДЯЩЕЙ команды `<PREFIX><name>`.

    Используем именно `client.on(...)`, а не `events.register(...)`: register
    только помечает функцию, но НЕ привязывает её к клиенту, поэтому бот
    запускался бы, но не реагировал на команды. `client.on` сразу
    регистрирует обработчик.
    """
    pattern = re.compile(rf"^{re.escape(PREFIX)}{name}(?:\s+(.*))?$", re.DOTALL)
    return client.on(events.NewMessage(outgoing=True, pattern=pattern))


@cmd("help")
async def help_handler(event):
    p = PREFIX
    text = (
        "*NFT Gift Upgrader — команды:*\n"
        f"`{p}gifts` — каталог подарков, которые можно улучшить\n"
        f"`{p}mygifts` — ваши подарки (с номерами для апгрейда)\n"
        f"`{p}upgraded <Название|slug>` — сколько уже улучшено (перебор t.me/nft)\n"
        f"`{p}upgrade <номер>` — улучшить ваш подарок №<номер> из {p}mygifts\n"
        f"`{p}upgrade <номер> confirm` — подтвердить и выполнить апгрейд\n"
        f"`{p}help` — эта подсказка"
    )
    await event.edit(text)


@cmd("gifts")
async def gifts_handler(event):
    await event.edit("⏳ Загружаю каталог подарков…")
    try:
        result = await client(functions.payments.GetStarGiftsRequest(hash=0))
    except Exception as e:  # noqa: BLE001
        await event.edit(f"❌ Не удалось получить подарки: `{e}`")
        return

    gifts = getattr(result, "gifts", []) or []
    upgradable = [g for g in gifts if getattr(g, "can_upgrade", False)]
    if not upgradable:
        await event.edit("Подарков с возможностью апгрейда не найдено.")
        return

    chunks = [fmt_gift_catalog(g) for g in upgradable]
    header = f"*Подарки с апгрейдом ({len(upgradable)}):*\n\n"
    await event.edit(header + "\n\n".join(chunks))


@cmd("mygifts")
async def mygifts_handler(event):
    await event.edit("⏳ Загружаю ваши подарки…")
    try:
        result = await client(
            functions.payments.GetSavedStarGiftsRequest(
                peer=types.InputPeerSelf(),
                offset="",
                limit=100,
            )
        )
    except Exception as e:  # noqa: BLE001
        await event.edit(f"❌ Не удалось получить ваши подарки: `{e}`")
        return

    saved = getattr(result, "gifts", []) or []
    if not saved:
        await event.edit("У вас нет сохранённых подарков.")
        return

    lines = ["*Ваши подарки:*"]
    for idx, sg in enumerate(saved, start=1):
        gift = getattr(sg, "gift", None)
        title = getattr(gift, "title", None) or f"Gift #{getattr(gift, 'id', '?')}"
        can_up = getattr(sg, "can_upgrade", False) or getattr(gift, "can_upgrade", False)
        up_stars = getattr(sg, "upgrade_stars", None) or getattr(gift, "upgrade_stars", None)
        msg_id = getattr(sg, "msg_id", None)
        mark = "🔼" if can_up else "  "
        suffix = f" (апгрейд {up_stars}⭐)" if (can_up and up_stars) else ""
        unique = isinstance(gift, types.StarGiftUnique) if gift else False
        kind = " — уже улучшен" if unique else ""
        lines.append(f"{idx}. {mark} *{title}*{suffix}{kind}  [msg_id `{msg_id}`]")
    lines.append(
        f"\nУлучшить: `{PREFIX}upgrade <номер>` (затем `confirm` для выполнения)."
    )
    await event.edit("\n".join(lines))


@cmd("upgraded")
async def upgraded_handler(event):
    arg = (event.pattern_match.group(1) or "").strip()
    if not arg:
        await event.edit(f"Использование: `{PREFIX}upgraded <Название или slug>`")
        return

    # Если передали название с пробелами — превращаем в slug; иначе берём как есть.
    slug = slugify_title(arg) if re.search(r"[^A-Za-z0-9]", arg) else arg
    await event.edit(f"⏳ Считаю улучшенные экземпляры для `{slug}`…")
    try:
        n = await count_upgraded(slug)
    except Exception as e:  # noqa: BLE001
        await event.edit(f"❌ Ошибка перебора ссылок: `{e}`")
        return

    if n == 0:
        await event.edit(
            f"Для `{slug}` не найдено ни одного улучшенного экземпляра "
            f"(ссылка {NFT_BASE}/{slug}-1 не существует).\n"
            f"Проверьте написание slug."
        )
        return

    await event.edit(
        f"🎁 *{slug}*\n"
        f"Улучшено экземпляров: *{n}*\n"
        f"Последний: {NFT_BASE}/{slug}-{n}"
    )


@cmd("upgrade")
async def upgrade_handler(event):
    arg = (event.pattern_match.group(1) or "").strip()
    parts = arg.split()
    if not parts or not parts[0].isdigit():
        await event.edit(f"Использование: `{PREFIX}upgrade <номер из {PREFIX}mygifts> [confirm]`")
        return

    number = int(parts[0])
    do_confirm = len(parts) > 1 and parts[1].lower() == "confirm"

    try:
        result = await client(
            functions.payments.GetSavedStarGiftsRequest(
                peer=types.InputPeerSelf(),
                offset="",
                limit=100,
            )
        )
    except Exception as e:  # noqa: BLE001
        await event.edit(f"❌ Не удалось получить ваши подарки: `{e}`")
        return

    saved = getattr(result, "gifts", []) or []
    if number < 1 or number > len(saved):
        await event.edit(f"Нет подарка №{number}. Доступно: 1..{len(saved)} (см. `{PREFIX}mygifts`).")
        return

    sg = saved[number - 1]
    gift = getattr(sg, "gift", None)
    title = getattr(gift, "title", None) or f"Gift #{getattr(gift, 'id', '?')}"
    msg_id = getattr(sg, "msg_id", None)
    can_up = getattr(sg, "can_upgrade", False) or getattr(gift, "can_upgrade", False)
    up_stars = getattr(sg, "upgrade_stars", None) or getattr(gift, "upgrade_stars", None)

    if isinstance(gift, types.StarGiftUnique):
        await event.edit(f"Подарок №{number} «{title}» уже улучшен.")
        return
    if not can_up:
        await event.edit(f"Подарок №{number} «{title}» нельзя улучшить.")
        return
    if msg_id is None:
        await event.edit(
            f"Не могу определить msg_id для «{title}» — апгрейд поддержан только "
            f"для подарков, полученных в личных сообщениях."
        )
        return

    if not do_confirm:
        cost = f"{up_stars}⭐" if up_stars else "неизвестно"
        await event.edit(
            f"⚠️ Подтвердите апгрейд.\n"
            f"Подарок №{number}: *{title}*\n"
            f"Стоимость: {cost}\n"
            f"Это действие тратит звёзды и необратимо.\n\n"
            f"Выполнить: `{PREFIX}upgrade {number} confirm`"
        )
        return

    await event.edit(f"⏳ Улучшаю «{title}»…")
    try:
        await client(
            functions.payments.UpgradeStarGiftRequest(
                stargift=types.InputSavedStarGiftUser(msg_id=msg_id),
                keep_original_details=True,
            )
        )
    except Exception as e:  # noqa: BLE001
        await event.edit(f"❌ Не удалось улучшить «{title}»: `{e}`")
        return

    await event.edit(f"✅ Подарок «{title}» успешно улучшен!")


# --------------------------------------------------------------------------- #
# Точка входа
# --------------------------------------------------------------------------- #
def main():
    if not API_ID or not API_HASH:
        print(
            "Не заданы TG_API_ID / TG_API_HASH.\n"
            "Получите их на https://my.telegram.org → API development tools.",
            file=sys.stderr,
        )
        sys.exit(1)

    client.start()
    me = client.loop.run_until_complete(client.get_me())
    uname = getattr(me, "username", None) or getattr(me, "first_name", "?")
    handlers = client.list_event_handlers()
    print(f"Userbot запущен как @{uname}. Команды с префиксом «{PREFIX}». Ctrl+C для выхода.")
    print(f"Зарегистрировано обработчиков команд: {len(handlers)}.")
    print(f"Проверка: отправьте себе (в «Избранное») сообщение «{PREFIX}help».")
    client.run_until_disconnected()


if __name__ == "__main__":
    main()
