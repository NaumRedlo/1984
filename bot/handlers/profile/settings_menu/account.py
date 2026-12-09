from aiogram import Router, F, types
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from db.database import get_db_session
from utils.i18n import t
from utils.formatting.text import escape_html
from utils.osu.resolve_user import get_registered_identity_user
from utils.language import get_language, set_language
from utils.osu import rulesets, score_client
from bot.handlers.dm_tenant import ensure_dm_tenant
from bot.handlers.profile.settings_menu.common import _nav_row

router = Router(name="settings_account")

async def _account_view(tg_id: int, lang: str = "en"):
    from services.oauth.token_manager import has_oauth
    from services.render_farm.billing import held_for, tier_name
    async with get_db_session() as session:
        user = await get_registered_identity_user(session, tg_id)
        linked = bool(user and user.osu_user_id)
        name = user.osu_username if user else None
        player_id = getattr(user, "player_id", None) if user else None
        osu_id = user.osu_user_id if user else None
    oauth = await has_oauth(tg_id) if linked else False
    try:
        held = (await held_for(tg_id, player_id, osu_id, owns_osu=oauth))[1] if linked else None
    except Exception as exc:
        from services import incidents

        await incidents.note("billing", "account", f"{type(exc).__name__}: {exc}", telegram_id=tg_id,
                             detail={"player": player_id, "osu": osu_id}, error=exc)
        held = None

    if not linked:
        text = t("sts.acc.not_linked", lang)
        return text, InlineKeyboardMarkup(inline_keyboard=[_nav_row(lang)])

    oauth_status = t("sts.acc.oauth_yes" if oauth else "sts.acc.oauth_no", lang)
    text = t("sts.acc.linked", lang, name=escape_html(name), status=oauth_status)
    if held is None:
        text += t("sts.acc.sub_none", lang)
    else:
        tier = escape_html(tier_name(held["name"], lang) or t("sts.acc.sub_creator", lang))
        text += t("sts.acc.sub" if held["active"] else "sts.acc.sub_ended", lang, name=tier, stage=held["stage"])
    rows = [[InlineKeyboardButton(text=t("sts.kb.ruleset", lang, mode=rulesets.TITLES[await rulesets.preferred(tg_id) or 0]), callback_data="st:acc:mode")]]
    rows.append([InlineKeyboardButton(
        text=t("sts.map_board", lang, client=await score_client.preferred(tg_id)),
        callback_data="st:acc:map_board",
    )])
    if held is not None and held["active"]:
        rows.append([InlineKeyboardButton(text=t("sts.kb.tint_on" if held["tint_cards"] else "sts.kb.tint_off", lang), callback_data="st:acc:tint:tint_cards")])
        rows.append([InlineKeyboardButton(text=t("sts.kb.titles_on" if held["tint_titles"] else "sts.kb.titles_off", lang), callback_data="st:acc:tint:tint_titles")])
    if oauth:
        rows.append([InlineKeyboardButton(text=t("sts.kb.relink", lang), callback_data="st:acc:relink")])
    else:
        rows.append([InlineKeyboardButton(text=t("sts.kb.link", lang), callback_data="st:acc:link")])
    rows.append([InlineKeyboardButton(text=t("sts.kb.unlink", lang), callback_data="st:acc:unlink")])
    rows.append(_nav_row(lang))
    return text, InlineKeyboardMarkup(inline_keyboard=rows)

@router.callback_query(F.data == "st:acc")
async def cb_account(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    if not await ensure_dm_tenant(callback, tenant_chat_id):
        return
    text, kb = await _account_view(callback.from_user.id, lang)
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass
    await callback.answer()

@router.callback_query(F.data.startswith("st:acc:tint:"))
async def cb_account_tint(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    what = callback.data.rsplit(":", 1)[1]
    if what not in ("tint_cards", "tint_titles"):
        await callback.answer()
        return
    from services.render_farm import subscriptions
    from services.render_farm.billing import held_for
    async with get_db_session() as session:
        user = await get_registered_identity_user(session, callback.from_user.id)
        player_id = getattr(user, "player_id", None) if user else None
        osu_id = user.osu_user_id if user else None
    from services.oauth.token_manager import has_oauth
    owns = await has_oauth(callback.from_user.id) if user else False
    player_id, held = await held_for(callback.from_user.id, player_id, osu_id, owns_osu=owns) if user else (None, None)
    if held is None or not held["active"] or not player_id:
        await callback.answer()
        return
    await subscriptions.tint(player_id, what, not held[what])
    text, kb = await _account_view(callback.from_user.id, lang)
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass
    await callback.answer(t("sts.done", lang))

@router.callback_query(F.data == "st:acc:map_board")
@router.callback_query(F.data.startswith("st:acc:map_board:"))
async def cb_map_board(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    if not await ensure_dm_tenant(callback, tenant_chat_id):
        return
    telegram_id = callback.from_user.id
    choice = callback.data.rsplit(":", 1)[1]
    saved = choice in score_client.CLIENTS and await score_client.prefer(telegram_id, choice)
    current = choice if saved else await score_client.preferred(telegram_id)
    rows = [[
        InlineKeyboardButton(
            text=f"✓ {client}" if client == current else client,
            callback_data=f"st:acc:map_board:{client}",
        )
        for client in score_client.CLIENTS
    ], [InlineKeyboardButton(text=t("sts.kb.back", lang), callback_data="st:acc")]]
    from bot.utils.safe_edit import safe_edit_text
    await safe_edit_text(
        callback.message, t("sts.map_board", lang, client=current),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await callback.answer(t("sts.done", lang) if saved else None)


def _ruleset_kb(current: int, lang: str = "en") -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"{'● ' if rid == current else ''}{name}", callback_data=f"st:acc:mode:{rid}")] for rid, name in rulesets.TITLES.items()]
    rows.append([InlineKeyboardButton(text=t("sts.kb.back", lang), callback_data="st:acc")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

@router.callback_query(F.data == "st:acc:mode")
async def cb_account_ruleset(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    if not await ensure_dm_tenant(callback, tenant_chat_id):
        return
    current = await rulesets.preferred(callback.from_user.id) or 0
    try:
        await callback.message.edit_text(t("sts.ruleset.view", lang, mode=rulesets.TITLES[current]), reply_markup=_ruleset_kb(current, lang), parse_mode="HTML")
    except Exception:
        pass
    await callback.answer()

@router.callback_query(F.data.startswith("st:acc:mode:"))
async def cb_account_ruleset_set(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    try:
        ruleset = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer()
        return
    if not await rulesets.prefer(callback.from_user.id, ruleset):
        await callback.answer()
        return
    try:
        await callback.message.edit_text(t("sts.ruleset.view", lang, mode=rulesets.TITLES[ruleset]), reply_markup=_ruleset_kb(ruleset, lang), parse_mode="HTML")
    except Exception:
        pass
    await callback.answer(t("sts.ruleset.set_alert", lang, mode=rulesets.TITLES[ruleset]))

def _language_kb(current: str, lang: str = "en") -> InlineKeyboardMarkup:
    def mark(code):
        return "● " if current == code else ""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{mark('EN')}🇬🇧 English", callback_data="st:lang:set:EN")],
        [InlineKeyboardButton(text=f"{mark('RU')}🇷🇺 Русский", callback_data="st:lang:set:RU")],
        _nav_row(lang),
    ])

@router.callback_query(F.data == "st:lang")
async def cb_language(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    current = await get_language(callback.from_user.id)
    text = t("sts.lang.view", lang, current=current)
    try:
        await callback.message.edit_text(text, reply_markup=_language_kb(current, lang), parse_mode="HTML")
    except Exception:
        pass
    await callback.answer()

@router.callback_query(F.data.startswith("st:lang:set:"))
async def cb_language_set(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    new_card_lang = callback.data.split(":", 3)[3]
    if new_card_lang not in ("EN", "RU"):
        await callback.answer()
        return
    await set_language(callback.from_user.id, new_card_lang)

    ui_lang = new_card_lang.lower()
    try:
        await callback.message.edit_text(
            t("sts.lang.view", ui_lang, current=new_card_lang),
            reply_markup=_language_kb(new_card_lang, ui_lang), parse_mode="HTML",
        )
    except Exception:
        pass
    await callback.answer(t("sts.lang.set_alert", ui_lang, lang=new_card_lang))

async def _send_oauth_link(callback: types.CallbackQuery, relink: bool, lang: str = "en"):
    from services.oauth.links import generate_oauth_url, track_link_message
    tg_id = callback.from_user.id
    if relink:
        from sqlalchemy import delete
        from db.models.oauth_token import OAuthToken
        async with get_db_session() as session:
            await session.execute(delete(OAuthToken).where(OAuthToken.telegram_id == tg_id))
            await session.commit()
    url = await generate_oauth_url(tg_id)
    title = t("sts.acc.relink_title" if relink else "sts.acc.link_title", lang)
    sent = await callback.message.answer(
        t("sts.acc.oauth_prompt", lang, title=title, url=url),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    await track_link_message(tg_id, sent.chat.id, sent.message_id)
    await callback.answer(t("sts.acc.link_sent", lang))

@router.callback_query(F.data == "st:acc:link")
async def cb_account_link(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    await _send_oauth_link(callback, relink=False, lang=lang)

@router.callback_query(F.data == "st:acc:relink")
async def cb_account_relink(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    await _send_oauth_link(callback, relink=True, lang=lang)

@router.callback_query(F.data == "st:acc:unlink")
async def cb_account_unlink(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):

    text = t("sts.acc.unlink_confirm", lang)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t("sts.kb.confirm_unlink", lang), callback_data="st:acc:unlinkyes")],
        [InlineKeyboardButton(text=t("sts.kb.cancel_back", lang), callback_data="st:acc")],
    ])
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass
    await callback.answer()

@router.callback_query(F.data == "st:acc:unlinkyes")
async def cb_account_unlink_confirm(callback: types.CallbackQuery, tenant_chat_id=None, lang: str = "en"):
    from bot.handlers.auth.handlers import perform_unlink
    from utils.osu.resolve_user import get_identity_user
    tg_id = callback.from_user.id
    async with get_db_session() as session:
        user = await get_identity_user(session, tg_id)
        ok, err = await perform_unlink(session, user, tg_id, lang)
    if not ok:
        if err == "not_linked":
            await callback.answer(t("sts.acc.not_linked_alert", lang), show_alert=True)
        else:
            await callback.answer(t("sts.acc.unlink_cooldown", lang, remaining=err), show_alert=True)
        return
    try:
        await callback.message.edit_text(
            t("sts.acc.unlinked", lang),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t("sts.kb.close", lang), callback_data="st:close")],
            ]),
            parse_mode="HTML",
        )
    except Exception:
        pass
    await callback.answer(t("sts.done", lang))
