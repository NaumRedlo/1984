import html

from aiogram import F, Router, types
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.handlers.profile.settings_menu.common import _nav_row
from services.render_farm import skins
from utils.i18n import t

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
