import asyncio
import hashlib
import json
import re
import math
import os
import secrets
import tempfile
from typing import Optional
from urllib.parse import unquote

from aiohttp import web

from config.settings import APP_VIDEO_MOST, RENDER_REPLAY_MOST, RENDER_SPOOL_DIR, RENDER_WORKER_TOKEN, SHARED_REPLAYS_DIR, SHARED_REPLAYS_STORAGE_MOST, TRUSTED_PROXY_HOPS
from services.render_farm import app_storage, billing, channels, community as gathered, donated, events, invites, pairing, players, presence as attendance, publications, replays, suggestions, skins, verify, videos
from services.render_farm.telegram import Absent, Telegram
from services.render_farm.queue import STANDARD, RenderQueue, Serves, queue as default_queue
from services.render_farm.roster import Roster, roster as default_roster
from utils.logger import get_logger
from utils.ttl_cache import TTLCache

logger = get_logger("services.render_farm.http")

_CHUNK = 1 << 20

_telegram: Telegram = Absent()
_osu = None

def set_telegram(port: Optional[Telegram]) -> None:
    global _telegram
    _telegram = port if port is not None else Absent()

def set_osu(client) -> None:
    global _osu
    _osu = client

def _token(request: web.Request) -> str:
    header = request.headers.get("Authorization", "")
    prefix = "Bearer "
    return header[len(prefix):] if header.startswith(prefix) else ""

def _max_send_bytes() -> int:
    from config.settings import TELEGRAM_BOT_API_URL

    if TELEGRAM_BOT_API_URL:
        return 2000 * 1024 * 1024
    return 48 * 1024 * 1024

async def _spool(request: web.Request, most: int, prefix: str) -> tuple[str, int]:
    os.makedirs(RENDER_SPOOL_DIR, exist_ok=True)
    handle, path = tempfile.mkstemp(prefix=prefix, suffix=".mp4", dir=RENDER_SPOOL_DIR)
    written = 0
    try:
        with os.fdopen(handle, "wb") as out:
            async for chunk in request.content.iter_chunked(_CHUNK):
                written += len(chunk)
                if written > most:
                    raise ValueError("too large")
                out.write(chunk)
    except (ValueError, OSError):
        os.unlink(path)
        raise
    return path, written

async def _drained(request: web.Request, most: int) -> None:
    seen = 0
    try:
        async for chunk in request.content.iter_chunked(_CHUNK):
            seen += len(chunk)
            if seen > most:
                return
    except (OSError, asyncio.CancelledError, ConnectionError):
        return


def _authorised(request: web.Request) -> bool:
    header = request.headers.get("Authorization", "")
    prefix = "Bearer "
    if not header.startswith(prefix):
        return False
    offered = header[len(prefix):]
    if RENDER_WORKER_TOKEN and secrets.compare_digest(offered, RENDER_WORKER_TOKEN):
        return True
    return invites.known(offered)

def _shared(request: web.Request) -> bool:
    return bool(RENDER_WORKER_TOKEN) and secrets.compare_digest(_token(request), RENDER_WORKER_TOKEN)

async def _serves(request: web.Request, line: RenderQueue) -> Optional[Serves]:
    if _shared(request):
        return None
    owner = invites.owner(_token(request))
    if owner is None:
        return Serves(-1)
    chats = frozenset(job.chat_id for job in await line.waiting() if job.chat_id < 0)
    inside = frozenset([chat for chat in chats if owner.telegram_id and await _telegram.is_member(chat, owner.telegram_id)])
    return Serves(owner.telegram_id, owner.player_id, inside)

CARD_KEEP = 300.0
CLAIM_WAIT_MOST = 25.0
_card_cache = TTLCache(maxsize=500, ttl=CARD_KEEP)

def _plain(value):
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)

async def _card_of(user, session, handle: Optional[str], viewer: int) -> dict:
    from services.profile_page import build_page_data

    data = await build_page_data(user, _osu, session, tg_handle=handle, viewer_tg_id=viewer)
    data["play_seconds"] = int(getattr(user, "play_time", 0) or 0)
    data["title_code"] = getattr(user, "active_title_code", None)
    return _plain(data)

FRIENDS_URL = "https://osu.ppy.sh/api/v2/friends"
LOOKUP_KEEP = 86400.0
_lookup_cache = TTLCache(maxsize=5000, ttl=LOOKUP_KEEP)
FRIENDS_KEEP = 90.0
_friends_cache = TTLCache(maxsize=500, ttl=FRIENDS_KEEP)

async def _scopes(owner: invites.Owner) -> Optional[str]:
    from sqlalchemy import or_, select

    from db.database import AsyncSessionFactory
    from db.models.oauth_token import OAuthToken

    mine = []
    if owner.telegram_id:
        mine.append(OAuthToken.telegram_id == owner.telegram_id)
    if owner.player_id is not None:
        mine.append(OAuthToken.player_id == owner.player_id)
    if not mine:
        return None
    async with AsyncSessionFactory() as session:
        row = (await session.execute(select(OAuthToken.scopes).where(or_(*mine)))).first()
    if row is None:
        return None
    return row[0] or ""

async def _osu_friends(token: str) -> Optional[list]:
    import aiohttp

    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "x-api-version": "20220705"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as client:
            async with client.get(FRIENDS_URL, headers=headers) as reply:
                if reply.status != 200:
                    logger.info("osu! answered %s for a friends list", reply.status)
                    return None
                return await reply.json()
    except Exception as exc:
        logger.warning("cannot ask osu! for friends: %s", exc)
        return None

THUMB_KEEP = 3600.0
_thumb_cache = TTLCache(maxsize=200, ttl=THUMB_KEEP)

CHAT_KEEP = 600.0
_chat_cache = TTLCache(maxsize=500, ttl=CHAT_KEEP)

def _etag_of(body: dict) -> str:
    steady = {key: value for key, value in body.items() if key != "at"}
    return '"' + hashlib.sha1(json.dumps(steady, sort_keys=True).encode()).hexdigest()[:24] + '"'

def telegram_ready() -> bool:
    return _telegram.ready()

def forget_memories() -> None:
    _chat_cache.clear()
    gathered.forget_holders()
    gathered.forget_gathered()
async def _who(request: web.Request) -> Optional[invites.Owner]:
    base = invites.owner(_token(request))
    if base is None or base.player_id is None:
        return base
    from db.database import AsyncSessionFactory
    from db.models.player import Player

    async with AsyncSessionFactory() as session:
        player = await session.get(Player, base.player_id)
    if player is None:
        return None
    return invites.Owner(int(player.telegram_id or 0), player.osu_username or base.name, player.id)

def _osu_sign_in() -> bool:
    from config.settings import OSU_CLIENT_ID, OSU_CLIENT_SECRET

    return bool(OSU_CLIENT_ID and OSU_CLIENT_SECRET)

def _worker(request: web.Request) -> str:
    return unquote(request.headers.get("X-Render-Worker", "")).strip()

def _address(request: web.Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        hops = [part.strip() for part in forwarded.split(",")]
        return hops[-min(TRUSTED_PROXY_HOPS, len(hops))] or "?"
    return request.remote or "?"

async def _json_object(request: web.Request) -> dict:
    try:
        said = await request.json()
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return {}
    return said if isinstance(said, dict) else {}

def _meta(request: web.Request) -> dict:
    raw = request.headers.get("X-Render-Meta")
    if not raw:
        return {}
    try:
        meta = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}

def _dimension(value) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return int(value) if 0 < value < 1 << 31 else None

def _key(request: web.Request) -> str:
    return f"{invites.digest(_token(request))[:16]}:{_worker(request)}"

def make_routes(queue: Optional[RenderQueue] = None, roster: Optional[Roster] = None) -> list[web.RouteDef]:
    line = queue if queue is not None else default_queue
    who = roster if roster is not None else default_roster

    async def guard(request: web.Request) -> Optional[web.Response]:
        if not _authorised(request):
            return web.json_response({"error": "unauthorised"}, status=401)
        if not _worker(request):
            return web.json_response({"error": "no worker name"}, status=400)
        attendance.touch(_token(request))
        return None

    def _seen(request: web.Request, *, build: Optional[str] = None, take: Optional[bool] = None) -> str:
        key = _key(request)
        owner = invites.owner(_token(request))
        who.hello(key, _worker(request)[:128], owner.telegram_id if owner else 0, build=build, take=take)
        return key

    async def _mine(request: web.Request):
        job = await line.get(request.match_info["job_id"])
        if job is None or job.worker != _key(request):
            return None
        return job

    async def hello(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        waiting = await line.waiting()
        upcoming = await line.upcoming_for(only_for=await _serves(request, line)) if waiting else []
        return web.json_response({
            "build": "",
            "agree": True,
            "reason": "",
            "waiting": len(waiting),
            "most": _max_send_bytes(),
            "upcoming": upcoming,
        })

    async def claim(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        said = await _json_object(request) if request.can_read_body else {}
        build = said.get("build") if isinstance(said.get("build"), str) else None
        take = said.get("take")
        take = bool(take) if isinstance(take, bool) else True
        key = _seen(request, build=build, take=take)
        if not take:
            return web.Response(status=204)
        told = said.get("rulesets")
        rulesets = frozenset({0} | {r for r in told if isinstance(r, int) and not isinstance(r, bool) and 0 <= r <= 3}) if isinstance(told, list) else frozenset({0})
<<<<<<< upstream
        wait = said.get("wait")
        wait = min(float(wait), CLAIM_WAIT_MOST) if isinstance(wait, (int, float)) and not isinstance(wait, bool) and wait > 0 else 0.0
        until = asyncio.get_running_loop().time() + wait
        serves = None
        while True:
            if request.transport is None or request.transport.is_closing():
                return web.Response(status=204)
            arrival = line.arrival()
            serves = await _serves(request, line)
            job = await line.claim(key, _worker(request)[:128], rulesets=rulesets, only_for=serves)
            left = until - asyncio.get_running_loop().time()
            if job is not None or left <= 0:
                break
            try:
                await asyncio.wait_for(arrival.wait(), left)
            except asyncio.TimeoutError:
                pass
=======
        scoped_chats = {
            job.worker_chat_id for job in line.waiting()
            if job.worker_chat_id is not None and job.ruleset in rulesets
        }
        worker_chats = set()
        if scoped_chats:
            owner = await _who(request)
            if owner and owner.telegram_id:
                who.hello(key, _worker(request)[:128], owner.telegram_id, take=take)
                for chat_id in scoped_chats:
                    if await members.is_member(_bot, chat_id, owner.telegram_id):
                        worker_chats.add(chat_id)
        job = line.claim(key, _worker(request)[:128], rulesets=rulesets, worker_chats=frozenset(worker_chats))
>>>>>>> changes
        if job is None:
            return web.Response(status=204)
        handed = job.handed()
        handed["most"] = APP_VIDEO_MOST if job.video_id is not None or job.in_app else _max_send_bytes()
        handed["upcoming"] = await line.upcoming_for(only_for=serves, exclude_md5=job.beatmap_md5)
        return web.json_response(handed)

    async def job_replay(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        job = await _mine(request)
        if job is None:
            return web.json_response({"error": "not yours"}, status=409)
        if not os.path.isfile(job.replay_path):
            return web.json_response({"error": "replay is gone"}, status=410)
        return web.FileResponse(job.replay_path)

    async def job_skin(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        job = await _mine(request)
        if job is None:
            return web.json_response({"error": "not yours"}, status=409)
        path = (job.skin or {}).get("path")
        if not path or not os.path.isfile(path):
            return web.json_response({"error": "no skin"}, status=404)
        return web.FileResponse(path)

    async def job_heartbeat(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        said = await _json_object(request)
        _seen(request)
        progress = said.get("progress")
        alive = await line.heartbeat(request.match_info["job_id"], _key(request), progress if isinstance(progress, dict) else None)
        return web.json_response({"yours": alive}, status=200 if alive else 409)

    async def job_result(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        key = _seen(request)
        job_id = request.match_info["job_id"]
        if not await line.heartbeat(job_id, key):
            return web.json_response({"error": "not yours"}, status=409)
        job = await line.get(job_id)
        maximum = APP_VIDEO_MOST if job is not None and (job.video_id is not None or job.in_app) else _max_send_bytes()
        try:
            path, written = await _spool(request, maximum, "render-result-")
        except ValueError:
            await line.give_back(job_id, key, "the video was too large to send")
            who.handed_back(key)
            return web.json_response({"error": "too large", "most": maximum}, status=413)
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)
        bad_video, probed_s = await asyncio.to_thread(
            verify.verify_video, path, job.replay_path if job is not None else None
        )
        if bad_video is not None:
            os.unlink(path)
            reason = "worker returned an invalid video" if bad_video == "not mp4" else bad_video
            await line.give_back(job_id, key, reason)
            who.handed_back(key)
            status = 400 if bad_video == "not mp4" else 422
            return web.json_response({"error": bad_video}, status=status)
        meta = _meta(request)
        if probed_s is not None and probed_s > 0:
            meta["duration"] = int(round(probed_s))
        if job is not None and (job.video_id is not None or job.in_app):
            from db.database import AsyncSessionFactory
            from db.models.player import Player
            from db.models.shared_video import SharedVideo
            from sqlalchemy import select

            try:
                async with AsyncSessionFactory() as session:
                    await app_storage.purge(session)
                    if job.video_id is not None:
                        video = await session.get(SharedVideo, job.video_id)
                    else:
                        player = (await session.execute(select(Player).where(Player.telegram_id == job.requester))).scalar_one_or_none()
                        if player is None or not os.path.isfile(job.replay_path):
                            os.unlink(path)
                            await line.give_back(job_id, key, "render source unavailable")
                            return web.json_response({"error": "render source unavailable"}, status=410)
                        with open(job.replay_path, "rb") as source:
                            replay_data = source.read()
                        replay_key = await app_storage.keep_replay(replay_data, SHARED_REPLAYS_DIR, SHARED_REPLAYS_STORAGE_MOST)
                        if replay_key is None:
                            os.unlink(path)
                            await line.give_back(job_id, key, "replay storage is full")
                            return web.json_response({"error": "replay storage is full"}, status=507)
                        owner = invites.Owner(job.requester, player.osu_username, player.id)
                        app_meta = dict(job.video_meta or {})
                        app_meta.update(meta)
                        app_meta["map_hash"] = job.beatmap_md5
                        app_meta["settings"] = job.settings or STANDARD
                        video = await videos.keep_app(session, owner, app_meta, written, job.skin)
                        video.replay_sha256 = replay_key
                        from db.models.shared_video import VideoDelivery

                        session.add(VideoDelivery(video_id=video.id, sender_id=player.id, recipient_id=player.id))
                    if video is None or video.kind != "app" or not await app_storage.store(session, video, path, written):
                        os.unlink(path)
                        if job.in_app and video is not None:
                            await session.rollback()
                            await session.delete(video)
                            await session.commit()
                        await line.give_back(job_id, key, "video storage is full")
                        return web.json_response({"error": "video storage is full"}, status=507)
            except Exception as exc:
                if os.path.exists(path):
                    os.unlink(path)
                logger.warning("app video result could not be stored: %s", exc)
                from services import incidents

                await incidents.note("farm", "store", f"{type(exc).__name__}: {exc}", telegram_id=job.requester or None,
                                     chat_id=job.chat_id or None, detail={"job": job.id, "title": job.title, "bytes": written}, error=exc)
                return web.json_response({"error": "video storage failed"}, status=500)
            if not await line.finish(job_id, key, {"bytes": written, "video": video.id}):
                return web.json_response({"error": "not yours"}, status=409)
            who.delivered(key)
            return web.json_response({"ok": True})
        if not await line.finish(job_id, key, {"path": path, "meta": meta, "bytes": written}):
            os.unlink(path)
            return web.json_response({"error": "not yours"}, status=409)
        who.delivered(key)
        return web.json_response({"ok": True})

    async def job_give_back(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        said = await _json_object(request)
        key = _seen(request)
        given = await line.give_back(request.match_info["job_id"], key, str(said.get("reason") or "no reason given")[:300])
        if given:
            who.handed_back(key)
        return web.json_response({"ok": given}, status=200 if given else 409)

    async def farm(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        mine = _key(request)
        busy = await line.rendering()
        workers = []
        for worker in who.here():
            job = busy.get(worker.key)
            state = "rendering" if job else ("ready" if worker.take else "resting")
            workers.append({
                "name": worker.name,
                "state": state,
                "delivered": worker.delivered,
                "handed_back": worker.handed_back,
                "mine": worker.key == mine,
                "progress": (job.progress or {}) if job else None,
            })
        waiting = await line.waiting()
        upcoming = await line.upcoming_for(only_for=await _serves(request, line)) if waiting else []
        return web.json_response({"waiting": len(waiting), "workers": workers, "upcoming": upcoming})

    async def pair(request: web.Request) -> web.Response:
        try:
            said = await request.json()
        except Exception:
            return web.json_response({"error": "bad request"}, status=400)
        if not isinstance(said, dict):
            return web.json_response({"error": "bad request"}, status=400)
        name = str(said.get("name") or "").strip()[:128]
        if not name:
            return web.json_response({"error": "no machine name"}, status=400)
        try:
            cores = max(0, int(said.get("cores") or 0))
        except (TypeError, ValueError):
            cores = 0
        machine = pairing.Machine(
            name=name,
            os=str(said.get("os") or "").strip()[:64],
            cores=cores,
            build=str(said.get("build") or "").strip()[:64],
        )
        code = await pairing.start(machine, _address(request))
        if code is None:
            return web.json_response({"error": "too many"}, status=429)
        return web.json_response({
            "code": invites.pretty(code),
            "expires_in": int(pairing.GOOD_FOR),
            "osu": _osu_sign_in(),
        })

    async def pair_osu(request: web.Request) -> web.Response:
        if not _osu_sign_in():
            return web.json_response({"error": "no osu! sign-in"}, status=404)
        state = await pairing.osu_state(request.match_info["code"])
        if state is None:
            return web.json_response({"error": "gone"}, status=404)
        from services.oauth.links import authorize_url

        raise web.HTTPFound(authorize_url(state))

    async def link_telegram(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None or owner.player_id is None:
            return web.json_response({"error": "no one"}, status=404)
        if owner.telegram_id:
            return web.json_response({"error": "linked"}, status=409)
        code = await pairing.ask_telegram(owner.player_id, owner.name, _address(request))
        if code is None:
            return web.json_response({"error": "too many"}, status=429)
        return web.json_response({"code": invites.pretty(code), "link": await pairing.link(code), "expires_in": int(pairing.GOOD_FOR)})

    async def pair_status(request: web.Request) -> web.Response:
        got = await pairing.collect(request.match_info["code"], _address(request))
        if got.status == pairing.THROTTLED:
            return web.json_response({"error": "too many"}, status=429)
        if got.status == pairing.GONE:
            return web.json_response({"status": pairing.GONE}, status=404)
        body = {"status": got.status}
        if got.token:
            body["token"] = got.token
            body["who"] = got.who
        return web.json_response(body)

    async def me(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        body = {"telegram_id": owner.telegram_id, "name": owner.name, "username": "", "avatar": False,
                "telegram": bool(owner.telegram_id), "player": owner.player_id}
        if _telegram.ready() and owner.telegram_id:
            try:
                chat = await _telegram.describe(owner.telegram_id)
                body["username"] = chat.username
                body["name"] = chat.name or owner.name
                body["avatar"] = chat.photo
            except Exception as exc:
                logger.warning("cannot describe %s: %s", owner.telegram_id, exc)
        return web.json_response(body)

    async def presence(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        token = _token(request)
        if invites.owner(token) is None:
            return web.json_response({"error": "no one"}, status=404)
        attendance.touch(token, keep=attendance.PRESENCE_BEAT_FOR)
        return web.json_response({"online": attendance.online()})

    async def me_avatar(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None or not _telegram.ready() or not owner.telegram_id:
            return web.json_response({"error": "no one"}, status=404)
        try:
            data = await _telegram.photo(owner.telegram_id)
            if data is None:
                return web.json_response({"error": "no photo"}, status=404)
        except Exception as exc:
            logger.warning("cannot fetch the photo of %s: %s", owner.telegram_id, exc)
            return web.json_response({"error": "no photo"}, status=404)
        return web.Response(body=data, content_type="image/jpeg")

    async def chats(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        if not owner.telegram_id:
            return web.json_response([])
        rows = [{"id": owner.telegram_id, "title": owner.name or "", "private": True, "photo": True}]
        seen = {owner.telegram_id}
        try:
            from sqlalchemy import select

            from db.database import AsyncSessionFactory
            from db.models import User

            async with AsyncSessionFactory() as session:
                found = await session.execute(
                    select(User.chat_id).where(User.telegram_id == owner.telegram_id).distinct()
                )
                where = [row[0] for row in found.all()]
        except Exception as exc:
            logger.warning("cannot read the chats of %s: %s", owner.telegram_id, exc)
            where = []
        for chat_id in where:
            if chat_id in seen:
                continue
            seen.add(chat_id)
            title = ""
            photo = False
            if _telegram.ready():
                try:
                    title, photo = await _chat_card(chat_id)
                    if not await _member(chat_id, owner.telegram_id):
                        continue
                except Exception as exc:
                    logger.info("chat %s is not reachable: %s", chat_id, exc)
                    continue
            rows.append({"id": chat_id, "title": title, "private": chat_id > 0, "photo": photo})
        return web.json_response(rows)

    async def _member(chat_id: int, telegram_id: int) -> bool:
        return await _telegram.is_member(chat_id, telegram_id)

    async def _chat_card(chat_id: int) -> tuple[str, bool]:
        kept = _chat_cache.get(chat_id)
        if kept is not None:
            return kept
        chat = await _telegram.describe(chat_id)
        card = (chat.title, chat.photo)
        _chat_cache[chat_id] = card
        return card

    async def chat_avatar(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None or not _telegram.ready():
            return web.json_response({"error": "no one"}, status=404)
        try:
            chat_id = int(request.match_info["chat_id"])
        except (TypeError, ValueError):
            return web.json_response({"error": "no chat"}, status=400)
        if chat_id != owner.telegram_id and not await _member(chat_id, owner.telegram_id):
            return web.json_response({"error": "not your chat"}, status=403)
        try:
            data = await _telegram.photo(chat_id)
            if data is None:
                return web.json_response({"error": "no photo"}, status=404)
        except Exception as exc:
            logger.info("no photo for chat %s: %s", chat_id, exc)
            return web.json_response({"error": "no photo"}, status=404)
        return web.Response(body=data, content_type="image/jpeg")

    async def _groups_of(telegram_id: int) -> list[int]:
        from sqlalchemy import select

        from db.database import AsyncSessionFactory
        from db.models import User

        async with AsyncSessionFactory() as session:
            found = await session.execute(
                select(User.chat_id).where(User.telegram_id == telegram_id, User.chat_id < 0).distinct()
            )
            return [row[0] for row in found.all()]

    async def _pinned(telegram_id: int) -> Optional[int]:
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            return await players.pinned_chat(session, telegram_id)

    async def _group_for(telegram_id: int, said: str) -> tuple[Optional[int], bool]:
        chat_id: Optional[int] = int(said) if said.lstrip("-").isdigit() else None
        if chat_id is None or chat_id > 0:
            pinned = await _pinned(telegram_id)
            if pinned is not None and await _member(pinned, telegram_id):
                return pinned, True
            for group in await _groups_of(telegram_id):
                if await _member(group, telegram_id):
                    return group, True
            return None, True
        return chat_id, await _member(chat_id, telegram_id)

    async def public_feed(request: web.Request) -> web.Response:
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            shared = await gathered.gather_server_shared(session, 0)
        body = {key: shared[key] for key in ("at", "week", "week_began", "live", "happened", "titles")}
        authors = {event["who"] for event in body["live"] + body["happened"]}
        body["people"] = [{key: person[key] for key in ("id", "osu_id", "name", "avatar") if key in person}
                          for person in shared["people"] if person["id"] in authors]
        return community_response(request, body)

    async def community(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        scope = request.query.get("scope", "").strip().lower()
        chat_id, allowed = await _group_for(owner.telegram_id, request.query.get("chat", "")) if owner.telegram_id else (None, True)
        if not allowed:
            return web.json_response({"error": "not your chat"}, status=403)

        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            if scope == "server":
                body = await gathered.gather_server_shared(session, owner.telegram_id, owner.player_id, chat_id=chat_id)
            elif chat_id is not None:
                body = await gathered.gather_shared(session, chat_id, owner.telegram_id)
            else:
                body = {
                    "chat": None, "week": 0, "people": [], "live": [], "happened": [],
                    "titles": gathered.titles_catalogue(), "title_holders": await gathered.held_titles(session), "at": None,
                }
            body["me"] = await gathered.own_kept(session, owner.telegram_id, chat_id) if owner.telegram_id else None
            if body["me"] is None and owner.player_id is not None:
                body["me"] = await players.one(session, owner.player_id, owner.telegram_id, me=owner.player_id)
        body["group"] = ""
        body["photo"] = False
        if chat_id is not None and _telegram.ready():
            try:
                body["group"], body["photo"] = await _chat_card(chat_id)
            except Exception as exc:
                logger.info("chat %s is not reachable: %s", chat_id, exc)
        return community_response(request, body)

    def community_response(request, body):
        text = json.dumps(body)
        tag = _etag_of(body)
        if request.headers.get("If-None-Match") == tag:
            return web.Response(status=304, headers={"ETag": tag})
        reply = web.Response(text=text, content_type="application/json", headers={"ETag": tag})
        reply.enable_compression()
        return reply

    async def map_board(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        said = request.match_info["beatmap"]
        if not said.isdigit():
            return web.json_response({"error": "no map"}, status=400)
        chat_id, allowed = await _group_for(owner.telegram_id, request.query.get("chat", ""))
        if not allowed:
            return web.json_response({"error": "not your chat"}, status=403)
        if chat_id is None:
            return web.json_response({"error": "no chat"}, status=404)

        from db.database import AsyncSessionFactory
        from services.render_farm import maps

        async with AsyncSessionFactory() as session:
            body = await maps.board(session, _osu, int(said), chat_id, owner.telegram_id, sync=request.query.get("sync", "1") != "0")
        return web.json_response(body)

    async def map_lookup(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        said = request.match_info["checksum"].lower()
        if len(said) != 32 or not all(letter in "0123456789abcdef" for letter in said):
            return web.json_response({"error": "no checksum"}, status=400)
        kept = _lookup_cache.get(said)
        if kept is not None:
            return web.json_response(kept)
        if _osu is None:
            return web.json_response({"error": "osu! is not reachable"}, status=503)
        try:
            found = await _osu.lookup_beatmap_by_checksum(said)
        except Exception as exc:
            logger.info("the map %s could not be looked up: %s", said, exc)
            found = None
        if not isinstance(found, dict) or not found.get("beatmapset_id"):
            return web.json_response({"error": "no map"}, status=404)
        beatmapset = found.get("beatmapset") or {}
        made = {"beatmapset_id": found["beatmapset_id"], "version": found.get("version") or "",
                "beatmapset": {"artist": beatmapset.get("artist") or "", "title": beatmapset.get("title") or ""}}
        _lookup_cache[said] = made
        return web.json_response(made)

    async def map_rivals(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        said = request.match_info["beatmap"]
        if not said.isdigit():
            return web.json_response({"error": "no map"}, status=400)
        chat_id, allowed = await _group_for(owner.telegram_id, "")
        from types import SimpleNamespace

        from services.render_farm import rivals as boards

        head = SimpleNamespace(mode=0, beatmap_md5=said)
        rivals = await boards.rivals_for(_osu, {"id": int(said)}, head, owner.telegram_id or 0, chat_id if allowed and chat_id else 0,
                                         request.query.get("board"))
        return web.json_response({"rivals": rivals})

    async def someone(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        chat_said, user_said = request.query.get("chat", ""), request.query.get("id", "")
        if not chat_said.lstrip("-").isdigit() or not user_said.isdigit():
            return web.json_response({"error": "no one"}, status=400)
        chat_id, user_id = int(chat_said), int(user_said)
        if chat_id > 0 or not await _member(chat_id, owner.telegram_id):
            return web.json_response({"error": "not your chat"}, status=403)

        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            body = await gathered.someone(session, user_id, chat_id, owner.telegram_id)
        if body is None:
            return web.json_response({"error": "no one"}, status=404)
        return web.json_response(body)

    async def share_card(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        if request.content_length is not None and request.content_length > gathered.APP_PROFILE_MOST:
            return web.json_response({"error": "too large"}, status=413)
        try:
            card = await request.json()
        except Exception:
            return web.json_response({"error": "not json"}, status=400)
        if not isinstance(card, dict):
            return web.json_response({"error": "not a card"}, status=400)

        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            try:
                kept = await gathered.keep_card(session, owner.telegram_id, card, player_id=owner.player_id)
            except ValueError:
                return web.json_response({"error": "too large"}, status=413)
        return web.json_response({"kept": kept})

    async def card(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        if _osu is None:
            return web.json_response({"error": "osu! is not reachable"}, status=503)
        said = request.query.get("chat", "")
        chat_id: Optional[int] = int(said) if said.lstrip("-").isdigit() else None
        card_owner = owner.telegram_id if owner.telegram_id else ("player", owner.player_id)
        key = (card_owner, chat_id)
        kept = _card_cache.get(key)
        if kept is not None:
            return web.json_response(kept)
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            user = await gathered.chosen(session, owner.telegram_id, chat_id) if owner.telegram_id else None
            if user is None and owner.player_id is not None:
                user = await videos.player_of(session, owner)
            if user is None:
                return web.json_response({"error": "not registered"}, status=404)
            handle = None
            if owner.telegram_id and _telegram.ready():
                try:
                    chat = await _telegram.describe(owner.telegram_id)
                    handle = f"@{chat.username}" if chat.username else None
                except Exception as exc:
                    logger.info("cannot learn the handle of %s: %s", owner.telegram_id, exc)
            try:
                body = await _card_of(user, session, handle, owner.telegram_id)
            except Exception as exc:
                logger.warning("the card of %s could not be gathered: %s", card_owner, exc)
                return web.json_response({"error": "no card"}, status=502)
        _card_cache[key] = body
        return web.json_response(body)

    async def played(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        from db.database import AsyncSessionFactory
        from tasks import live_tracker

        async with AsyncSessionFactory() as session:
            user = await gathered.chosen(session, owner.telegram_id) if owner.telegram_id else None
            if user is None and owner.player_id is not None:
                user = await videos.player_of(session, owner)
            if user is not None:
                from utils.timeutils import utcnow

                user.last_seen_at = utcnow()
                await session.commit()
        if user is None or not user.osu_user_id:
            return web.json_response({"error": "not registered"}, status=404)
        heard = live_tracker.nudge(int(user.osu_user_id))
        return web.json_response({"heard": heard}, status=202)

    async def witnessed_play(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        told = await _json_object(request)
        from db.database import AsyncSessionFactory
        from services.render_farm import witnessed
        from tasks import live_tracker

        async with AsyncSessionFactory() as session:
            player = await videos.player_of(session, owner)
            if player is None:
                return web.json_response({"error": "not registered"}, status=404)
            from utils.timeutils import utcnow

            player.last_seen_at = utcnow()
            verdict, row = await witnessed.keep(session, player.id, told)
            osu_user_id = player.osu_user_id
        if verdict == witnessed.BAD:
            return web.json_response({"error": "not a play"}, status=400)
        if verdict in (witnessed.TOO_SOON, witnessed.TOO_MANY):
            return web.json_response({"error": verdict}, status=429)
        if verdict == witnessed.KEPT:
            await witnessed.learn_soon(AsyncSessionFactory, _osu, row.id)
            gathered.forget_gathered()
            await events.hub.tell(None, "live")
            if osu_user_id and row.passed:
                live_tracker.nudge(int(osu_user_id))
        return web.json_response({"kept": verdict == witnessed.KEPT, "play": row.id if row is not None else None}, status=201 if verdict == witnessed.KEPT else 200)

<<<<<<< upstream
    async def witnessed_day(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        from db.database import AsyncSessionFactory
        from services.render_farm import witnessed

        start, end = witnessed.day_bounds(request.query.get("zone", ""))
        async with AsyncSessionFactory() as session:
            player = await videos.player_of(session, owner)
            if player is None:
                return web.json_response({"error": "not registered"}, status=404)
            body = await witnessed.day(session, player.id, start, end)
        return web.json_response(body)

    async def witnessed_send(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        if not _telegram.ready():
            return web.json_response({"error": "bot asleep"}, status=503)
        told = await _json_object(request)
        replay = str(told.get("replay") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{32}", replay):
            return web.json_response({"error": "no play"}, status=400)
        chat_id, allowed = await _group_for(owner.telegram_id, str(told.get("chat", "")))
        if not allowed:
            return web.json_response({"error": "not your chat"}, status=403)
        if chat_id is None:
            return web.json_response({"error": "no chat"}, status=404)
        from db.database import AsyncSessionFactory
        from sqlalchemy import select

        from db.models.witnessed_play import WitnessedPlay
        from services.image import card_renderer
        from services.image.render.recent import build_recent_card_data
        from services.render_farm import witnessed
        from utils.language import get_language

        async with AsyncSessionFactory() as session:
            player = await videos.player_of(session, owner)
            row = await session.scalar(select(WitnessedPlay).where(WitnessedPlay.player_id == player.id, WitnessedPlay.replay_hash == replay)) if player else None
            if player is None or row is None:
                return web.json_response({"error": "no play"}, status=404)
            name, osu_user_id = player.osu_username or "", player.osu_user_id
        raw = await witnessed.card_score(_osu, osu_user_id, row)
        lang = (await get_language(owner.telegram_id) or "en").lower()
        try:
            data = await build_recent_card_data(raw, username=name, player_id=int(osu_user_id or 0), lang=lang, card_mode="shared", client=_osu)
            png = (await card_renderer.generate_recent_card_async(data)).getvalue()
            await _telegram.send_photo(chat_id, png, "score.png")
        except Exception as exc:
            logger.warning("a witnessed play %s was not sent: %s", row.id, exc, exc_info=True)
            return web.json_response({"error": "not sent"}, status=502)
        title, _ = await _chat_card(chat_id)
        mods = "".join(mod.get("acronym", "") if isinstance(mod, dict) else str(mod) for mod in raw.get("mods") or [])
        return web.json_response({"chat": title, "title": " ".join(part for part in (row.title or "", f"[{row.version}]" if row.version else "") if part),
                                  "player": name, "mods": mods, "pp": float(raw.get("pp") or 0.0), "accuracy": round(float(raw.get("accuracy") or 0.0) * 100, 2),
                                  "grade": str(raw.get("rank") or row.rank or "F")})
=======
    async def send_witnessed_play(request: web.Request) -> web.Response:
        owner, bad = await asking(request)
        if bad:
            return bad
        if not owner.telegram_id or _bot is None:
            return web.json_response({"error": "Telegram unavailable"}, status=403)
        from sqlalchemy import select

        from db.database import AsyncSessionFactory
        from db.models.witnessed_play import WitnessedPlay
        from services.render_farm.witnessed import send_score_card
        from utils.tenant import get_dm_tenant

        told = await _json_object(request)
        replay_hash = told.get("replay")
        if not isinstance(replay_hash, str) or len(replay_hash) != 32:
            return web.json_response({"error": "bad replay"}, status=400)
        chat_id = told.get("chat")
        if chat_id is not None and (type(chat_id) is not int or not -(1 << 63) < chat_id < (1 << 63)):
            return web.json_response({"error": "bad chat"}, status=400)
        groups = await members.groups_of(owner.telegram_id)
        async with AsyncSessionFactory() as session:
            player = await videos.player_of(session, owner)
            if player is None:
                return web.json_response({"error": "not registered"}, status=404)
            row = await session.scalar(select(WitnessedPlay).where(
                WitnessedPlay.player_id == player.id, WitnessedPlay.replay_hash == replay_hash.lower(),
            ))
            if row is None:
                return web.json_response({"error": "no play"}, status=404)
            if chat_id is None:
                pinned = await get_dm_tenant(session, owner.telegram_id)
                for group in dict.fromkeys([player.pinned_chat_id, pinned, *groups]):
                    if group in groups and await _member(group, owner.telegram_id):
                        chat_id = group
                        break
                if chat_id is None:
                    return web.json_response({"error": "no group"}, status=403)
            if chat_id != owner.telegram_id and (chat_id not in groups or not await _member(chat_id, owner.telegram_id)):
                return web.json_response({"error": "no access to chat"}, status=403)
        try:
            result = await send_score_card(_bot, _osu, owner.telegram_id, chat_id, player, row)
        except Exception:
            logger.exception("Could not send witnessed play %s", row.id)
            return web.json_response({"error": "could not send play"}, status=502)
        return web.json_response(result)
>>>>>>> changes

    async def witness_session(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        said = await _json_object(request)
        from db.database import AsyncSessionFactory
        from services.render_farm import witness_sessions

        async with AsyncSessionFactory() as session:
            player = await videos.player_of(session, owner)
            if player is None:
                return web.json_response({"error": "not registered"}, status=404)
            verdict = await witness_sessions.keep(session, player, said)
            await session.commit()
        if verdict == witness_sessions.BAD:
            return web.json_response({"error": "not a session"}, status=400)
        return web.json_response({"kept": True}, status=200)

    async def local_history(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        said = await _json_object(request)
        from db.database import AsyncSessionFactory
        from services.render_farm import local_scores

        async with AsyncSessionFactory() as session:
            player = await videos.player_of(session, owner)
            if player is None:
                return web.json_response({"error": "not registered"}, status=404)
            verdict, kept = await local_scores.keep(session, player.id, said, name=player.osu_username)
        if verdict == local_scores.BAD:
            return web.json_response({"error": "not scores"}, status=400)
        if verdict == local_scores.TOO_MANY:
            return web.json_response({"error": verdict}, status=429)
        return web.json_response({"kept": kept}, status=200)

    async def wear_title(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        said = await _json_object(request)
        code = said.get("code")
        code = str(code) if code else None
        chat_id, allowed = await _group_for(owner.telegram_id, str(said.get("chat") or ""))
        if not allowed:
            return web.json_response({"error": "not your chat"}, status=403)
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            verdict = await gathered.wear(session, owner.telegram_id, chat_id, code, player_id=owner.player_id)
        if verdict == gathered.NOT_REGISTERED:
            return web.json_response({"error": "not registered"}, status=404)
        if verdict == gathered.NOT_UNLOCKED:
            return web.json_response({"error": "not unlocked"}, status=403)
        card_owner = owner.telegram_id if owner.telegram_id else ("player", owner.player_id)
        for key in ((card_owner, chat_id), (card_owner, None)):
            _card_cache.pop(key)
        return web.json_response({"title": code})

    async def friends(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        friends_key = owner.telegram_id or ("player", owner.player_id)
        kept = _friends_cache.get(friends_key)
        if kept is not None:
            return web.json_response({"friends": kept})
        scopes = await _scopes(owner)
        if scopes is None:
            return web.json_response({"need": "link"}, status=409)
        if "friends.read" not in scopes.split():
            return web.json_response({"need": "friends"}, status=409)
        from services.oauth.token_manager import token_of

        token = await token_of(owner)
        if not token:
            return web.json_response({"need": "link"}, status=409)
        raw = await _osu_friends(token)
        if raw is None:
            return web.json_response({"error": "osu! did not answer"}, status=502)
        listed = gathered.friends_from(raw)
        _friends_cache[friends_key] = listed
        return web.json_response({"friends": listed})

    async def every_player(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            online = [held.player_id for held in attendance.present() if held.player_id is not None]
            online_telegram = [held.telegram_id for held in attendance.present()]
            query = request.query.get("q", "")
            if query:
                body = await players.everyone(session, owner.telegram_id, query=query, signed=invites.linked_players(), me=owner.player_id,
                                              online=online, signed_telegram=invites.linked(), online_telegram=online_telegram)
            else:
                body = await players.everyone_kept(session, owner.telegram_id, signed=invites.linked_players(), me=owner.player_id,
                                                   online=online, signed_telegram=invites.linked(), online_telegram=online_telegram)
        return web.json_response(body)

    async def one_player(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        said = request.match_info.get("player_id", "")
        if not said.isdigit():
            return web.json_response({"error": "no one"}, status=400)
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            body = await players.one(session, int(said), owner.telegram_id, signed=invites.linked_players(), me=owner.player_id)
        if body is None:
            return web.json_response({"error": "no one"}, status=404)
        return web.json_response(body)

    async def pin_read(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            body = await players.pin_of(session, owner)
        return web.json_response(body)

    async def pin_write(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        said = str((await _json_object(request)).get("chat") or "")
        if not said.lstrip("-").isdigit() or int(said) >= 0:
            return web.json_response({"error": "no chat"}, status=400)
        chat_id = int(said)
        if not await _member(chat_id, owner.telegram_id):
            return web.json_response({"error": "not your chat"}, status=403)
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            verdict, body = await players.pin(session, owner, chat_id)
        status = {players.PINNED: 200, players.TOO_SOON: 409, players.NOT_REGISTERED: 404, players.NOT_THERE: 403}[verdict]
        if verdict != players.PINNED:
            body = {**body, "error": verdict}
        return web.json_response(body, status=status)

    async def donate_replay(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        try:
            path, _ = await _spool(request, RENDER_REPLAY_MOST, "donated-replay-")
        except ValueError:
            return web.json_response({"error": "too large", "most": RENDER_REPLAY_MOST}, status=413)
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)
        try:
            with open(path, "rb") as got:
                data = got.read()
        finally:
            os.unlink(path)
        if not donated.looks_like_replay(data):
            return web.json_response({"error": "not a replay"}, status=400)
        try:
            known = donated.keep(data, owner.telegram_id)
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)
        if known is None:
            return web.json_response({"error": "full"}, status=507)
        return web.json_response({"ok": True, "known": known})

    async def send(request: web.Request) -> web.Response:
        bad = await guard(request)
        if bad:
            return bad
        owner = await _who(request)
        if owner is None:
            return web.json_response({"error": "no one"}, status=404)
        if not _telegram.ready():
            return web.json_response({"error": "bot asleep"}, status=503)
        if not owner.telegram_id:
            return web.json_response({"error": "no telegram"}, status=409)
        try:
            path, written = await _spool(request, _max_send_bytes(), "render-send-")
        except ValueError:
            return web.json_response({"error": "too large", "most": _max_send_bytes()}, status=413)
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)
        meta = _meta(request)
        caption = str(meta.get("caption", ""))[:1024]
        where = meta.get("chat")
        where = int(where) if isinstance(where, (int, str)) and str(where).lstrip("-").isdigit() else owner.telegram_id
        if where != owner.telegram_id and not await _member(where, owner.telegram_id):
            os.unlink(path)
            return web.json_response({"error": "not your chat"}, status=403)
        filename = os.path.basename(str(meta.get("name") or "")).strip()[:128] or "render.mp4"
        try:
            sent = await _telegram.send_video(
                where,
                path,
                filename,
                caption=caption or None,
                width=_dimension(meta.get("width")),
                height=_dimension(meta.get("height")),
                duration=_dimension(meta.get("duration")),
            )
        except Exception as exc:
            logger.warning("sending a video to %s failed: %s", where, exc)
            return web.json_response({"error": str(exc)}, status=502)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        logger.info("a video of %d bytes went to %s", written, where)
        body = {"ok": True, "message_id": sent.message_id}
        kind, media = sent.kind, sent.media
        if media is not None:
            from db.database import AsyncSessionFactory

            try:
                async with AsyncSessionFactory() as session:
                    body["video"] = await videos.keep(session, owner.telegram_id, kind, media, meta)
            except Exception as exc:
                logger.warning("the video sent to %s was not remembered: %s", where, exc)
        return web.json_response(body)

    async def app_video(request: web.Request) -> web.Response:
        owner, bad = await asking(request)
        if bad:
            return bad
        if owner.player_id is None:
            await _drained(request, APP_VIDEO_MOST)
            return web.json_response({"error": "not registered"}, status=403)
        meta = _meta(request)
        if not videos.described(meta)["map_hash"]:
            await _drained(request, APP_VIDEO_MOST)
            return web.json_response({"error": "no map hash"}, status=400)
        try:
            path, written = await _spool(request, APP_VIDEO_MOST, "app-video-")
        except ValueError:
            return web.json_response({"error": "too large", "most": APP_VIDEO_MOST}, status=413)
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)
        if written < 12:
            os.unlink(path)
            return web.json_response({"error": "empty video"}, status=400)
        with open(path, "rb") as source:
            header = source.read(12)
        if header[4:8] != b"ftyp":
            os.unlink(path)
            return web.json_response({"error": "not mp4"}, status=400)
        from db.database import AsyncSessionFactory
        from db.models.shared_video import SharedVideo

        try:
            skin = await skins.chosen_for(owner.telegram_id) if owner.telegram_id else None
            async with AsyncSessionFactory() as session:
                await app_storage.purge(session)
                video = await videos.keep_app(session, owner, meta, written, skin)
                if not await app_storage.store(session, video, path, written):
                    await session.delete(video)
                    await session.commit()
                    os.unlink(path)
                    return web.json_response({"error": "video storage is full"}, status=507)
        except Exception as exc:
            if os.path.exists(path):
                os.unlink(path)
            logger.warning("app video upload failed: %s", exc)
            return web.json_response({"error": "video storage failed"}, status=500)
        return web.json_response({"ok": True, "video": video.id})

    async def asking(request: web.Request):
        bad = await guard(request)
        if bad:
            return None, bad
        owner = await _who(request)
        if owner is None:
            return None, web.json_response({"error": "no one"}, status=404)
        return owner, None

    def numbered(request: web.Request, name: str) -> Optional[int]:
        said = request.match_info.get(name, "")
        return int(said) if said.isdigit() else None

    async def video_receivers(request: web.Request) -> web.Response:
        owner, bad = await asking(request)
        if bad:
            return bad
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            people = await videos.receivers(session, owner, invites.linked(), invites.linked_players())
        if people is None:
            return web.json_response({"error": "not registered"}, status=404)
        return web.json_response({"people": people})

    async def app_video_state(request: web.Request) -> web.Response:
        owner, bad = await asking(request)
        if bad:
            return bad
        video_id = numbered(request, "video")
        if video_id is None:
            return web.json_response({"error": "no video"}, status=400)
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            video = await videos.owned(session, owner, video_id)
            if video is None or video.kind != "app" or not app_storage.available(video):
                return web.json_response({"error": "video unavailable"}, status=404)
            return web.json_response({"ready": True})

    async def video_replay(request: web.Request) -> web.Response:
        owner, bad = await asking(request)
        if bad:
            return bad
        video_id = numbered(request, "video")
        if video_id is None:
            return web.json_response({"error": "no video"}, status=400)
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            video = await videos.owned(session, owner, video_id)
            if video is None:
                return web.json_response({"error": "no video"}, status=404)
        try:
            path, _ = await _spool(request, RENDER_REPLAY_MOST, "shared-replay-")
        except ValueError:
            return web.json_response({"error": "too large", "most": RENDER_REPLAY_MOST}, status=413)
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)
        try:
            with open(path, "rb") as got:
                data = got.read()
        finally:
            os.unlink(path)
        if not donated.looks_like_replay(data):
            return web.json_response({"error": "not a replay"}, status=400)
        try:
            if video.kind == "app":
                known = await app_storage.keep_replay(data, SHARED_REPLAYS_DIR, SHARED_REPLAYS_STORAGE_MOST)
            else:
                known = donated.keep(data, owner.telegram_id, folder=SHARED_REPLAYS_DIR, most=SHARED_REPLAYS_STORAGE_MOST)
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)
        if known is None:
            return web.json_response({"error": "full"}, status=507)
        async with AsyncSessionFactory() as session:
            await videos.attach_replay(session, owner, video_id, hashlib.md5(data).hexdigest(), known if video.kind == "app" else None)
        return web.json_response({"ok": True})

    async def video_share(request: web.Request) -> web.Response:
        owner, bad = await asking(request)
        if bad:
            return bad
        video_id = numbered(request, "video")
        to = (await _json_object(request)).get("to")
        if video_id is None or not isinstance(to, list):
            return web.json_response({"error": "bad request"}, status=400)
        chosen = [item for item in to if isinstance(item, int) and not isinstance(item, bool)]
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            video = await videos.owned(session, owner, video_id)
            if video is not None and video.kind == "app":
                replay_path = app_storage.replay_path(video, SHARED_REPLAYS_DIR)
                if replay_path is None or not replay_path.is_file():
                    return web.json_response({"error": "replay required"}, status=409)
                if not app_storage.available(video):
                    return web.json_response({"error": "video expired"}, status=410)
            body = await videos.share(session, owner, video_id, chosen, invites.linked(), invites.linked_players())
        if body is None:
            return web.json_response({"error": "no video"}, status=404)
        return web.json_response(body)

    async def inbox(request: web.Request) -> web.Response:
        owner, bad = await asking(request)
        if bad:
            return bad
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            return web.json_response(await videos.inbox(session, owner))

    async def inbox_accept(request: web.Request) -> web.Response:
        owner, bad = await asking(request)
        if bad:
            return bad
        said = (await _json_object(request)).get("from")
        if said not in videos.ACCEPTS:
            return web.json_response({"error": "bad request"}, status=400)
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            kept = await videos.accept(session, owner, said)
        if kept is None:
            return web.json_response({"error": "not registered"}, status=404)
        return web.json_response({"accept": kept})

    async def taken(request: web.Request):
        owner, bad = await asking(request)
        if bad:
            return None, bad
        delivery_id = numbered(request, "delivery")
        if delivery_id is None:
            return None, web.json_response({"error": "no video"}, status=400)
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            found = await videos.received(session, owner, delivery_id)
        if found is None:
            return None, web.json_response({"error": "no video"}, status=404)
        return (owner, *found), None

    async def inbox_restore_state(request: web.Request) -> web.Response:
        found, bad = await taken(request)
        if bad:
            return bad
        _, _, video, _ = found
        if video.kind != "app":
            return web.json_response({"state": "ready"})
        if app_storage.available(video):
            return web.json_response({"state": "ready"})
        job = await line.for_video(video.id)
        return web.json_response({"state": "rendering" if job else "expired"})

    async def inbox_restore(request: web.Request) -> web.Response:
        found, bad = await taken(request)
        if bad:
            return bad
        owner, _, video, _ = found
        if video.kind != "app":
            return web.json_response({"error": "not an app video"}, status=409)
        if app_storage.available(video):
            return web.json_response({"state": "ready"})
        if await line.for_video(video.id):
            return web.json_response({"state": "rendering"})
        replay_path = app_storage.replay_path(video, SHARED_REPLAYS_DIR)
        if replay_path is None or not replay_path.is_file() or not video.map_hash:
            return web.json_response({"error": "render source unavailable"}, status=410)
        settings = dict(STANDARD)
        try:
            look = json.loads(video.settings) if video.settings else {}
        except (ValueError, TypeError):
            look = {}
        if isinstance(look, dict):
            for name, lower, upper in (("width", 640, 3840), ("height", 360, 2160), ("fps", 24, 240)):
                value = look.get(name)
                if type(value) is int:
                    settings[name] = max(lower, min(upper, value))
            for name in ("music", "hitsounds"):
                value = look.get(name)
                if type(value) in (int, float) and math.isfinite(value):
                    settings[name] = max(0.0, min(1.0, float(value)))
            if isinstance(look.get("play"), dict):
                play = {}
                for name in ("hud", "cursor_grows", "map_sounds", "skin_sounds", "snaking", "hit_lighting",
                             "cursor_trail", "key_overlay", "error_meter", "unstable_rate", "show_300",
                             "storyboard", "map_video"):
                    if type(look["play"].get(name)) is bool:
                        play[name] = look["play"][name]
                for name, maximum in (("dim", 100), ("blur", 100), ("cursor_size", 1000), ("meter_size", 1000)):
                    value = look["play"].get(name)
                    if type(value) is int:
                        play[name] = max(0, min(maximum, value))
                settings["play"] = play
        skin = skins.described(video.skin_name, video.owner) if video.skin_name else None
        if skin is not None and skin.get("hash") != video.skin_hash:
            skin = None
        await line.offer(str(replay_path), videos.caption(video, None) or "Shared video", beatmap_md5=video.map_hash,
                   skin=skin, requester=video.owner, video_id=video.id, settings=settings,
                   requester_player=video.owner_player_id)
        return web.json_response({"state": "rendering"}, status=202)

    async def inbox_thumb(request: web.Request) -> web.Response:
        found, bad = await taken(request)
        if bad:
            return bad
        _, _, video, _ = found
        if not video.thumb_id or not _telegram.ready():
            return web.json_response({"error": "no picture"}, status=404)
        data = _thumb_cache.get(video.id)
        if data is None:
            try:
                data = await _telegram.small(video.thumb_id)
            except Exception as exc:
                logger.info("no picture for video %s: %s", video.id, exc)
                return web.json_response({"error": "no picture"}, status=404)
            _thumb_cache[video.id] = data
        return web.Response(body=data, content_type="image/jpeg")

    async def inbox_video(request: web.Request) -> web.StreamResponse:
        found, bad = await taken(request)
        if bad:
            return bad
        _, _, video, _ = found
        if video.kind == "app":
            if not app_storage.available(video):
                return web.json_response({"error": "video expired"}, status=410)
            return web.FileResponse(app_storage.path_for(video.id), headers={"Content-Type": "video/mp4", "X-Content-SHA256": video.storage_hash or ""})
        if not _telegram.ready():
            return web.json_response({"error": "bot asleep"}, status=503)
        key = video.file_unique_id or video.file_id
        try:
            fetched = await _telegram.fetch(video.file_id, key)
        except Exception as exc:
            logger.warning("telegram did not give video %s: %s", video.id, exc)
            return web.json_response({"error": "telegram did not answer"}, status=502)
        size = fetched.size or video.size or 0
        reply = web.StreamResponse(headers={"Content-Type": "video/mp4"})
        if size:
            reply.content_length = int(size)
        try:
            await reply.prepare(request)
            async for chunk in fetched.chunks(_CHUNK):
                await reply.write(chunk)
            await reply.write_eof()
        except (ConnectionError, asyncio.CancelledError):
            raise
        except Exception as exc:
            logger.warning("video %s stopped half way: %s", video.id, exc)
        finally:
            await asyncio.shield(fetched.release())
        return reply

    async def inbox_replay(request: web.Request) -> web.StreamResponse:
        found, bad = await taken(request)
        if bad:
            return bad
        _, _, video, _ = found
        path = app_storage.replay_path(video, SHARED_REPLAYS_DIR)
        if path is None or not path.is_file():
            return web.json_response({"error": "no replay"}, status=404)
        return web.FileResponse(path)

    async def inbox_telegram(request: web.Request) -> web.Response:
        found, bad = await taken(request)
        if bad:
            return bad
        owner, _, video, sender = found
        if video.kind == "app":
            return web.json_response({"error": "only in app"}, status=404)
        if not _telegram.ready():
            return web.json_response({"error": "bot asleep"}, status=503)
        if not owner.telegram_id:
            return web.json_response({"error": "no telegram"}, status=409)
        try:
            sent = await _telegram.pass_on(owner.telegram_id, video.kind, video.file_id, videos.caption(video, sender) or None)
        except Exception as exc:
            logger.warning("passing video %s to %s failed: %s", video.id, owner.telegram_id, exc)
            return web.json_response({"error": str(exc)}, status=502)
        return web.json_response({"ok": True, "message_id": sent.message_id})

    async def inbox_seen(request: web.Request) -> web.Response:
        owner, bad = await asking(request)
        if bad:
            return bad
        delivery_id = numbered(request, "delivery")
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            done = delivery_id is not None and await videos.seen(session, owner, delivery_id)
        return web.json_response({"ok": done}, status=200 if done else 404)

    async def inbox_drop(request: web.Request) -> web.Response:
        owner, bad = await asking(request)
        if bad:
            return bad
        delivery_id = numbered(request, "delivery")
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            done = delivery_id is not None and await videos.drop(session, owner, delivery_id)
        return web.json_response({"ok": done}, status=200 if done else 404)

    async def replays_state(request: web.Request) -> web.Response:
        owner, bad = await asking(request)
        if bad:
            return bad
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            body = await replays.state(session, owner)
        if body is None:
            return web.json_response({"error": "not registered"}, status=404)
        return web.json_response(body)

    async def replays_switch(request: web.Request) -> web.Response:
        owner, bad = await asking(request)
        if bad:
            return bad
        on = (await _json_object(request)).get("on")
        if not isinstance(on, bool):
            return web.json_response({"error": "bad request"}, status=400)
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            body = await replays.switch(session, owner, on)
        if body is None:
            return web.json_response({"error": "not registered"}, status=404)
        return web.json_response(body)

    async def replay_share(request: web.Request) -> web.Response:
        owner, bad = await asking(request)
        if bad:
            return bad
        try:
            path, _ = await _spool(request, RENDER_REPLAY_MOST, "player-replay-")
        except ValueError:
            return web.json_response({"error": "too large", "most": RENDER_REPLAY_MOST}, status=413)
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)
        try:
            with open(path, "rb") as got:
                data = got.read()
        finally:
            os.unlink(path)
        from db.database import AsyncSessionFactory

        try:
            async with AsyncSessionFactory() as session:
                verdict = await replays.keep(session, owner, data, _meta(request), osu=_osu)
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)
        status = {
            replays.KEPT: 200, replays.KNOWN: 200, replays.NOT_REGISTERED: 404, replays.NOT_SHARING: 409,
            replays.NOT_A_REPLAY: 400, replays.NOT_YOURS: 403, replays.FULL: 507,
        }[verdict]
        if status != 200:
            return web.json_response({"error": verdict}, status=status)
        return web.json_response({"ok": True, "known": verdict == replays.KNOWN})

    async def replays_listed(request: web.Request) -> web.Response:
        owner, bad = await asking(request)
        if bad:
            return bad
        scope = replays.ALL if request.query.get("scope") == replays.ALL else replays.CHAT
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            body = await replays.listed(session, owner, scope)
        if body is None:
            return web.json_response({"error": "not registered"}, status=404)
        return web.json_response(body)

    async def replay_file(request: web.Request) -> web.StreamResponse:
        owner, bad = await asking(request)
        if bad:
            return bad
        said = request.match_info.get("hash", "").lower()
        if len(said) != 32 or not all(c in "0123456789abcdef" for c in said):
            return web.json_response({"error": "no replay"}, status=400)
        from db.database import AsyncSessionFactory

        async with AsyncSessionFactory() as session:
            allowed = await replays.readable(session, owner, said)
        path = replays.path_of(said)
        if not allowed or not os.path.isfile(path):
            return web.json_response({"error": "no replay"}, status=404)
        return web.FileResponse(path)

    return [
        web.post("/render/pair", pair),
        web.get("/render/pair/{code}", pair_status),
        web.get("/render/pair/{code}/osu", pair_osu),
        web.post("/render/me/telegram", link_telegram),
        web.get("/render/hello", hello),
        web.get("/render/me", me),
        web.get("/render/me/avatar", me_avatar),
        web.get("/render/me/chats", chats),
        web.get("/render/chat/{chat_id}/avatar", chat_avatar),
        web.get("/render/community", community),
        web.get("/render/community/feed", public_feed),
        web.get("/render/community/person", someone),
        web.get("/render/maps/{beatmap}/board", map_board),
        web.get("/render/maps/{beatmap}/rivals", map_rivals),
        web.get("/render/maps/lookup/{checksum}", map_lookup),
        web.post("/render/me/profile", share_card),
        web.post("/render/me/title", wear_title),
        web.post("/render/me/played", played),
        web.post("/render/me/presence", presence),
        web.post("/render/me/play", witnessed_play),
<<<<<<< upstream
        web.get("/render/me/day", witnessed_day),
        web.post("/render/me/play/send", witnessed_send),
=======
        web.post("/render/me/play/send", send_witnessed_play),
>>>>>>> changes
        web.post("/render/me/session", witness_session),
        web.post("/render/me/history", local_history),
        web.get("/render/me/friends", friends),
        web.get("/render/me/card", card),
        web.post("/render/send", send),
        web.post("/render/videos", app_video),
        web.get("/render/videos/receivers", video_receivers),
        web.get("/render/videos/{video}", app_video_state),
        web.put("/render/videos/{video}/replay", video_replay),
        web.post("/render/videos/{video}/share", video_share),
        web.get("/render/me/inbox", inbox),
        web.post("/render/me/accept", inbox_accept),
        web.get("/render/inbox/{delivery}/thumb", inbox_thumb),
        web.get("/render/inbox/{delivery}/video", inbox_video),
        web.get("/render/inbox/{delivery}/restore", inbox_restore_state),
        web.post("/render/inbox/{delivery}/restore", inbox_restore),
        web.get("/render/inbox/{delivery}/replay", inbox_replay),
        web.post("/render/inbox/{delivery}/telegram", inbox_telegram),
        web.post("/render/inbox/{delivery}/seen", inbox_seen),
        web.delete("/render/inbox/{delivery}", inbox_drop),
        web.get("/render/me/replays", replays_state),
        web.post("/render/me/replays", replays_switch),
        web.post("/render/replays", replay_share),
        web.get("/render/replays", replays_listed),
        web.get("/render/replays/{hash}", replay_file),
        web.post("/render/me/replay", donate_replay),
        web.get("/render/players", every_player),
        web.get("/render/players/{player_id}", one_player),
        web.get("/render/me/pin", pin_read),
        web.post("/render/me/pin", pin_write),
        web.post("/render/claim", claim),
        web.get("/render/job/{job_id}/replay", job_replay),
        web.get("/render/job/{job_id}/skin", job_skin),
        web.post("/render/job/{job_id}/heartbeat", job_heartbeat),
        web.post("/render/job/{job_id}/result", job_result),
        web.post("/render/job/{job_id}/give-back", job_give_back),
        web.get("/render/farm", farm),
    ] + [events.socket_route(guard)] + _duel_routes(guard) + publications.routes(guard, _who) + billing.routes(guard, _who) + suggestions.routes(guard, lambda: _osu) + channels.routes(guard)

def _sessions():
    from db.database import AsyncSessionFactory

    return AsyncSessionFactory

async def _linked(request):
    owner = await _who(request)
    if owner is None or owner.player_id is not None or not owner.telegram_id:
        return owner
    from sqlalchemy import select
    from db.models.player import Player

    async with _sessions()() as session:
        player = await session.scalar(select(Player).where(Player.telegram_id == owner.telegram_id))
        if player is None:
            return owner
        return invites.Owner(int(player.telegram_id), player.osu_username or owner.name, player.id)

def _duel_routes(guard) -> list[web.RouteDef]:
    from services.duels import http as duel_http

    return duel_http.routes(guard, _linked, _sessions, lambda: _osu)

COMPRESSED_FROM = 1024

@web.middleware
async def compressed(request: web.Request, handler):
    response = await handler(request)
    if (type(response) is web.Response and isinstance(response.body, (bytes, bytearray)) and len(response.body) >= COMPRESSED_FROM
            and response.content_type == "application/json" and "Content-Encoding" not in response.headers):
        response.enable_compression()
    return response

def install(app: web.Application) -> bool:
    if not RENDER_WORKER_TOKEN:
        logger.info("no RENDER_WORKER_TOKEN: renders stay on this host")
        return False
    app.middlewares.append(compressed)
    app.add_routes(make_routes())
    app.cleanup_ctx.append(_video_cleanup)
    logger.info("render worker endpoints ready")
    return True

async def _video_cleanup(app: web.Application):
    from db.database import AsyncSessionFactory

    async def run():
        while True:
            try:
                async with AsyncSessionFactory() as session:
                    await app_storage.purge(session)
            except Exception as exc:
                logger.warning("app video cleanup failed: %s", exc)
            await asyncio.sleep(900)

    task = asyncio.create_task(run())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
