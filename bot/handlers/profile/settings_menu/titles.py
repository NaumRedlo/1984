from aiogram import Router, F, types
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select

from db.database import get_db_session
from db.models.title_progress import UserTitleProgress
from utils.i18n import t
from utils.formatting.text import escape_html
from utils.osu.resolve_user import get_registered_user
from utils.titles import TITLE_REGISTRY
from bot.handlers.dm_tenant import ensure_dm_tenant
from bot.handlers.profile.settings_menu.common import _nav_row

router = Router(name="settings_titles")

_TITLES_PER_PAGE = 5

async def _unlocked_title_codes(session, player_id) -> set:
    if player_id is None:
        return set()
    rows = await session.execute(
        select(UserTitleProgress.title_code).where(
            UserTitleProgress.player_id == player_id,
            UserTitleProgress.unlocked.is_(True),
        )
    )
    return {r[0] for r in rows.all()}

async def _title_view(tg_id: int, tenant_chat_id, page: int = 0, lang: str = "en"):
    from services.render_farm.billing import badge_for, tier_name
    from services.render_farm.videos import player_of
    async with get_db_session() as session:
        user = await get_registered_user(session, tg_id, tenant_chat_id)
        if not user:
            return None, None
        active = user.active_title_code
        codes = await _unlocked_title_codes(session, user.player_id)
        player = await player_of(session, tg_id)

    badge, _ = await badge_for(player)
    sub_items = []
    if badge:
        for entry in badge.get("owned") or []:
            offer = entry.get("offer")
            name = (entry.get("name") or "").strip()
            if offer and name:
                sub_items.append(("sub", offer, tier_name(name, lang)))

    ach_items = [("ach", c, TITLE_REGISTRY[c].name_for(lang)) for c in TITLE_REGISTRY if c in codes]
    items = sub_items + ach_items

    active_kind = None
    active_key = None
    active_name = None
    if badge and badge.get("show_title") and isinstance(badge.get("title"), dict) and (badge["title"].get("name") or "").strip():
        active_kind = "sub"
        active_key = badge["title"].get("offer")
        active_name = tier_name(badge["title"]["name"], lang)
    elif active:
        active_kind = "ach"
        active_key = active
        td = TITLE_REGISTRY.get(active)
        active_name = td.name_for(lang) if td else active

    text = t("sts.title.header", lang, name=escape_html(active_name) if active_name else t("sts.title.none", lang))
    rows = []
    if not items:
        page = 0
        text += t("sts.title.no_unlocked", lang)
    else:
        total_pages = (len(items) + _TITLES_PER_PAGE - 1) // _TITLES_PER_PAGE
        page = max(0, min(page, total_pages - 1))
        text += t("sts.title.pick", lang)
        if total_pages > 1:
            text += t("sts.page_suffix", lang, page=page + 1, total=total_pages)
        start = page * _TITLES_PER_PAGE
        for kind, key, label in items[start:start + _TITLES_PER_PAGE]:
            is_active = (kind == active_kind and key == active_key)
            if kind == "sub":
                mark = "★ " if is_active else "💎 "
                cb = f"st:tt:sub:{page}:{key}"
            else:
                mark = "★ " if is_active else ""
                cb = f"st:tt:set:{page}:{key}"
            rows.append([InlineKeyboardButton(text=f"{mark}{label}", callback_data=cb)])
        if total_pages > 1:
            nav = []
            if page > 0:
                nav.append(InlineKeyboardButton(text="‹", callback_data=f"st:tt:pg:{page - 1}"))
            nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="st:tt:nop"))
            if page < total_pages - 1:
                nav.append(InlineKeyboardButton(text="›", callback_data=f"st:tt:pg:{page + 1}"))
            rows.append(nav)
    if active_kind is not None:
        rows.append([InlineKeyboardButton(text=t("sts.kb.clear_title", lang), callback_data=f"st:tt:off:{page}")])
    rows.append(_nav_row(lang))
    return text, InlineKeyboardMarkup(inline_keyboard=rows)

async def _show_title_page(callback: types.CallbackQuery, tenant_chat_id, page: int, lang: str = "en"):
    text, kb = await _title_view(callback.from_user.id, tenant_chat_id, page, lang)
    if text is None:
        await callback.answer(t("sts.not_registered", lang), show_alert=True)
        return False
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass
    return True

@router.callback_query(F.data == "st:tt")
async def cb_title(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    if not await ensure_dm_tenant(callback, tenant_chat_id):
        return
    await _show_title_page(callback, tenant_chat_id, 0, lang)
    await callback.answer()

@router.callback_query(F.data == "st:tt:nop")
async def cb_title_nop(callback: types.CallbackQuery, tenant_chat_id=None):
    await callback.answer()

@router.callback_query(F.data.startswith("st:tt:pg:"))
async def cb_title_page(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    if not await ensure_dm_tenant(callback, tenant_chat_id):
        return
    try:
        page = int(callback.data.split(":", 3)[3])
    except (ValueError, IndexError):
        page = 0
    await _show_title_page(callback, tenant_chat_id, page, lang)
    await callback.answer()

async def _set_active_title(callback: types.CallbackQuery, tenant_chat_id, code, page: int, lang: str = "en"):
    from services.render_farm.community import WORN, wear_profile_title
    from services.render_farm.videos import player_of

    async with get_db_session() as session:
        user = await get_registered_user(session, callback.from_user.id, tenant_chat_id)
        if not user:
            await callback.answer(t("sts.not_registered", lang), show_alert=True)
            return
        player = await player_of(session, callback.from_user.id)
        if await wear_profile_title(session, user, code, billing_player=player) != WORN:
            await callback.answer(t("sts.title.not_unlocked", lang), show_alert=True)
            return
    await _show_title_page(callback, tenant_chat_id, page, lang)
    if code is None:
        await callback.answer(t("st.cleared", lang))
    else:
        td = TITLE_REGISTRY.get(code)
        await callback.answer(t("sts.title.set_alert", lang, name=td.name_for(lang) if td else code))


@router.callback_query(F.data.startswith("st:tt:sub:"))
async def cb_title_sub(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    if not await ensure_dm_tenant(callback, tenant_chat_id):
        return
    parts = callback.data.split(":", 4)
    if len(parts) != 5:
        await callback.answer()
        return
    try:
        page = int(parts[3])
    except ValueError:
        page = 0
    offer = parts[4]
    from services.render_farm import billing, subscriptions
    from services.render_farm.videos import player_of

    async with get_db_session() as session:
        user = await get_registered_user(session, callback.from_user.id, tenant_chat_id)
        if not user:
            await callback.answer(t("sts.not_registered", lang), show_alert=True)
            return
        player = await player_of(session, callback.from_user.id)
    if player is None:
        await callback.answer(t("sts.title.not_unlocked", lang), show_alert=True)
        return
    try:
        worn = await subscriptions.wear(
            player.id, None, True, offer, await billing._prices(),
            creator=player.osu_user_id in billing.CREATORS, creator_mark=billing.CREATOR_MARK,
        )
    except subscriptions.Refused:
        await callback.answer(t("sts.title.not_unlocked", lang), show_alert=True)
        return
    await _show_title_page(callback, tenant_chat_id, page, lang)
    label = billing.tier_name((worn.get("title") or {}).get("name", ""), lang)
    await callback.answer(t("sts.title.set_alert", lang, name=label or offer))

@router.callback_query(F.data.startswith("st:tt:set:"))
async def cb_title_set(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    if not await ensure_dm_tenant(callback, tenant_chat_id):
        return
    parts = callback.data.split(":", 4)
    if len(parts) != 5:
        await callback.answer()
        return
    try:
        page = int(parts[3])
    except ValueError:
        page = 0
    await _set_active_title(callback, tenant_chat_id, parts[4], page, lang)

@router.callback_query(F.data.startswith("st:tt:off:"))
async def cb_title_off(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    if not await ensure_dm_tenant(callback, tenant_chat_id):
        return
    try:
        page = int(callback.data.split(":", 3)[3])
    except (ValueError, IndexError):
        page = 0
    await _set_active_title(callback, tenant_chat_id, None, page, lang)
