from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from utils.i18n import t
from utils.osu.rulesets import RULESETS


def score_keyboard(beatmap_id: int, beatmapset_id: int, ruleset: int, lang: str) -> InlineKeyboardMarkup | None:
    if not beatmap_id:
        return None
    mode = RULESETS.get(ruleset, "osu")
    url = f"https://osu.ppy.sh/b/{beatmap_id}"
    if beatmapset_id:
        url = f"https://osu.ppy.sh/beatmapsets/{beatmapset_id}#{mode}/{beatmap_id}"
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t("common.kb.beatmap", lang), url=url),
        InlineKeyboardButton(text=t("common.kb.leaderboard", lang), callback_data=f"lbm:{beatmap_id}::{ruleset}"),
    ]])
