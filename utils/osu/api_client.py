import json
import aiohttp
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any, Union
from functools import wraps
from urllib.parse import quote
from collections import Counter, deque
from collections.abc import Mapping

from config.settings import OSU_CLIENT_ID, OSU_CLIENT_SECRET, OSU_REQUEST_GAP
from utils.formatting.pp import round_pp
from utils.logger import get_logger
from utils.osu import rulesets, score_client
from utils.singleflight import SingleFlight
from services.refresh.runtime import background_request

logger = get_logger("client.osu")
QueryParams = Union[Dict, List[tuple[str, Any]], tuple[tuple[str, Any], ...]]

def _pick_stat(stats, *keys):
    for k in keys:
        v = stats.get(k)
        if v is not None:
            return int(v)
    return None

def _counted(stats, *keys):
    if not stats:
        return None
    return _pick_stat(stats, *keys) or 0

def _is_perfect(raw):
    vals = [raw.get(k) for k in ("is_perfect_combo", "legacy_perfect", "perfect")]
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return any(bool(v) for v in vals)

def team_of(raw) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, Mapping) or not raw.get("id") or not raw.get("name"):
        return None
    return {
        "id": int(raw["id"]),
        "name": str(raw["name"]),
        "short_name": str(raw.get("short_name") or ""),
        "flag_url": raw.get("flag_url") or None,
    }


def _parse_played_at(raw):
    return _parse_iso_dt(raw.get("ended_at") or raw.get("created_at"))

def _parse_iso_dt(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt
    except Exception:
        return None

_SR_MOD_BITS = {
    "EZ": 2, "TD": 4, "HD": 8, "HR": 16,
    "DT": 64, "HT": 256, "NC": 64 | 512, "FL": 1024,
}

async def _estimate_pp(raw: dict, beatmap: dict, beatmap_id: int, mods, stats: dict) -> Optional[float]:
    from utils.osu import assay_service

    if not assay_service.enabled():
        return None
    served = await assay_service.score(
        beatmap_id,
        mods=mods,
        statistics=stats,
        checksum=beatmap.get("checksum"),
        accuracy=raw.get("accuracy"),
        max_combo=raw.get("max_combo"),
        legacy_total_score=raw.get("legacy_total_score") or None,
        is_legacy=bool(raw.get("legacy_score_id")),
    )
    if not served or served.get("pp") is None:
        return None
    return round(float(served["pp"]), 2)

def shown_score(raw: dict) -> Optional[int]:
    for key in ("legacy_total_score", "classic_total_score", "total_score", "score"):
        value = raw.get(key)
        if value:
            return int(value)
    return next((int(raw[key]) for key in ("total_score", "score") if raw.get(key) is not None), None)

DATED_STATUSES = ("ranked", "approved", "loved")
MAP_FACTS = ("beatmapset_id", "artist", "title", "version", "creator", "star_rating", "ar", "eff_sr", "bpm", "length",
             "map_max_combo", "total_objects", "status")
_RANKED_DATES: Dict[int, Optional[datetime]] = {}
_RANKED_DATES_KEPT = 20000

def _remember_ranked_date(beatmap_id: int, when: Optional[datetime]) -> None:
    if len(_RANKED_DATES) >= _RANKED_DATES_KEPT:
        _RANKED_DATES.pop(next(iter(_RANKED_DATES)))
    _RANKED_DATES[beatmap_id] = when

def _sr_mods_bitset(mods_str) -> int:
    if isinstance(mods_str, (list, tuple, set)):
        seen = {
            str(a.get("acronym", "") if isinstance(a, dict) else a).strip().upper()
            for a in mods_str if a
        }
    else:
        text = str(mods_str or "").upper()
        if "," in text:
            seen = {a.strip() for a in text.split(",") if a.strip()}
        else:

            text = "".join(ch for ch in text if ch.isalnum())
            seen = {text[i:i + 2] for i in range(0, len(text), 2)}
    bits = 0
    for ac, bit in _SR_MOD_BITS.items():
        if ac in seen:
            bits |= bit
    return bits

def with_retry(max_retries: int = 3, base_delay: float = 1.0, max_delay: float = 30.0):
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            last_exception = None
            for attempt in range(max_retries):
                try:
                    return await func(*args, **kwargs)
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    last_exception = e
                    if attempt == max_retries - 1:
                        break
                    delay = min(base_delay * (2 ** attempt), max_delay)
                    logger.warning(
                        f"Attempt {attempt + 1}/{max_retries} failed: {e}. "
                        f"Retrying in {delay:.1f}s..."
                    )
                    await asyncio.sleep(delay)
            logger.error(f"All {max_retries} attempts failed: {last_exception}")
            raise last_exception
        return wrapper
    return decorator

class OsuApiClient:
    BASE_URL = "https://osu.ppy.sh/api/v2"
    TOKEN_URL = "https://osu.ppy.sh/oauth/token"

    DEFAULT_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=10)
    RATE_LIMIT_DELAY = OSU_REQUEST_GAP
    RATE_WINDOW = 60.0

    def __init__(self):
        self.token: Optional[str] = None
        self.token_expiry: Optional[datetime] = None
        self.session: Optional[aiohttp.ClientSession] = None
        self._last_request_time: float = 0
        self._request_lock = asyncio.Lock()
        self._foreground_waiters = 0
        self._foreground_done = asyncio.Event()
        self._foreground_done.set()
        self._closed_until: Dict[Optional[str], float] = {}
        self._sent: deque = deque()
        self._requests = SingleFlight()
        self.http_errors = Counter()

    async def initialize(self):
        if not self.session or self.session.closed:
            self.session = aiohttp.ClientSession(timeout=self.DEFAULT_TIMEOUT)

        logger.info("Initializing osu! API client...")
        await self._ensure_token()

    @with_retry(max_retries=3, base_delay=2.0)
    async def _ensure_token(self):
        now = datetime.now(timezone.utc)

        if self.token and self.token_expiry and now < self.token_expiry - timedelta(minutes=5):
            return

        logger.info("Refreshing osu! API token...")
        data = {
            "client_id": OSU_CLIENT_ID,
            "client_secret": OSU_CLIENT_SECRET,
            "grant_type": "client_credentials",
            "scope": "public"
        }

        async with self.session.post(self.TOKEN_URL, data=data) as resp:
            if resp.status != 200:
                error_text = await resp.text()
                logger.error(f"Token request failed: {resp.status} - {error_text[:200]}")
                raise Exception(f"OAuth authentication failed with status {resp.status}")

            result = await resp.json()
            self.token = result["access_token"]
            expires_in = result.get("expires_in", 3600)
            self.token_expiry = now + timedelta(seconds=expires_in)
            logger.info(f"Token acquired successfully. Expires at: {self.token_expiry}")

    def _now(self) -> float:
        return asyncio.get_running_loop().time()

    def _close(self, identity: Optional[str], seconds: float) -> None:
        self._closed_until[identity] = max(self._closed_until.get(identity, 0.0), self._now() + seconds)

    async def _rate_limit(self, identity: Optional[str] = None):
        closed = self._closed_until.get(identity, 0.0) - self._now()
        if closed > 0:
            await asyncio.sleep(closed)
        else:
            self._closed_until.pop(identity, None)
        foreground = not background_request.get()
        if foreground:
            self._foreground_waiters += 1
            self._foreground_done.clear()
        try:
            while True:
                if not foreground:
                    await self._foreground_done.wait()
                async with self._request_lock:
                    if not foreground and self._foreground_waiters:
                        continue
                    elapsed = self._now() - self._last_request_time
                    if elapsed < self.RATE_LIMIT_DELAY:
                        await asyncio.sleep(self.RATE_LIMIT_DELAY - elapsed)
                    self._last_request_time = self._now()
                    self._sent.append(self._last_request_time)
                    while self._sent[0] < self._last_request_time - self.RATE_WINDOW:
                        self._sent.popleft()
                    return
        finally:
            if foreground:
                self._foreground_waiters -= 1
                if not self._foreground_waiters:
                    self._foreground_done.set()

    async def _make_request(
        self, method: str, endpoint: str, params: Optional[QueryParams] = None, json: Optional[Dict] = None,
        retry_on_429: bool = True, bearer_token: Optional[str] = None, strict: bool = False,
    ) -> Any:
        async def request():
            return await self._perform_request(method, endpoint, params=params, json=json,
                                               retry_on_429=retry_on_429, bearer_token=bearer_token, strict=strict)
        if method.upper() != "GET":
            return await request()
        if isinstance(params, Mapping):
            pairs = tuple(sorted((str(k), repr(v)) for k, v in params.items()))
        else:
            pairs = tuple((str(k), repr(v)) for k, v in (params or ()))
        key = (endpoint, pairs,
               repr(json), bearer_token, retry_on_429, strict)
        return await self._requests.run(key, request)

    @with_retry(max_retries=3, base_delay=1.0)
    async def _perform_request(
        self,
        method: str,
        endpoint: str,
        params: Optional[QueryParams] = None,
        json: Optional[Dict] = None,
        retry_on_429: bool = True,
        bearer_token: Optional[str] = None,
        strict: bool = False,
    ) -> Any:
        using_oauth = bearer_token is not None
        if not using_oauth:
            await self._ensure_token()
        await self._rate_limit(bearer_token)

        url = f"{self.BASE_URL}/{endpoint}"
        headers = {
            "Authorization": f"Bearer {bearer_token or self.token}",
            "Content-Type": "application/json",
            "x-api-version": "20220705",
        }

        try:
            async with self.session.request(
                method, url, headers=headers, params=params, json=json,
            ) as resp:
                if resp.status >= 400:
                    self.http_errors[resp.status] += 1
                if resp.status == 404:
                    logger.debug(f"Resource not found: {endpoint}")
                    return None

                if resp.status == 429:
                    retry_after = min(float(resp.headers.get("Retry-After", "60")), 60)
                    self._close(bearer_token, retry_after)
                    logger.warning(
                        f"Rate limited on {endpoint} with {'a user token' if using_oauth else 'the app token'}: "
                        f"closed for {retry_after:.0f}s, limit {resp.headers.get('X-RateLimit-Limit', '?')}, "
                        f"remaining {resp.headers.get('X-RateLimit-Remaining', '?')}, "
                        f"{len(self._sent)} requests sent in the last {self.RATE_WINDOW:.0f}s"
                    )
                    raise aiohttp.ClientError(f"Rate limited, retrying after {retry_after}s")

                if resp.status == 401:
                    if using_oauth:
                        logger.warning(f"OAuth token invalid for {endpoint}, returning None")
                        return None
                    logger.warning("Token expired or invalid, refreshing...")
                    self.token = None
                    self.token_expiry = None
                    await self._ensure_token()
                    raise aiohttp.ClientError("Token refreshed, retrying request")

                if resp.status in (500, 502, 503, 504):
                    raise aiohttp.ClientError(f"upstream {resp.status} ({endpoint})")

                if resp.status != 200:
                    error_text = " ".join((await resp.text())[:200].split())
                    logger.error(f"API error {resp.status} for {endpoint}: {error_text}")
                    if strict:
                        resp.raise_for_status()
                    return None

                return await resp.json()

        except aiohttp.ClientError as e:
            logger.warning(f"Request to {endpoint} failed: {e}")
            raise
        except asyncio.TimeoutError:
            logger.warning(f"Timeout during request to {endpoint}")
            raise

    async def download_replay(self, score_id: int, oauth_token: Optional[str] = None) -> Optional[bytes]:
        await self._rate_limit()

        if oauth_token:
            bearer = oauth_token
        else:
            await self._ensure_token()
            bearer = self.token

        url = f"{self.BASE_URL}/scores/{score_id}/download"
        headers = {"Authorization": f"Bearer {bearer}"}

        try:
            async with self.session.get(url, headers=headers) as resp:
                if resp.status == 404:
                    logger.debug(f"Replay not found for score {score_id}")
                    return None
                if resp.status == 401 or resp.status == 403:
                    logger.warning(f"Replay download forbidden for score {score_id}: HTTP {resp.status}")
                    return None
                if resp.status != 200:
                    logger.warning(f"Replay download failed for score {score_id}: HTTP {resp.status}")
                    return None
                data = await resp.read()
                if len(data) < 50:
                    logger.debug(f"Replay too small for score {score_id}: {len(data)} bytes")
                    return None
                return data
        except Exception as e:
            logger.error(f"Error downloading replay for score {score_id}: {e}")
            return None

    async def get_user_data(self, user: Union[int, str], mode: Optional[str] = "osu", oauth_token: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if isinstance(user, str):
            user = quote(user, safe="")
        key_type = "id" if isinstance(user, int) else "username"
        path = f"users/{user}/{mode}" if mode else f"users/{user}"
        data = await self._make_request("GET", path, params={"key": key_type}, bearer_token=oauth_token, strict=True)
        if (not data or "id" not in data) and oauth_token:
            data = await self._make_request("GET", path, params={"key": key_type}, strict=True)
        if not data or "id" not in data:
            return None

        stats = data.get("statistics") or {}
        return {
            "id": data.get("id"),
            "username": data.get("username"),
            "playmode": data.get("playmode"),
            "country_code": (data.get("country") or {}).get("code", "XX"),
            "pp": stats.get("pp", 0),
            "global_rank": stats.get("global_rank"),
            "country_rank": stats.get("country_rank"),
            "accuracy": stats.get("hit_accuracy", 0.0),
            "play_count": stats.get("play_count", 0),
            "play_time": stats.get("play_time", 0),
            "ranked_score": stats.get("ranked_score", 0),
            "total_hits": stats.get("total_hits", 0),
            "total_score": stats.get("total_score", 0),
            "is_supporter": data.get("is_supporter", False),
            "support_level": data.get("support_level", 0),
            "has_supported": data.get("has_supported", False),
            "last_visit": data.get("last_visit"),
            "avatar_url": data.get("avatar_url"),
            "cover_url": (data.get("cover") or {}).get("url"),

            "level": (stats.get("level") or {}).get("current", 0),
            "join_date": data.get("join_date"),
            "grade_counts": stats.get("grade_counts", {}) or {},
            "team": team_of(data.get("team")),
        }

    async def get_user_extended_data(self, user: Union[int, str], mode: str = "osu", oauth_token: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if isinstance(user, str):
            user = quote(user, safe="")
        key_type = "id" if isinstance(user, int) else "username"
        data = await self._make_request("GET", f"users/{user}/{mode}", params={"key": key_type}, bearer_token=oauth_token)
        if not data or "id" not in data:
            return None

        stats = data.get("statistics", {})
        level = stats.get("level", {})
        grade_counts = stats.get("grade_counts", {}) or {}
        total_maps = sum(
            int(grade_counts.get(k, 0) or 0) for k in ("ss", "ssh", "s", "sh", "a")
        )
        return {
            "id": data.get("id"),
            "username": data.get("username"),
            "country_code": data.get("country", {}).get("code", "XX"),
            "country_name": data.get("country", {}).get("name"),
            "pp": stats.get("pp", 0),
            "global_rank": stats.get("global_rank"),
            "accuracy": stats.get("hit_accuracy", 0.0),
            "play_count": stats.get("play_count", 0),
            "play_time": stats.get("play_time", 0),
            "ranked_score": stats.get("ranked_score", 0),
            "total_hits": stats.get("total_hits", 0),
            "total_score": stats.get("total_score", 0),
            "maximum_combo": stats.get("maximum_combo", 0),
            "replays_watched": stats.get("replays_watched_by_others", 0),
            "grade_counts": grade_counts,
            "total_maps": total_maps,
            "last_visit": data.get("last_visit"),
            "is_online": data.get("is_online", False),
            "is_supporter": data.get("is_supporter", False),
            "support_level": data.get("support_level", 0),
            "has_supported": data.get("has_supported", False),
            "join_date": data.get("join_date"),
            "avatar_url": data.get("avatar_url"),
            "cover_url": data.get("cover", {}).get("url"),
            "level": level.get("current", 0),
            "level_progress": level.get("progress", 0),
            "country_rank": stats.get("country_rank"),
            "rank_history": data.get("rank_history", {}).get("data", []),
            "monthly_playcounts": data.get("monthly_playcounts", []),
            "team": team_of(data.get("team")),
        }

    async def get_team(self, team: Union[int, str], mode: str = "osu") -> Optional[Dict[str, Any]]:
        key = str(team) if isinstance(team, int) else "@" + quote(str(team).lstrip("@"), safe="")
        data = await self._make_request("GET", f"teams/{key}/{mode}")
        return data if isinstance(data, dict) and data.get("id") else None

    async def get_team_rank(self, team_id: int, performance: int, mode: str = "osu") -> Optional[int]:
        if not performance:
            return None
        lo, hi = 1, 200
        for _ in range(10):
            if lo > hi:
                return None
            page = (lo + hi) // 2
            reply = await self._make_request("GET", f"rankings/{mode}/team", params={"cursor[page]": page})
            entries = (reply or {}).get("ranking") or [] if isinstance(reply, Mapping) else []
            total = (reply or {}).get("total") if isinstance(reply, Mapping) else None
            if total:
                hi = min(hi, max(1, -(-int(total) // 50)))
            if not entries:
                hi = page - 1
                continue
            for place, entry in enumerate(entries, start=1):
                if int(entry.get("team_id") or (entry.get("team") or {}).get("id") or 0) == int(team_id):
                    return (page - 1) * 50 + place
            if int(entries[-1].get("performance") or 0) > performance:
                lo = page + 1
            elif int(entries[0].get("performance") or 0) < performance:
                hi = page - 1
            else:
                return None
        return None

    async def get_users_statistics(self, user_ids: List[int], mode: str = "osu") -> Dict[int, Dict[str, Any]]:
        wanted = list(dict.fromkeys(int(i) for i in user_ids if i))
        chunks = [wanted[i:i + 50] for i in range(0, len(wanted), 50)]
        replies = await asyncio.gather(*(self._make_request("GET", "users", params=[("ids[]", i) for i in chunk])
                                         for chunk in chunks), return_exceptions=True)
        found: Dict[int, Dict[str, Any]] = {}
        for reply in replies:
            if not isinstance(reply, Mapping):
                continue
            for user in reply.get("users") or []:
                stats = ((user.get("statistics_rulesets") or {}).get(mode)) or {}
                found[int(user["id"])] = {
                    "pp": stats.get("pp") or 0,
                    "global_rank": stats.get("global_rank"),
                    "accuracy": stats.get("hit_accuracy") or 0.0,
                    "play_count": stats.get("play_count") or 0,
                }
        return found

    async def get_user_recent_scores(self, user_id: int, limit: int = 1, oauth_token: Optional[str] = None,
                                     mode: Optional[str] = None) -> List[Dict]:
        params = {"limit": limit, "include_fails": 1}
        if mode:
            params["mode"] = mode
        data = await self._make_request("GET", f"users/{user_id}/scores/recent", params=params, bearer_token=oauth_token)
        if not isinstance(data, list) and oauth_token:
            data = await self._make_request("GET", f"users/{user_id}/scores/recent", params=params, strict=True)
        if not isinstance(data, list):
            raise ValueError(f"Invalid recent scores response for user {user_id}")
        return data

    async def sync_user_stats_from_api(self, user_model, oauth_token: Optional[str] = None) -> bool:
        stats = await self.get_user_data(user_model.osu_user_id, oauth_token=oauth_token)
        if not stats:
            return False

        new_name = (stats.get("username") or "").strip()
        if new_name and new_name != user_model.osu_username:
            logger.info(
                f"osu! rename detected (id={user_model.osu_user_id}): "
                f"'{user_model.osu_username}' -> '{new_name}'"
            )
            user_model.osu_username = new_name

        user_model.player_pp = round_pp(stats.get("pp") or 0)
        user_model.global_rank = stats.get("global_rank") or 0
        if hasattr(type(user_model), "country_rank"):
            user_model.country_rank = stats.get("country_rank") or None
        country_code = (stats.get("country_code") or "").strip().upper()
        if len(country_code) == 2 and country_code != "XX":
            user_model.country = country_code
        user_model.accuracy = round(float(stats.get("accuracy", 0.0)), 2)
        user_model.play_count = int(stats.get("play_count", 0))
        user_model.play_time = int(stats.get("play_time", 0))
        user_model.ranked_score = int(stats.get("ranked_score", 0))
        user_model.total_hits = int(stats.get("total_hits", 0))
        user_model.total_score = int(stats.get("total_score", 0))
        user_model.is_supporter = bool(stats.get("is_supporter", False))
        user_model.support_level = int(stats.get("support_level") or 0)
        team = stats.get("team") or {}
        user_model.team_id = team.get("id")
        user_model.team_name = (team.get("name") or "")[:64] or None
        user_model.team_tag = (team.get("short_name") or "")[:8] or None
        user_model.team_flag_url = team.get("flag_url")

        if user_model.is_supporter or bool(stats.get("has_supported", False)):
            user_model.was_supporter = True

        user_model.level = int(stats.get("level") or 0)
        jd = stats.get("join_date")
        if jd:
            user_model.join_date = _parse_iso_dt(jd)
        gc = stats.get("grade_counts") or {}
        user_model.grade_count_s = int(gc.get("s", 0) or 0) + int(gc.get("sh", 0) or 0)
        user_model.grade_count_ss = int(gc.get("ss", 0) or 0) + int(gc.get("ssh", 0) or 0)

        from utils.title_progress import update_weekly_plays
        update_weekly_plays(user_model)

        new_avatar_url = stats.get("avatar_url")
        new_cover_url = stats.get("cover_url")

        keeps_pictures = hasattr(type(user_model), "avatar_data")

        if keeps_pictures and new_avatar_url and (new_avatar_url != user_model.avatar_url or not user_model.avatar_data):
            avatar_data = await self._download_image_bytes(new_avatar_url)
            if avatar_data is not None:
                user_model.avatar_data = avatar_data

        if keeps_pictures and new_cover_url and (new_cover_url != user_model.cover_url or not user_model.cover_data):
            cover_data = await self._download_image_bytes(new_cover_url)
            if cover_data is not None:
                user_model.cover_data = cover_data

        user_model.avatar_url = new_avatar_url
        user_model.cover_url = new_cover_url
        user_model.last_api_update = datetime.now(timezone.utc)
        return True

    MAX_IMAGE_BYTES = 10 * 1024 * 1024

    async def _download_image_bytes(self, url: str, timeout: float = 5.0, max_retries: int = 3) -> Optional[bytes]:
        if not url:
            return None
        for attempt in range(max_retries):
            try:
                if not self.session or self.session.closed:
                    await self.initialize()
                async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                    if resp.status != 200:
                        return None
                    content_length = resp.headers.get("Content-Length")
                    if content_length and int(content_length) > self.MAX_IMAGE_BYTES:
                        logger.warning(f"Image too large ({content_length} bytes): {url}")
                        return None
                    chunks = []
                    total = 0
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        total += len(chunk)
                        if total > self.MAX_IMAGE_BYTES:
                            logger.warning(f"Image exceeded size limit during download: {url}")
                            return None
                        chunks.append(chunk)
                    return b"".join(chunks)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                if attempt == max_retries - 1:
                    logger.debug(f"Failed to download image bytes {url} after {max_retries} attempts: {e}")
                    return None
                await asyncio.sleep(min(1.0 * (2 ** attempt), 5.0))
            except Exception as e:
                logger.debug(f"Failed to download image bytes {url}: {e}")
                return None
        return None

    async def sync_user_best_scores(self, user_model, session, oauth_token: Optional[str] = None) -> bool:
        from sqlalchemy import delete, select

        from db.models.best_score import UserBestScore

        if user_model.player_id is None:
            await session.flush()
        if user_model.player_id is None:
            return False

        raw_scores = await self.get_user_best_scores(user_model.osu_user_id, limit=100, oauth_token=oauth_token)
        if not isinstance(raw_scores, list):
            return False

        stmt = select(UserBestScore).where(UserBestScore.player_id == user_model.player_id)
        result = await session.execute(stmt)
        existing = {s.score_id: s for s in result.scalars().all()}

        is_baseline_sync = user_model.best_scores_baseline_at is None and not existing
        sync_time = datetime.now(timezone.utc)

        incoming_ids = set()
        for raw in raw_scores:
            score_id = raw.get("id")
            if not score_id:
                continue
            incoming_ids.add(score_id)

            beatmapset = raw.get("beatmapset") or {}
            beatmap = raw.get("beatmap") or {}
            mods_list = raw.get("mods", [])
            mods_str = ",".join(str(m) if isinstance(m, str) else str(m.get("acronym", "")) for m in mods_list) if mods_list else None

            b_bpm = beatmap.get("bpm")
            b_bpm = float(b_bpm) if b_bpm is not None else None
            b_len = beatmap.get("total_length")
            b_combo = beatmap.get("max_combo")
            b_ar = beatmap.get("ar")
            b_status = beatmap.get("status")
            b_ranked_date = _parse_iso_dt(beatmapset.get("ranked_date"))
            stats = raw.get("statistics") or {}
            n_100 = _pick_stat(stats, "count_100", "ok")
            n_50 = _pick_stat(stats, "count_50", "meh")
            n_miss = _pick_stat(stats, "count_miss", "miss")
            is_fc_val = _is_perfect(raw)
            is_legacy = bool(raw.get("legacy_score_id"))

            pp_val = raw.get("pp") or 0.0
            acc_val = raw.get("accuracy")
            if acc_val is not None:
                acc_val = round(acc_val * 100, 2)

            score_val = shown_score(raw)

            star_rating = beatmap.get("difficulty_rating")
            if star_rating is not None:
                star_rating = float(star_rating)

            if score_id in existing:
                score_obj = existing[score_id]
                score_obj.score = score_val

                if not score_obj.beatmapset_id and beatmapset.get("id"):
                    score_obj.beatmapset_id = beatmapset.get("id")

                if score_obj.star_rating is None and star_rating is not None:
                    score_obj.star_rating = star_rating

                if score_obj.bpm is None and b_bpm is not None:
                    score_obj.bpm = b_bpm
                if score_obj.length is None and b_len is not None:
                    score_obj.length = b_len
                if score_obj.map_max_combo is None and b_combo is not None:
                    score_obj.map_max_combo = b_combo
                if score_obj.count_100 is None and n_100 is not None:
                    score_obj.count_100 = n_100
                if score_obj.count_50 is None and n_50 is not None:
                    score_obj.count_50 = n_50
                if score_obj.count_miss is None and n_miss is not None:
                    score_obj.count_miss = n_miss
                if score_obj.is_fc is None and is_fc_val is not None:
                    score_obj.is_fc = is_fc_val
                score_obj.is_legacy = is_legacy
                if score_obj.status is None and b_status is not None:
                    score_obj.status = b_status
                if score_obj.ranked_date is None and b_ranked_date is not None:
                    score_obj.ranked_date = b_ranked_date
                if score_obj.ar is None and b_ar is not None:
                    score_obj.ar = b_ar
                if score_obj.eff_sr is None:
                    score_obj.eff_sr = await self.effective_sr(beatmap.get("id"), mods_list, star_rating, beatmap.get("checksum"))
                if abs((score_obj.pp or 0) - pp_val) > 0.01:
                    if not is_baseline_sync:
                        score_obj.previous_pp = score_obj.pp
                        score_obj.pp_changed_at = sync_time
                    score_obj.pp = pp_val
                    score_obj.accuracy = acc_val
                    score_obj.max_combo = raw.get("max_combo")
                    score_obj.rank = raw.get("rank")
                    score_obj.mods = mods_str
                    if star_rating is not None:
                        score_obj.star_rating = star_rating
            else:
                new_score = UserBestScore(
                    player_id=user_model.player_id,
                    score_id=score_id,
                    beatmap_id=beatmap.get("id", 0),
                    beatmapset_id=beatmapset.get("id"),
                    score=score_val,
                    pp=pp_val,
                    accuracy=acc_val,
                    max_combo=raw.get("max_combo"),
                    rank=raw.get("rank"),
                    mods=mods_str,
                    artist=beatmapset.get("artist", ""),
                    title=beatmapset.get("title", ""),
                    version=beatmap.get("version", ""),
                    creator=beatmapset.get("creator", ""),
                    star_rating=star_rating,
                    ar=b_ar,
                    eff_sr=await self.effective_sr(beatmap.get("id"), mods_list, star_rating, beatmap.get("checksum")),
                    bpm=b_bpm,
                    length=b_len,
                    map_max_combo=b_combo,
                    count_100=n_100,
                    count_50=n_50,
                    count_miss=n_miss,
                    is_fc=is_fc_val,
                    is_legacy=is_legacy,
                    status=b_status,
                    ranked_date=b_ranked_date,
                    pp_changed_at=None if is_baseline_sync else sync_time,
                )
                session.add(new_score)
                existing[score_id] = new_score

        stale_ids = set(existing.keys()) - incoming_ids
        if stale_ids:
            await session.execute(
                delete(UserBestScore).where(
                    UserBestScore.player_id == user_model.player_id,
                    UserBestScore.score_id.in_(stale_ids)
                )
            )

        if user_model.best_scores_baseline_at is None:
            user_model.best_scores_baseline_at = sync_time

        await self._fill_ranked_dates_quietly(session, user_model.player_id)
        logger.debug(f"Synced best scores for {user_model.osu_username}: {len(incoming_ids)} current, {len(stale_ids)} removed")
        return True

    async def sync_user_map_attempts(self, user_model, session, raw_scores: List[Dict]) -> int:
        from sqlalchemy import select

        from db.models.map_attempt import UserMapAttempt

        if not raw_scores:
            return 0
        if user_model.player_id is None:
            await session.flush()
        if user_model.player_id is None:
            return 0

        incoming_ids = []
        normalized_scores = []
        for raw in raw_scores:
            score_id = raw.get("id")
            beatmap = raw.get("beatmap") or {}
            beatmapset = raw.get("beatmapset") or {}
            beatmap_id = beatmap.get("id")
            pp_val = raw.get("pp")
            if not score_id or beatmap_id is None:
                continue

            pp_val = float(pp_val) if pp_val is not None else 0.0
            incoming_ids.append(score_id)
            normalized_scores.append((raw, beatmap, beatmapset, score_id, beatmap_id, pp_val))

        if not incoming_ids:
            return 0

        stmt = select(UserMapAttempt).where(
            UserMapAttempt.player_id == user_model.player_id,
            UserMapAttempt.score_id.in_(incoming_ids),
        )
        result = await session.execute(stmt)
        existing = {row.score_id: row for row in result.scalars().all()}

        synced = 0
        for raw, beatmap, beatmapset, score_id, beatmap_id, pp_val in normalized_scores:
            mods_list = raw.get("mods", [])
            mods_str = ",".join(
                str(m) if isinstance(m, str) else str(m.get("acronym", ""))
                for m in mods_list
                if m
            ) if mods_list else None

            acc_val = raw.get("accuracy")
            if acc_val is not None:
                acc_val = round(float(acc_val) * 100, 2)

            score_val = shown_score(raw)

            star_rating = beatmap.get("difficulty_rating")
            if star_rating is not None:
                star_rating = float(star_rating)

            b_bpm = beatmap.get("bpm")
            b_bpm = float(b_bpm) if b_bpm is not None else None
            stats = raw.get("statistics") or {}

            played_in = rulesets.of_score(raw)
            client = score_client.of_score(raw)
            attrs = {
                "ruleset": played_in,
                "beatmap_id": beatmap_id,
                "beatmapset_id": beatmapset.get("id"),
                "score": score_val,
                "pp": pp_val,
                "accuracy": acc_val,
                "max_combo": raw.get("max_combo"),
                "rank": raw.get("rank"),
                "mods": mods_str,
                "artist": beatmapset.get("artist", ""),
                "title": beatmapset.get("title", ""),
                "version": beatmap.get("version", ""),
                "creator": beatmapset.get("creator", ""),
                "star_rating": star_rating,
                "ar": beatmap.get("ar"),
                "eff_sr": await self.effective_sr(beatmap_id, mods_list, star_rating, beatmap.get("checksum"), **({"ruleset": played_in} if played_in else {})),
                "bpm": b_bpm,
                "length": beatmap.get("total_length"),
                "map_max_combo": beatmap.get("max_combo"),
                "count_300": _counted(stats, "count_300", "great"),
                "count_100": _counted(stats, "count_100", "ok"),
                "count_50": _counted(stats, "count_50", "meh"),
                "count_miss": _counted(stats, "count_miss", "miss"),
                "total_objects": (beatmap.get("count_circles") or 0)
                    + (beatmap.get("count_sliders") or 0)
                    + (beatmap.get("count_spinners") or 0),
                "is_fc": _is_perfect(raw),
                "status": beatmap.get("status"),
                "ranked_date": _parse_iso_dt(beatmapset.get("ranked_date")),
                "passed": raw.get("passed"),
                "played_at": _parse_played_at(raw),
            }

            attempt = existing.get(score_id)
            native_score = score_client.native_score(raw, client)
            if client is not None:
                attrs["score_client"] = client
                if native_score is not None or (attempt is not None and attempt.score_client != client):
                    attrs["client_score"] = native_score
            if attrs["ranked_date"] is None:
                attrs.pop("ranked_date")
            if raw.get("pp") is None and raw.get("passed") and played_in == 0 and (attempt is None or attempt.pp_estimated is None):
                attrs["pp_estimated"] = await _estimate_pp(raw, beatmap, beatmap_id, mods_list, stats)
            if attempt:
                for key, value in attrs.items():
                    if key in MAP_FACTS and value in (None, "", 0) and getattr(attempt, key) not in (None, "", 0):
                        continue
                    setattr(attempt, key, value)
            else:
                attempt = UserMapAttempt(player_id=user_model.player_id, score_id=score_id, **attrs)
                session.add(attempt)
                existing[score_id] = attempt
            synced += 1

        await self._fill_ranked_dates_quietly(session, user_model.player_id)
        logger.debug(f"Synced map attempts for {user_model.osu_username}: {synced} rows")
        return synced

    async def get_user_best_scores(self, user_id: int, limit: int = 5, mode: Optional[str] = "osu", oauth_token: Optional[str] = None) -> List[Dict]:
        params = {"limit": limit}
        if mode:
            params["mode"] = mode
        data = await self._make_request(
            "GET",
            f"users/{user_id}/scores/best",
            params=params,
            bearer_token=oauth_token,
            strict=True,
        )
        if data is None and oauth_token:
            data = await self._make_request(
                "GET",
                f"users/{user_id}/scores/best",
                params=params,
                strict=True,
            )
        if not isinstance(data, list) or any(not isinstance(score, dict) or not score.get("id") for score in data):
            raise ValueError(f"Invalid best scores response for user {user_id}")
        return data

    async def get_user_beatmap_scores(self, beatmap_id: int, user_id: int, oauth_token: Optional[str] = None,
                                      mode: Optional[str] = None) -> List[Dict]:
        data = await self._make_request(
            "GET",
            f"beatmaps/{beatmap_id}/scores/users/{user_id}/all",
            params={"mode": mode, "ruleset": mode} if mode else None,
            bearer_token=oauth_token,
        )
        if isinstance(data, dict):
            return data.get("scores", [])
        return data if isinstance(data, list) else []

    async def get_beatmap_scores(self, beatmap_id: int, limit: int = 50, mode: Optional[str] = None) -> List[Dict]:
        params = {"limit": limit}
        if mode:
            params["mode"] = mode
            params["ruleset"] = mode
        data = await self._make_request(
            "GET",
            f"beatmaps/{beatmap_id}/scores",
            params=params
        )
        return data.get("scores", []) if isinstance(data, dict) else []

    async def get_lazer_room(self, room_id: int) -> Optional[Dict]:
        return await self._make_request("GET", f"rooms/{room_id}")

    async def get_lazer_events(self, room_id: int, after: Optional[int] = None, limit: int = 100) -> Optional[Dict]:
        params = {"limit": limit}
        if after is not None:
            params["after"] = after
        return await self._make_request("GET", f"rooms/{room_id}/events", params=params)

    async def get_match(self, match_id: int, after: Optional[int] = None, limit: Optional[int] = None) -> Optional[Dict]:
        params = {key: value for key, value in (("after", after), ("limit", limit)) if value is not None}
        return await self._make_request("GET", f"matches/{match_id}", params=params or None)

    async def ranked_dates(self, beatmap_ids) -> Dict[int, Optional[datetime]]:
        wanted = [int(b) for b in dict.fromkeys(beatmap_ids) if b]
        missing = [b for b in wanted if b not in _RANKED_DATES]
        for i in range(0, len(missing), 50):
            chunk = missing[i:i + 50]
            try:
                reply = await self._make_request("GET", "beatmaps", params=[("ids[]", b) for b in chunk])
            except Exception as exc:
                logger.warning(f"ranked dates for {len(chunk)} maps failed: {exc}")
                break
            found = {}
            for bm in (reply or {}).get("beatmaps") or []:
                found[bm.get("id")] = _parse_iso_dt((bm.get("beatmapset") or {}).get("ranked_date"))
            for b in chunk:
                _remember_ranked_date(b, found.get(b))
        return {b: _RANKED_DATES[b] for b in wanted if b in _RANKED_DATES}

    async def fill_ranked_dates(self, session, player_id: int, *, limit: int = 150) -> int:
        from sqlalchemy import select

        from db.models.best_score import UserBestScore
        from db.models.map_attempt import UserMapAttempt

        rows = []
        for M in (UserBestScore, UserMapAttempt):
            rows += (await session.execute(
                select(M).where(M.player_id == player_id, M.ranked_date.is_(None),
                                M.status.in_(DATED_STATUSES)).limit(limit)
            )).scalars().all()
        if not rows:
            return 0
        dates = await self.ranked_dates(r.beatmap_id for r in rows)
        filled = 0
        for r in rows:
            when = dates.get(r.beatmap_id)
            if when is not None:
                r.ranked_date = when
                filled += 1
        return filled

    async def _fill_ranked_dates_quietly(self, session, player_id: int) -> None:
        await session.flush()
        try:
            await self.fill_ranked_dates(session, player_id)
        except Exception as exc:
            logger.warning(f"ranked dates for player_id={player_id} not filled: {exc}")

    async def get_beatmap(self, beatmap_id: Union[int, str]) -> Optional[Dict]:
        logger.debug(f"Fetching beatmap data for ID: {beatmap_id}")
        return await self._make_request("GET", f"beatmaps/{beatmap_id}")

    async def get_score(self, score_id: Union[int, str], mode: Optional[str] = None,
                        oauth_token: Optional[str] = None) -> Optional[Dict]:
        endpoint = f"scores/{mode}/{score_id}" if mode else f"scores/{score_id}"
        return await self._make_request("GET", endpoint, bearer_token=oauth_token)

    async def lookup_beatmap_by_checksum(self, checksum: str) -> Optional[Dict]:
        return await self._make_request("GET", "beatmaps/lookup", params={"checksum": checksum})

    async def get_beatmap_attributes(self, beatmap_id: Union[int, str],
                                     mods: Optional[int] = None, ruleset: int = 0) -> Optional[Dict]:
        body: Dict = {"ruleset_id": ruleset}
        if mods:
            body["mods"] = mods
        data = await self._make_request(
            "POST",
            f"beatmaps/{beatmap_id}/attributes",
            json=body,
        )
        if isinstance(data, dict):
            return data.get("attributes")
        return None

    async def effective_sr(self, beatmap_id, mods_str, nominal_sr, checksum: Optional[str] = None, ruleset: int = 0) -> Optional[float]:
        from utils.osu import assay_service

        if not beatmap_id:
            return nominal_sr
        cache = getattr(self, "_eff_sr_cache", None)
        if cache is None:
            cache = self._eff_sr_cache = {}
        if ruleset:
            bits = _sr_mods_bitset(mods_str)
            key = (int(beatmap_id), bits, ruleset)
            if key in cache:
                return cache[key]
            val = nominal_sr
            try:
                attrs = await self.get_beatmap_attributes(beatmap_id, mods=bits, ruleset=ruleset)
                sr = attrs.get("star_rating") if attrs else None
                if sr is not None:
                    val = float(sr)
            except Exception as e:
                logger.debug(f"effective_sr fetch failed for {beatmap_id}/{bits} in ruleset {ruleset}: {e}")
            cache[key] = val
            return val
        served_mods = [m for m in assay_service.mods_of(mods_str) if m["acronym"] != "CL"]
        if served_mods and assay_service.enabled():
            key = (int(beatmap_id), json.dumps(served_mods, sort_keys=True))
            if key in cache:
                return cache[key]
            served = await assay_service.beatmap(beatmap_id, mods=served_mods, checksum=checksum)
            if served and served.get("star_rating") is not None:
                cache[key] = float(served["star_rating"])
                return cache[key]
        bits = _sr_mods_bitset(mods_str)
        if not bits:
            return nominal_sr
        key = (int(beatmap_id), bits)
        if key in cache:
            return cache[key]
        val = nominal_sr
        try:
            attrs = await self.get_beatmap_attributes(beatmap_id, mods=bits)
            sr = attrs.get("star_rating") if attrs else None
            if sr is not None:
                val = float(sr)
        except Exception as e:
            logger.debug(f"effective_sr fetch failed for {beatmap_id}/{bits}: {e}")
        cache[key] = val
        return val

    async def get_beatmapset(self, beatmapset_id: Union[int, str]) -> Optional[Dict]:
        return await self._make_request("GET", f"beatmapsets/{beatmapset_id}")

    async def search_beatmapsets(
        self,
        *,
        query: Optional[str] = None,
        status: str = "ranked",
        mode: str = "osu",
        sort: str = "plays_desc",
        cursor_string: Optional[str] = None,
        extra_params: Optional[Dict] = None,
    ) -> Optional[Dict]:
        params: Dict[str, Any] = {
            "mode":   mode,
            "status": status,
            "sort":   sort,
        }
        if query:
            params["q"] = query
        if cursor_string:
            params["cursor_string"] = cursor_string
        if extra_params:
            params.update(extra_params)
        return await self._make_request("GET", "beatmapsets/search", params=params)

    @staticmethod
    async def try_get_oauth_token(telegram_id: int) -> Optional[str]:
        try:
            from services.oauth.token_manager import get_valid_token
            return await get_valid_token(telegram_id)
        except Exception:
            return None

    async def close(self):
        await self._requests.close()
        if self.session and not self.session.closed:
            await self.session.close()

    async def __aenter__(self):
        await self.initialize()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

__all__ = ["OsuApiClient"]
