import re
import time
from typing import Optional, Dict, Any

from sqlalchemy import select

from db.models.user import User
from utils.i18n import t
from utils.logger import get_logger
from utils.osu.rulesets import RULESETS

logger = get_logger(__name__)

_RECENT_CARD_CONTEXT: Dict[tuple[int, int], Dict[str, Any]] = {}

_community_stats_cache: dict = {}
_community_stats_ts: float = 0.0
_COMMUNITY_STATS_TTL = 300

def score_keyboard_data(beatmap_id: int, beatmapset_id: int, ruleset: int, lang: str) -> dict | None:
    if not beatmap_id:
        return None
    mode = RULESETS.get(ruleset, "osu")
    url = f"https://osu.ppy.sh/b/{beatmap_id}"
    if beatmapset_id:
        url = f"https://osu.ppy.sh/beatmapsets/{beatmapset_id}#{mode}/{beatmap_id}"
    return {"inline_keyboard": [[
        {"text": t("common.kb.beatmap", lang), "url": url},
        {"text": t("common.kb.leaderboard", lang), "callback_data": f"lbm:{beatmap_id}::{ruleset}"},
    ]]}

def reported_full_combo(score: dict) -> bool | None:
    for key in ("is_perfect_combo", "legacy_perfect", "perfect"):
        if score.get(key) is not None:
            return bool(score[key])
    return None

def remember_message_context(chat_id: int, message_id: int, context: Dict[str, Any]) -> None:
    _RECENT_CARD_CONTEXT[(chat_id, message_id)] = context

def get_message_context(chat_id: int, message_id: int, *, strict: bool = False) -> Optional[Dict[str, Any]]:
    context = _RECENT_CARD_CONTEXT.get((chat_id, message_id))
    if context or strict:
        return context
    for (stored_chat_id, stored_message_id), stored_context in reversed(list(_RECENT_CARD_CONTEXT.items())):
        if stored_chat_id == chat_id and stored_context.get("beatmap_id"):
            return stored_context
    return None

def extract_beatmap_id(text: str) -> Optional[str]:
    patterns = [
        r'osu\.ppy\.sh/beatmaps/(\d+)',
        r'osu\.ppy\.sh/beatmapsets/\d+.*?/(\d+)',
        r'^(\d+)$',
    ]
    for pattern in patterns:
        match = re.search(pattern, text.strip())
        if match:
            return match.group(1)
    return None

async def get_community_stats(session) -> Dict[str, int]:
    global _community_stats_cache, _community_stats_ts
    if time.monotonic() - _community_stats_ts < _COMMUNITY_STATS_TTL and _community_stats_cache:
        return _community_stats_cache

    stmt = select(User.player_pp).where(User.player_pp.is_not(None))
    result = await session.execute(stmt)
    pp_values = [row[0] for row in result.fetchall() if row[0] and row[0] > 0]

    if len(pp_values) < 2:
        logger.warning("Not enough players for community stats, RF will be neutral.")
        return {"p25": 0, "p40": 0, "p60": 0, "p75": 0}

    pp_values.sort()
    count = len(pp_values)

    def percentile(p: int) -> int:
        idx = int(count * p / 100)
        return pp_values[min(idx, count - 1)]

    stats = {
        "p25": percentile(25),
        "p40": percentile(40),
        "p60": percentile(60),
        "p75": percentile(75),
    }
    _community_stats_cache = stats
    _community_stats_ts = time.monotonic()
    return stats
