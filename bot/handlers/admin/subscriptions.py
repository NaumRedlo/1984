from __future__ import annotations

import shlex

from aiogram import Router, types
from sqlalchemy import func, select

from bot.filters import TextTriggerFilter, TriggerArgs
from db.database import get_db_session
from db.models.player import Player
from db.models.user import User
from services.lava_top import LavaError
from services.render_farm import billing, subscriptions
from utils.admin_check import AdminFilter
from utils.formatting.text import escape_html

router = Router(name="admin_subscriptions")
router.message.filter(AdminFilter())
router.callback_query.filter(AdminFilter())

_TIER_ALIASES: dict[str, int] = {
    "1": 0, "сторонник": 0, "supporter": 0,
    "2": 1, "делегат": 1, "delegate": 1,
    "3": 2, "комиссар": 2, "commissar": 2,
    "4": 3, "советник": 3, "counselor": 3, "councilor": 3, "advisor": 3,
    "5": 4, "член президиума": 4, "президиум": 4, "presidium": 4, "presidium member": 4,
}


def parse_tier(raw: str) -> int | None:
    clean = (raw or "").strip().lower()
    return _TIER_ALIASES.get(clean)


def parse_days(raw: str | None) -> tuple[bool, int | None]:
    """Return (ok, days_or_none_for_lifetime)."""
    if raw is None or not raw.strip():
        return True, 30
    clean = raw.strip().lower()
    if clean in ("forever", "lifetime", "perm", "permanent", "навсегда", "бессрочно", "0"):
        return True, None
    unit = 1
    if clean.endswith(("d", "д")):
        clean = clean[:-1]
    elif clean.endswith(("m", "м")):
        clean = clean[:-1]
        unit = 30
    elif clean.endswith(("y", "г")):
        clean = clean[:-1]
        unit = 365
    if not clean.isdigit():
        return False, None
    days = int(clean) * unit
    if days <= 0 or days > 36500:
        return False, None
    return True, days


async def resolve_player(target: str) -> Player | None:
    raw = (target or "").strip()
    if not raw:
        return None
    async with get_db_session() as session:
        if raw.lstrip("-").isdigit():
            num = int(raw)
            player = await session.get(Player, num)
            if player is not None:
                return player
            player = (await session.execute(
                select(Player).where(Player.osu_user_id == num).order_by(Player.id)
            )).scalars().first()
            if player is not None:
                return player
            player = (await session.execute(
                select(Player).where(Player.telegram_id == num).order_by(Player.id)
            )).scalars().first()
            if player is not None:
                return player
            user = (await session.execute(
                select(User).where((User.id == num) | (User.telegram_id == num)).order_by(User.id.desc())
            )).scalars().first()
            if user is not None:
                if getattr(user, "player_id", None):
                    found = await session.get(Player, int(user.player_id))
                    if found is not None:
                        return found
                if user.osu_user_id:
                    return (await session.execute(
                        select(Player).where(Player.osu_user_id == int(user.osu_user_id)).order_by(Player.id)
                    )).scalars().first()
            return None

        clean = raw.lstrip("@")
        player = (await session.execute(
            select(Player).where(func.lower(Player.osu_username) == clean.lower()).order_by(Player.id)
        )).scalars().first()
        if player is not None:
            return player
        player = (await session.execute(
            select(Player).where(func.lower(Player.telegram_username) == clean.lower()).order_by(Player.id)
        )).scalars().first()
        if player is not None:
            return player
        user = (await session.execute(
            select(User).where(func.lower(User.osu_username) == clean.lower()).order_by(User.id.desc())
        )).scalars().first()
        if user is not None and user.osu_user_id:
            return (await session.execute(
                select(Player).where(Player.osu_user_id == int(user.osu_user_id)).order_by(Player.id)
            )).scalars().first()
        return None


async def _catalogue_prices():
    try:
        return await billing.shared_catalogue().prices()
    except LavaError:
        return ()


def _split_args(raw: str) -> list[str]:
    try:
        return shlex.split(raw)
    except ValueError:
        return raw.split()


@router.message(TextTriggerFilter("givesub", "grantsub", "выдатьподписку"))
async def cmd_give_sub(message: types.Message, trigger_args: TriggerArgs):
    parts = _split_args((trigger_args.args or "").strip())
    if len(parts) < 2:
        tiers = "\n".join(f"  <code>{idx + 1}</code> — {name}" for _, name, idx in subscriptions.CANONICAL_TIERS)
        await message.answer(
            "Использование: <code>givesub &lt;ник / osu_id / tg_id&gt; &lt;1–5 или тариф&gt; [дней | навсегда]</code>\n"
            f"Уровни:\n{tiers}\n"
            "Примеры:\n"
            "• <code>givesub NaumRedlo 3 30</code> (30 дней)\n"
            "• <code>givesub kotofey советник 3m</code> (90 дней)\n"
            "• <code>givesub 17397924 5 навсегда</code>",
            parse_mode="HTML",
        )
        return

    target = parts[0]
    days_raw: str | None = None
    tier_raw = parts[1]
    if len(parts) >= 3:
        # Support multi-word tier names like "Член Президиума 30"
        combined = " ".join(parts[1:3])
        if parse_tier(combined) is not None:
            tier_raw = combined
            days_raw = parts[3] if len(parts) >= 4 else None
        else:
            days_raw = parts[2]

    rank = parse_tier(tier_raw)
    if rank is None:
        await message.answer(f"Неизвестный уровень подписки: <code>{escape_html(tier_raw)}</code> (укажи 1–5 или название).", parse_mode="HTML")
        return

    ok, days = parse_days(days_raw)
    if not ok:
        await message.answer(f"Неверный срок: <code>{escape_html(days_raw or '')}</code> (число дней, 3m/1y или «навсегда»).", parse_mode="HTML")
        return

    player = await resolve_player(target)
    if player is None:
        await message.answer(f"Игрок <code>{escape_html(target)}</code> не найден на сервере.", parse_mode="HTML")
        return

    prices = await _catalogue_prices()
    result = await subscriptions.grant(player.id, rank, days, prices=prices)
    sub = result["subscription"]
    badge = result["badge"] or {}
    tier_label = escape_html(sub["plan"]["name"] or subscriptions.CANONICAL_TIERS[rank][1])
    until_str = sub["paid_until"][:10] if sub.get("paid_until") else "бессрочно"
    stage = badge.get("stage", 1)
    served = badge.get("served_days", 0)
    await message.answer(
        f"✅ Подписка выдана игроку <b>{escape_html(player.osu_username or str(player.id))}</b> (player_id <code>{player.id}</code>)\n"
        f"• Тариф: <b>{tier_label}</b> (уровень {rank + 1})\n"
        f"• Действует до: <code>{until_str}</code>\n"
        f"• Ступень значка: <b>{stage}/4</b> (стаж {served} дн.)",
        parse_mode="HTML",
    )


@router.message(TextTriggerFilter("revokesub", "снятьподписку"))
async def cmd_revoke_sub(message: types.Message, trigger_args: TriggerArgs):
    raw = (trigger_args.args or "").strip()
    if not raw:
        await message.answer("Использование: <code>revokesub &lt;ник / osu_id / tg_id&gt;</code>", parse_mode="HTML")
        return
    player = await resolve_player(raw)
    if player is None:
        await message.answer(f"Игрок <code>{escape_html(raw)}</code> не найден на сервере.", parse_mode="HTML")
        return
    count = await subscriptions.revoke(player.id)
    if count == 0:
        await message.answer(
            f"У <b>{escape_html(player.osu_username or str(player.id))}</b> нет активной выданной вручную подписки.",
            parse_mode="HTML",
        )
        return
    await message.answer(
        f"🗑 Снята выданная подписка у <b>{escape_html(player.osu_username or str(player.id))}</b> (записей: {count}).",
        parse_mode="HTML",
    )


@router.message(TextTriggerFilter("subinfo", "подпискаигрока"))
async def cmd_sub_info(message: types.Message, trigger_args: TriggerArgs):
    raw = (trigger_args.args or "").strip()
    if not raw:
        await message.answer("Использование: <code>subinfo &lt;ник / osu_id / tg_id&gt;</code>", parse_mode="HTML")
        return
    player = await resolve_player(raw)
    if player is None:
        await message.answer(f"Игрок <code>{escape_html(raw)}</code> не найден на сервере.", parse_mode="HTML")
        return
    prices = await _catalogue_prices()
    info = await subscriptions.summary(player.id, prices=prices)
    is_creator = player.osu_user_id in billing.CREATORS
    active = info["active"]
    lines = [f"💎 <b>{escape_html(player.osu_username or str(player.id))}</b> (player_id <code>{player.id}</code>)"]
    if is_creator:
        lines.append("• Статус: <b>Создатель</b> (полные привилегии, ступень 4/4)")
    elif active is not None:
        until_str = active["paid_until"][:10] if active.get("paid_until") else "бессрочно"
        kind = "выдана вручную" if info["manual"] else "оплачена"
        lines.append(f"• Тариф: <b>{escape_html(active['plan']['name'] or active['plan']['title'])}</b> ({kind})")
        lines.append(f"• Состояние: <code>{active['state']}</code> · до <code>{until_str}</code>")
    else:
        lines.append("• Активной подписки нет")
    if not is_creator:
        next_days = info["next_stage_days"]
        tail = f" · до следующей ступени: {next_days} дн." if next_days is not None else " · максимальная ступень"
        lines.append(f"• Ступень: <b>{info['stage']}/4</b> · стаж: <code>{info['served_days']} дн.</code>{tail}")
    await message.answer("\n".join(lines), parse_mode="HTML")
