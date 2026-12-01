import html
import secrets
from dataclasses import dataclass
from time import monotonic

from aiogram import F, Router, types
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import settings
from services.render_farm import orders, skin_upload
from utils.i18n import t
from utils.language import get_language

router = Router(name="farm")

CONFIRM_TTL = 300.0
CONFIRM_MAX = 1000


@dataclass
class _PendingReplay:
    message: types.Message
    user_id: int
    lang: str
    created: float


_pending: dict[str, _PendingReplay] = {}


def _sweep_pending(now: float | None = None) -> None:
    now = monotonic() if now is None else now
    expired = [key for key, item in _pending.items() if now - item.created > CONFIRM_TTL]
    for key in expired:
        _pending.pop(key, None)
    while len(_pending) >= CONFIRM_MAX:
        oldest = next(iter(_pending))
        _pending.pop(oldest, None)


def _confirm_keyboard(token: str, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t("farm.confirm_yes", lang), callback_data=f"farm:go:{token}"),
        InlineKeyboardButton(text=t("farm.confirm_no", lang), callback_data=f"farm:no:{token}"),
    ]])


def _a_replay(name) -> bool:
    return bool(name) and str(name).lower().endswith(".osr")


@router.message(F.document.file_name.func(_a_replay), flags={"rate_limit": "upload"})
async def on_replay(message: types.Message, osu_api_client=None, **_) -> None:
    person = message.from_user
    document = message.document
    if person is None or document is None:
        return
    lang = (await get_language(person.id)).lower()
    if document.file_size and document.file_size > settings.RENDER_REPLAY_MOST:
        await orders.refuse(
            message,
            person,
            lang,
            "farm.too_big",
            "intake",
            "too big",
            detail=orders._described(document),
            shown=False,
        )
        return
    _sweep_pending()
    token = secrets.token_hex(6)
    _pending[token] = _PendingReplay(
        message=message,
        user_id=person.id,
        lang=lang,
        created=monotonic(),
    )
    name = html.escape(document.file_name or "replay.osr")
    await message.reply(
        t("farm.confirm", lang, file=name),
        reply_markup=_confirm_keyboard(token, lang),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("farm:go:"))
@router.callback_query(F.data.startswith("farm:no:"))
async def on_replay_confirm(callback: types.CallbackQuery, osu_api_client=None, **_) -> None:
    _sweep_pending()
    parts = (callback.data or "").split(":", 2)
    if len(parts) != 3:
        await callback.answer()
        return
    _, action, token = parts
    clicker = callback.from_user
    lang = (await get_language(clicker.id)).lower() if clicker else "en"
    item = _pending.get(token)
    if item is None:
        if callback.message:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
        await callback.answer(t("farm.confirm_gone", lang), show_alert=True)
        return
    if clicker is None or clicker.id != item.user_id:
        await callback.answer(t("farm.confirm_foreign", lang), show_alert=True)
        return
    _pending.pop(token, None)
    if action == "no":
        if callback.message:
            try:
                await callback.message.delete()
            except Exception:
                try:
                    await callback.message.edit_text(
                        t("farm.confirm_cancelled", item.lang),
                        reply_markup=None,
                    )
                except Exception:
                    pass
        await callback.answer(t("farm.confirm_cancelled", item.lang))
        return
    if callback.message:
        try:
            await callback.message.delete()
        except Exception:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
    await callback.answer()
    await orders.take(callback.bot, item.message, item.lang, osu_api_client)


def _a_skin(name) -> bool:
    return bool(name) and str(name).lower().endswith((".osk", ".zip"))


@router.message(F.document.file_name.func(_a_skin), flags={"rate_limit": "upload"})
async def on_skin(message: types.Message, **_) -> None:
    lang = (await get_language(message.from_user.id)).lower() if message.from_user else "en"
    await skin_upload.take(message.bot, message, lang)


__all__ = ["router"]
