import html
import re

from aiogram import F, Router, types
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.handlers.profile.settings_menu.common import _nav_row
from services.render_farm import skins
from utils.i18n import t
from utils.ttl_cache import TTLCache

_volume_prompts = TTLCache(maxsize=2000, ttl=300)

router = Router(name="settings_skin")

def _keyboard(names: list[str], current: str, lang: str, telegram_id: int) -> InlineKeyboardMarkup:
    rows = []
    default = t("sts.skin.default", lang)
    rows.append([InlineKeyboardButton(text=("✓ " if not current else "") + default, callback_data="st:skin:-")])
    for at, name in enumerate(names):
        mark = "✓ " if name == current else ""
        rows.append([InlineKeyboardButton(text=f"{mark}{skins.display_name(name, telegram_id)}"[:60], callback_data=f"st:skin:{at}")])
    board = skins.board_for(telegram_id)
    rows.append([
        InlineKeyboardButton(text=("✓ " if board == shown else "") + t(f"sts.board.{shown}", lang), callback_data=f"st:board:{shown}")
        for shown in skins.BOARDS
    ])
    hud = skins.hud_for(telegram_id)
    rows.append([
        InlineKeyboardButton(text=("✓ " if hud[key] else "") + t(f"sts.hud.{key}", lang), callback_data=f"st:hud:{key}")
        for key in skins.HUD_KEYS
    ])
    rows.append([
        InlineKeyboardButton(text=f"{t('sts.volume.' + key, lang)} {value}%", callback_data=f"st:volume:{key}")
        for key, value in skins.volumes_for(telegram_id).items()
    ])
    rows.append(_nav_row(lang))
    return InlineKeyboardMarkup(inline_keyboard=rows)

async def _show(callback: types.CallbackQuery, lang: str) -> None:
    names = skins.available(callback.from_user.id)
    current = await skins.chosen_name(callback.from_user.id) or ""
    if current not in names:
        current = ""
    shown = html.escape(skins.display_name(current, callback.from_user.id)) if current else t("sts.skin.default", lang)
    body = t("sts.skin.home", lang, skin=shown)
    board = skins.board_for(callback.from_user.id)
    if board == "off":
        body += "\n\n" + t("sts.board.about_off", lang)
    else:
        body += "\n\n" + t("sts.board.about", lang, board=t(f"sts.board.{board}", lang))
    hud = skins.hud_for(callback.from_user.id)
    body += "\n" + t(
        "sts.hud.about",
        lang,
        pp=t("sts.hud.on" if hud["pp_counter"] else "sts.hud.off", lang),
        graph=t("sts.hud.on" if hud["strain_graph"] else "sts.hud.off", lang),
    )
    if not names:
        body += "\n\n" + t("sts.skin.none_here", lang)
    try:
        await callback.message.edit_text(body, reply_markup=_keyboard(names, current, lang, callback.from_user.id), parse_mode="HTML")
    except Exception:
        pass

@router.callback_query(F.data == "st:skin")
async def cb_skin(callback: types.CallbackQuery, lang: str = "en", **_) -> None:
    await _show(callback, lang)
    await callback.answer()

@router.callback_query(F.data.startswith("st:board:"))
async def cb_board(callback: types.CallbackQuery, lang: str = "en", **_) -> None:
    picked = callback.data.split(":", 2)[2]
    if picked in skins.BOARDS:
        skins.choose_board(callback.from_user.id, picked)
    await _show(callback, lang)
    await callback.answer(t("sts.skin.saved", lang))

@router.callback_query(F.data.startswith("st:volume:"))
async def cb_volume(callback: types.CallbackQuery, lang: str = "en", **_) -> None:
    key = callback.data.split(":", 2)[2]
    await callback.answer()
    if key not in skins.VOLUME_DEFAULTS:
        await _show(callback, lang)
        return
    await _ask_volume(callback, key, lang)


async def _ask_volume(callback: types.CallbackQuery, key: str, lang: str) -> None:
    user = callback.from_user
    prompt = await callback.message.answer(
        f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>, '
        + t("sts.volume.prompt", lang, track=t("sts.volume." + key, lang)),
        parse_mode="HTML", reply_markup=types.ForceReply(selective=True, input_field_placeholder="0–100"),
    )
    _volume_prompts[(callback.message.chat.id, user.id)] = (prompt.message_id, callback, key, lang)


def _volume_reply(message: types.Message) -> bool:
    if not message.from_user or not message.reply_to_message:
        return False
    pending = _volume_prompts.get((message.chat.id, message.from_user.id))
    return pending is not None and pending[0] == message.reply_to_message.message_id


@router.message(F.text, _volume_reply)
async def save_volume(message: types.Message) -> None:
    if not _volume_reply(message):
        return
    _, callback, key, lang = _volume_prompts.pop((message.chat.id, message.from_user.id))
    match = re.fullmatch(r"([0-9]{1,3})\s*%?", message.text.strip())
    if not match or int(match[1]) > 100:
        await _ask_volume(callback, key, lang)
        return
    value = int(match[1])
    try:
        skins.set_volume(message.from_user.id, key, value)
    except (OSError, skins.SkinError):
        await message.answer(t("sts.volume.error", lang))
        return
    await _show(callback, lang)
    await message.answer(t("sts.volume.saved", lang, track=t("sts.volume." + key, lang), value=value))


@router.callback_query(F.data.startswith("st:hud:"))
async def cb_hud(callback: types.CallbackQuery, lang: str = "en", **_) -> None:
    picked = callback.data.split(":", 2)[2]
    if picked in skins.HUD_KEYS:
        skins.toggle_hud(callback.from_user.id, picked)
    await _show(callback, lang)
    await callback.answer(t("sts.skin.saved", lang))

@router.callback_query(F.data.startswith("st:skin:"))
async def cb_pick(callback: types.CallbackQuery, lang: str = "en", **_) -> None:
    picked = callback.data.split(":", 2)[2]
    names = skins.available(callback.from_user.id)
    if picked == "-":
        await skins.choose(callback.from_user.id, None)
    elif picked.isdigit() and int(picked) < len(names):
        await skins.choose(callback.from_user.id, names[int(picked)])
    await _show(callback, lang)
    await callback.answer(t("sts.skin.saved", lang))
