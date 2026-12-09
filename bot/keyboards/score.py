from aiogram.types import InlineKeyboardMarkup

from utils.osu.helpers import score_keyboard_data


def score_keyboard(beatmap_id: int, beatmapset_id: int, ruleset: int, lang: str) -> InlineKeyboardMarkup | None:
    data = score_keyboard_data(beatmap_id, beatmapset_id, ruleset, lang)
    return InlineKeyboardMarkup.model_validate(data) if data else None
