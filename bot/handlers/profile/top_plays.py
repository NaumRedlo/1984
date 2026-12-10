import secrets
from typing import Optional

from aiogram import Router, types
from aiogram.types import (
    BufferedInputFile, InputMediaPhoto,
    InlineKeyboardButton, InlineKeyboardMarkup,
)

from sqlalchemy import select

from db.database import get_db_session
from db.models.best_score import UserBestScore
from services.image import card_renderer
from services.image.render.top_plays import ROWS_PER_PAGE, build_top_plays_card_data
from utils.best_scores import build_top_plays_list
from utils.i18n import t
from utils.language import get_language
from utils.logger import get_logger
from utils.osu.helpers import reported_full_combo
from utils.osu.resolve_user import get_reply_target_user, get_registered_user, resolve_osu_query_status
from utils.osu import star_rating
from utils.formatting.text import escape_html
from services.refresh import refresh_user, needs_top_plays_refresh
from bot.filters import TextTriggerFilter, TriggerArgs
from bot.handlers.common.auth import require_registered_user
from bot.utils.safe_edit import safe_edit_media
from utils.ttl_cache import TTLCache

from utils.osu import rulesets

router = Router(name="top_plays")
logger = get_logger("handlers.top_plays")

_NAV_CACHE = TTLCache(maxsize=1000, ttl=15 * 60)

def _store_nav(uid: int, payload: dict) -> str:
    nav_id = secrets.token_hex(6)
    payload["nav_id"] = nav_id
    _NAV_CACHE[(uid, nav_id)] = payload
    return nav_id

def _get_nav(uid: int, nav_id: str) -> Optional[dict]:
    return _NAV_CACHE.get((uid, nav_id))

def _tg_handle(from_user) -> Optional[str]:
    username = getattr(from_user, "username", None) if from_user else None
    return f"@{username}" if username else None

def _tp_keyboard(uid: int, page: int, total_pages: int, *, show_back: bool,
                  subject_tg_id: Optional[int] = None, lang: str = "en", nav_id: str = "",
                  ruleset: Optional[int] = None) -> InlineKeyboardMarkup:
    rows = []
    if total_pages > 1:
        rows.append([
            InlineKeyboardButton(text="◀", callback_data=f"tpp|p|{uid}|{page - 1}|{nav_id}")
            if page > 0 else InlineKeyboardButton(text="◀", callback_data="tpp|x"),
            InlineKeyboardButton(text=t("tpp.kb.page", lang, page=page + 1, total=total_pages), callback_data="tpp|x"),
            InlineKeyboardButton(text="▶", callback_data=f"tpp|p|{uid}|{page + 1}|{nav_id}")
            if page < total_pages - 1 else InlineKeyboardButton(text="▶", callback_data="tpp|x"),
        ])
    if show_back:
        rows.append([InlineKeyboardButton(text=t("tpp.kb.back_to_profile", lang),
                                          callback_data=f"tpp|back|{uid}|{subject_tg_id}|{ruleset or 0}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

async def _fetch_best_scores(session, player_id):
    if player_id is None:
        return []
    stmt = select(UserBestScore).where(UserBestScore.player_id == player_id)
    result = await session.execute(stmt)
    return result.scalars().all()

def _flatten_raw_score(raw: dict) -> dict:
    beatmapset = raw.get("beatmapset") or {}
    beatmap = raw.get("beatmap") or {}
    mods_list = raw.get("mods") or []
    mods_str = ",".join(m if isinstance(m, str) else m.get("acronym", "") for m in mods_list)
    acc = raw.get("accuracy")
    return {
        "score_id": raw.get("id"),
        "beatmap_id": beatmap.get("id", 0),
        "beatmapset_id": beatmapset.get("id"),
        "artist": beatmapset.get("artist", ""),
        "title": beatmapset.get("title", ""),
        "version": beatmap.get("version", ""),
        "creator": beatmapset.get("creator", ""),
        "mods": mods_str,
        "star_rating": beatmap.get("difficulty_rating") or 0.0,
        "accuracy": round(acc * 100, 2) if acc is not None else 0.0,
        "max_combo": raw.get("max_combo", 0),
        "rank": raw.get("rank", "F"),
        "is_fc": reported_full_combo(raw),
        "pp": raw.get("pp") or 0.0,
        "is_legacy": bool(raw.get("legacy_score_id")),
        "previous_pp": None,
        "pp_changed_at": None,
    }

async def _build_payload(session, user, osu_api_client, tg_handle: Optional[str], *,
                          public_lookup: bool = False, viewer_tg_id: Optional[int] = None,
                          ruleset: Optional[int] = None) -> dict:
    other_mode = ruleset in (1, 2, 3) and osu_api_client is not None
    if other_mode:
        osu_id = user["id"] if public_lookup else user.osu_user_id
        mode = rulesets.RULESETS[ruleset]
        raw_scores = await osu_api_client.get_user_best_scores(osu_id, limit=100, mode=mode)
        built = build_top_plays_list([_flatten_raw_score(r) for r in raw_scores])
        stats = await osu_api_client.get_user_data(osu_id, mode=mode) or {}
        username = stats.get("username") or (user.get("username", "???") if public_lookup else user.osu_username)
        country = stats.get("country_code") or (None if public_lookup else user.country)
        avatar_url = stats.get("avatar_url") or (user.get("avatar_url") if public_lookup else user.avatar_url)
        cover_url = stats.get("cover_url") or (user.get("cover_url") if public_lookup else user.cover_url)
        global_rank = stats.get("global_rank")
        player_pp = stats.get("pp")
        accuracy = stats.get("accuracy")
    elif public_lookup:
        raw_scores = await osu_api_client.get_user_best_scores(user["id"], limit=100) if osu_api_client else []
        built = build_top_plays_list([_flatten_raw_score(r) for r in raw_scores])
        username = user.get("username", "???")
        country_field = user.get("country")
        country = country_field.get("code") if isinstance(country_field, dict) else country_field
        avatar_url = user.get("avatar_url")

        cover_url = user.get("cover_url")
        global_rank = user.get("global_rank")
        player_pp = user.get("pp")
        accuracy = user.get("accuracy")
    else:
        scores = await _fetch_best_scores(session, user.player_id)
        built = build_top_plays_list(scores)
        username = user.osu_username
        country = user.country
        avatar_url = user.avatar_url
        cover_url = user.cover_url
        global_rank = user.global_rank
        player_pp = user.player_pp
        accuracy = user.accuracy
    card_lang = (await get_language(viewer_tg_id)).lower() if viewer_tg_id else "en"
    return {
        "built": built,
        "username": username,
        "handle": tg_handle,
        "country": country,
        "avatar_url": avatar_url,
        "cover_url": cover_url,
        "global_rank": global_rank,
        "player_pp": player_pp,
        "accuracy": accuracy,
        "lang": card_lang,
        "has_back": False,
        "ruleset": ruleset if other_mode else None,

        "client": osu_api_client,
    }

async def _render(message, uid: int, page: int, payload: dict, *, edit: bool) -> None:

    built = payload.get("built") or []

    total_pages = max(1, (len(built) + ROWS_PER_PAGE - 1) // ROWS_PER_PAGE)
    shown = max(0, min(page, total_pages - 1))
    page_rows = built[shown * ROWS_PER_PAGE:(shown + 1) * ROWS_PER_PAGE]
    await star_rating.fill(payload.get("client"), page_rows, ruleset=payload.get("ruleset") or 0)

    data = build_top_plays_card_data(
        payload["username"], payload["handle"], payload["country"],
        payload["built"], page=page, avatar_url=payload["avatar_url"], lang=payload["lang"],
        cover_url=payload.get("cover_url"), global_rank=payload.get("global_rank"),
        player_pp=payload.get("player_pp"), accuracy=payload.get("accuracy"),
    )
    data["ruleset"] = payload.get("ruleset")
    payload["cur_page"] = data["page"]
    payload["cur_total_pages"] = data["total_pages"]
    from services.render_farm.billing import card_palette
    data["palette"] = await card_palette(name=payload["username"])
    buf = await card_renderer.generate_top_plays_card_async(data)
    kb = _tp_keyboard(uid, data["page"], data["total_pages"], show_back=payload.get("has_back", False),
                       subject_tg_id=payload.get("subject_tg_id"), lang=payload.get("lang", "en"), nav_id=payload["nav_id"],
                       ruleset=payload.get("ruleset"))
    file = BufferedInputFile(buf.getvalue(), filename="top_plays.png")
    try:
        if edit:
            await safe_edit_media(message, media=InputMediaPhoto(media=file), reply_markup=kb)
        else:
            await message.answer_photo(photo=file, reply_markup=kb)
    except Exception as e:
        logger.debug(f"top plays render send failed: {e}")

@router.message(TextTriggerFilter("tpp"))
async def show_top_plays(message: types.Message, osu_api_client=None, trigger_args: TriggerArgs = None, tenant_chat_id=None):
    tg_id = message.from_user.id
    lang = (await get_language(tg_id)).lower()
    ruleset, query = await rulesets.chosen((trigger_args.args or "") if trigger_args else "", tg_id)
    async with get_db_session() as session:
        try:
            public_lookup = False
            tg_handle = None
            if not query:
                reply_user = await get_reply_target_user(session, message, chat_id=tenant_chat_id)
                if reply_user and reply_user.osu_user_id:
                    user = reply_user
                    if message.reply_to_message:
                        tg_handle = _tg_handle(message.reply_to_message.from_user)
                else:
                    user = await require_registered_user(session, message=message, tenant_chat_id=tenant_chat_id)
                    if not user:
                        return
                    tg_handle = _tg_handle(message.from_user)
                    if osu_api_client and getattr(user, "telegram_id", None) == tg_id \
                            and needs_top_plays_refresh(user.last_api_update):
                        wait = await message.answer(t("pf.refreshing", lang))
                        ok = await refresh_user(user, session, osu_api_client, mode="full")
                        if ok:
                            await session.commit()
                            await session.refresh(user)
                            await wait.delete()
                        else:
                            await wait.edit_text(t("tpp.refreshing_cached_fallback", lang))
            else:
                if not osu_api_client:
                    await message.answer(t("common.api_not_ready", lang))
                    return
                reg_user, user_data, status = await resolve_osu_query_status(session, osu_api_client, query, tenant_chat_id)
                if status == "not_found" or not user_data:
                    await message.answer(
                        t("pf.user_not_found", lang, name=escape_html(query)),
                        parse_mode="HTML")
                    return
                if status == "unregistered":
                    user = user_data
                    public_lookup = True
                else:
                    user = reg_user

            payload = await _build_payload(session, user, osu_api_client, tg_handle, public_lookup=public_lookup, viewer_tg_id=tg_id, ruleset=ruleset)
            _store_nav(tg_id, payload)
            await _render(message, tg_id, 0, payload, edit=False)
        except Exception as e:
            logger.error(f"Error in /tpp for {tg_id}: {e}", exc_info=True)
            await message.answer(t("tpp.load_error", lang))

@router.callback_query(lambda c: c.data and c.data.startswith("tpp|p|"))
async def on_tpp_page(callback: types.CallbackQuery) -> None:
    parts = callback.data.split("|")
    if len(parts) not in (4, 5):
        await callback.answer()
        return
    _, _, uid_str, page_str = parts[:4]
    nav_id = parts[4] if len(parts) == 5 else ""
    try:
        uid = int(uid_str)
        page = int(page_str)
    except ValueError:
        await callback.answer()
        return
    if callback.from_user.id != uid:
        lang = (await get_language(callback.from_user.id)).lower()
        await callback.answer(t("tpp.not_your_plays", lang), show_alert=True)
        return
    payload = _get_nav(uid, nav_id)
    if not payload:
        lang = (await get_language(callback.from_user.id)).lower()
        await callback.answer(t("tpp.stale", lang), show_alert=True)
        return
    await callback.answer()
    await _render(callback.message, uid, page, payload, edit=True)

@router.callback_query(lambda c: c.data == "tpp|x")
async def on_tpp_noop(callback: types.CallbackQuery) -> None:
    await callback.answer()

@router.callback_query(lambda c: c.data and c.data.startswith("tpp|open|"))
async def on_tpp_open(callback: types.CallbackQuery, osu_api_client=None, tenant_chat_id=None) -> None:
    parts = callback.data.split("|")
    if len(parts) not in (4, 5):
        await callback.answer()
        return
    _, _, viewer_str, subject_str = parts[:4]
    try:
        viewer_tg_id = int(viewer_str)
        subject_tg_id = int(subject_str)
        ruleset = int(parts[4]) if len(parts) == 5 else 0
    except ValueError:
        await callback.answer()
        return
    lang = (await get_language(callback.from_user.id)).lower()
    if callback.from_user.id != viewer_tg_id:
        await callback.answer(t("tpp.not_your_profile", lang), show_alert=True)
        return
    await callback.answer()
    async with get_db_session() as session:
        user = await get_registered_user(session, subject_tg_id, tenant_chat_id)
        if not user:
            await callback.answer(t("tpp.profile_not_found", lang), show_alert=True)
            return

        tg_handle = _tg_handle(callback.from_user) if viewer_tg_id == subject_tg_id else None
        payload = await _build_payload(session, user, osu_api_client if ruleset in (1, 2, 3) else None, tg_handle,
                                       viewer_tg_id=viewer_tg_id, ruleset=ruleset)
    payload["has_back"] = True
    payload["subject_tg_id"] = subject_tg_id
    _store_nav(viewer_tg_id, payload)
    await _render(callback.message, viewer_tg_id, 0, payload, edit=True)

@router.callback_query(lambda c: c.data and c.data.startswith("tpp|back|"))
async def on_tpp_back(callback: types.CallbackQuery, osu_api_client=None, tenant_chat_id=None) -> None:
    parts = callback.data.split("|")
    if len(parts) not in (4, 5):
        await callback.answer()
        return
    _, _, viewer_str, subject_str = parts[:4]
    try:
        viewer_tg_id = int(viewer_str)
        subject_tg_id = int(subject_str)
        ruleset = int(parts[4]) if len(parts) == 5 else 0
    except ValueError:
        await callback.answer()
        return
    lang = (await get_language(callback.from_user.id)).lower()
    if callback.from_user.id != viewer_tg_id:
        await callback.answer(t("tpp.not_your_profile", lang), show_alert=True)
        return
    await callback.answer()

    from bot.handlers.profile.handlers import _build_page_data, _pf_keyboard
    async with get_db_session() as session:
        user = await get_registered_user(session, subject_tg_id, tenant_chat_id)
        if not user:
            await callback.answer(t("tpp.profile_not_found", lang), show_alert=True)
            return

        tg_handle = _tg_handle(callback.from_user) if viewer_tg_id == subject_tg_id else None
        data = await _build_page_data(user, osu_api_client, session, tg_handle=tg_handle, viewer_tg_id=viewer_tg_id,
                                      ruleset=ruleset if ruleset in (1, 2, 3) else None)
    buf = await card_renderer.generate_profile_dashboard_async(data)
    photo = BufferedInputFile(buf.read(), filename="profile.png")
    kb = _pf_keyboard(data.get("osu_id"), subject_tg_id, viewer_tg_id, lang, data.get("ruleset"))
    try:
        await safe_edit_media(callback.message, media=InputMediaPhoto(media=photo), reply_markup=kb)
    except Exception as e:
        logger.debug(f"back-to-profile render send failed: {e}")

__all__ = ["router"]
