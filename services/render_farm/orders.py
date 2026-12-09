import asyncio
import os
import shutil
import tempfile
from collections import Counter
from time import monotonic
from typing import Any, Optional

from aiogram import Bot, types
from sqlalchemy import select

from config import settings
from db.database import AsyncSessionFactory
from db.models.player import Player
from services import incidents
from services.render_farm import app_storage, invites, members, skins
from services.render_farm.queue import STANDARD, Job, State, queue
from services.render_farm.rivals import rivals_for
from services.render_farm.roster import roster
from utils.i18n import t
from utils.logger import get_logger
from utils.osr import Header, header
from utils.tenant import get_dm_tenant

logger = get_logger("services.render_farm.orders")

TICK = 2.0
EDIT_EVERY = 4.0
_receiving = Counter()
_following: set[str] = set()

def _clock(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    return f"{seconds // 60}:{seconds % 60:02d}"

def title_of(head: Header, beatmap: Optional[dict[str, Any]]) -> tuple[str, Optional[int]]:
    if not beatmap:
        return (head.player or "?"), None
    beatmapset = beatmap.get("beatmapset") or {}
    artist = str(beatmapset.get("artist") or "").strip()
    name = str(beatmapset.get("title") or "").strip()
    version = str(beatmap.get("version") or "").strip()
    song = " - ".join(part for part in (artist, name) if part)
    if version:
        song = f"{song} [{version}]" if song else f"[{version}]"
    set_id = beatmap.get("beatmapset_id") or beatmapset.get("id")
    player = head.player or "?"
    return (f"{player} — {song}" if song else player), (int(set_id) if str(set_id or "").isdigit() else None)

<<<<<<< upstream
async def status_of(job: Job, lang: str) -> str:
=======
async def status_of(job: Job, lang: str, bot: Bot) -> str:
>>>>>>> changes
    if job.state is State.CLAIMED:
        progress = job.progress or {}
        total = int(progress.get("total") or 0)
        done = int(progress.get("done") or 0)
        stage = str(progress.get("stage") or "")
        worker = job.worker_name or "?"
        if stage == "sending":
            return t("farm.sending", lang, title=job.title, worker=worker)
        if stage == "polishing":
            return t("farm.polishing", lang, title=job.title, worker=worker)
        if total > 0 and stage == "drawing":
            share = min(100, int(done * 100 / total))
            left = float(progress.get("seconds_left") or 0.0)
<<<<<<< upstream
            return t("farm.drawing", lang, title=job.title, worker=worker, share=share, left=_clock(left))
        return t("farm.preparing", lang, title=job.title, worker=worker)
    workers = await roster.taking_anywhere()
=======
            return t("farm.drawing", lang, title=job.title, worker=job.worker_name or "?", share=share, left=_clock(left))
        return t("farm.preparing", lang, title=job.title, worker=job.worker_name or "?")
    if job.worker_chat_id is None:
        workers = roster.taking()
    else:
        owners = {worker.owner for worker in roster.here() if worker.take and worker.owner}
        eligible = {owner for owner in owners if await members.is_member(bot, job.worker_chat_id, owner)}
        workers = sum(1 for worker in roster.here() if worker.take and worker.owner in eligible)
>>>>>>> changes
    if workers == 0:
        return t("farm.waiting_alone", lang, title=job.title, minutes=int(settings.RENDER_GIVE_UP // 60))
    return t("farm.waiting", lang, title=job.title, ahead=await queue.ahead_of(job), workers=workers)

HOUSE_SKINS = frozenset({"1984"})

def render_settings(skin: Optional[dict[str, Any]], telegram_id: Optional[int] = None) -> dict[str, Any]:
    house = skin is None or str(skin.get("name") or "").casefold() in HOUSE_SKINS
    play = {**STANDARD["play"], "map_sounds": house}
    if telegram_id:
        hud = skins.hud_for(telegram_id)
        play["pp_counter"] = hud["pp_counter"]
        play["strain_graph"] = hud["strain_graph"]
        play["leaderboard"] = skins.board_for(telegram_id) != "off"
    return {**STANDARD, "play": play}

def _chat_of(message) -> Optional[int]:
    return getattr(getattr(message, "chat", None), "id", None)

def _with_code(text: str, code: str, lang: str) -> str:
    return text + t("farm.code", lang, code=code)

async def refuse(message, person, lang: str, key: str, stage: str, reason: str, *, detail: Optional[dict] = None,
                 error: Optional[BaseException] = None, shown: bool = True, **words) -> str:
    code = await incidents.note("farm", stage, reason, telegram_id=getattr(person, "id", None), chat_id=_chat_of(message),
                                detail=detail, error=error)
    text = t(key, lang, **words)
    await message.reply(_with_code(text, code, lang) if shown else text)
    return code

def _described(document) -> dict[str, Any]:
    return {"file": getattr(document, "file_name", None), "size": getattr(document, "file_size", None)}

async def take(bot: Bot, message: types.Message, lang: str, osu_api_client=None) -> None:
    person = message.from_user
    document = message.document
    if person is None or document is None:
        return
    if document.file_size and document.file_size > settings.RENDER_REPLAY_MOST:
        await refuse(message, person, lang, "farm.too_big", "intake", "too big", detail=_described(document), shown=False)
        return

    async def fetch(path: str) -> bool:
        await bot.download(document, destination=path)
        return True

    await order(bot, message, person, fetch, lang, osu_api_client, detail=_described(document))

async def order(bot: Bot, message: types.Message, person: types.User, fetch, lang: str, osu_api_client=None, missing: str = "farm.unreadable",
                detail: Optional[dict[str, Any]] = None) -> None:
    if await queue.open_for(person.id) + _receiving[person.id] >= settings.RENDER_ORDERS_EACH:
        await refuse(message, person, lang, "farm.too_many", "intake", "too many in the queue", detail=detail, shown=False,
                     n=settings.RENDER_ORDERS_EACH)
        return
    _receiving[person.id] += 1
    try:
        await _order(bot, message, person, fetch, lang, osu_api_client, missing, dict(detail or {}))
    except Exception as exc:
        logger.exception("an order from %s broke", person.id)
        try:
            await refuse(message, person, lang, "farm.broken", "order", f"{type(exc).__name__}: {exc}", detail=detail, error=exc)
        except Exception as again:
            logger.warning("could not tell %s that the order broke: %s", person.id, again)
    finally:
        _receiving[person.id] -= 1
        if not _receiving[person.id]:
            del _receiving[person.id]

<<<<<<< upstream
async def _order(bot: Bot, message: types.Message, person: types.User, fetch, lang: str, osu_api_client=None, missing: str = "farm.unreadable",
                 detail: Optional[dict[str, Any]] = None) -> None:
    detail = detail if detail is not None else {}
    detail["chat_type"] = message.chat.type
    if message.chat.type == "private" and not await members.shares_a_group(bot, person.id):
        await refuse(message, person, lang, "farm.members_only", "intake", "shares no group with the bot", detail=detail)
        return
=======
async def _order(bot: Bot, message: types.Message, person: types.User, fetch, lang: str, osu_api_client=None, missing: str = "farm.unreadable") -> None:
    worker_chat_id = None
>>>>>>> changes
    async with AsyncSessionFactory() as session:
        if message.chat.type == "private":
            worker_chat_id = await get_dm_tenant(session, person.id)
            if worker_chat_id is None:
                await message.reply(t("farm.pick_group", lang))
                return
            if not await members.is_member(bot, worker_chat_id, bot.id) or not await members.is_member(bot, worker_chat_id, person.id):
                await message.reply(t("farm.pick_group", lang))
                return
        player = (await session.execute(select(Player.id).where(Player.telegram_id == person.id))).scalar_one_or_none()
    in_app = player is not None and (person.id in invites.linked() or player in invites.linked_players())
    os.makedirs(settings.RENDER_ORDERS_DIR, exist_ok=True)
    workdir = tempfile.mkdtemp(prefix="order-", dir=settings.RENDER_ORDERS_DIR)
    job = None
    handed = False
    try:
        path = os.path.join(workdir, "replay.osr")
        try:
            fetched = await fetch(path)
        except Exception as exc:
            logger.warning("could not take a replay from %s: %s", person.id, exc)
            await refuse(message, person, lang, missing, "download", f"{type(exc).__name__}: {exc}", detail=detail, error=exc)
            return
        if not fetched:
            await refuse(message, person, lang, missing, "download", "nothing was fetched", detail=detail)
            return
        try:
            with open(path, "rb") as source:
                data = source.read()
        except OSError as exc:
            await refuse(message, person, lang, "farm.unreadable", "read", f"{type(exc).__name__}: {exc}", detail=detail, error=exc)
            return
        head = header(data)
        if head is None:
            detail.update({"bytes": len(data), "start": data[:24].hex()})
            await refuse(message, person, lang, "farm.unreadable", "header", "the replay header could not be read", detail=detail)
            return
        detail.update({"player": head.player, "mode": head.mode, "version": head.version, "map": head.beatmap_md5})
        if head.mode not in (0, 3):
            await refuse(message, person, lang, "farm.standard_only", "intake", f"ruleset {head.mode}", detail=detail, shown=False)
            return
        beatmap = None
        if osu_api_client is not None:
            try:
                beatmap = await osu_api_client.lookup_beatmap_by_checksum(head.beatmap_md5)
            except Exception as exc:
                logger.info("no beatmap for %s: %s", head.beatmap_md5, exc)
        title, set_id = title_of(head, beatmap)
        rivals = await rivals_for(osu_api_client, beatmap, head, person.id, message.chat.id)
        skin = await skins.chosen_for(person.id)
        beatmapset = (beatmap or {}).get("beatmapset") or {}
        song = " - ".join(part for part in (str(beatmapset.get("artist") or "").strip(), str(beatmapset.get("title") or "").strip()) if part)
        meta = {"player": head.player, "song": song, "version": str((beatmap or {}).get("version") or ""), "map_hash": head.beatmap_md5}
<<<<<<< upstream
        job = await queue.offer(path, title, beatmap_md5=head.beatmap_md5, beatmapset_id=set_id, skin=skin,
                                requester=person.id, chat_id=message.chat.id, in_app=in_app, video_meta=meta,
                                ruleset=head.mode, leaderboard=rivals, settings=render_settings(skin, person.id), followed=True)
        if head.mode == 3:
            await message.reply(t("farm.mania_note", lang))
        status = await message.reply(await status_of(job, lang))
        await queue.note(job.id, {"chat": message.chat.id, "asked": getattr(message, "message_id", None),
                                  "status": getattr(status, "message_id", None), "lang": lang, "workdir": workdir})
        _following.add(job.id)
=======
        job = queue.offer(path, title, beatmap_md5=head.beatmap_md5, beatmapset_id=set_id, skin=skin,
                          requester=person.id, chat_id=message.chat.id, in_app=in_app, video_meta=meta,
                          ruleset=head.mode, worker_chat_id=worker_chat_id)
        if head.mode == 3:
            await message.reply(t("farm.mania_note", lang))
        status = await message.reply(await status_of(job, lang, bot))
>>>>>>> changes
        asyncio.create_task(follow(bot, job, message, status, lang, workdir))
        handed = True
    finally:
        if not handed:
            if job is not None:
                await queue.withdraw(job.id, "submission_failed")
                await queue.close(job.id)
            shutil.rmtree(workdir, ignore_errors=True)

async def follow(bot: Bot, job: Job, asked: types.Message, status: types.Message, lang: str, workdir: str) -> None:
    said = status.text or ""
    edited = monotonic()
    unclaimed_since: Optional[float] = monotonic()
    try:
        while not job.settled.is_set():
            await queue.sweep()
            now = monotonic()
            if job.state is State.WAITING:
                unclaimed_since = unclaimed_since or now
                if now - unclaimed_since > settings.RENDER_GIVE_UP:
                    await queue.withdraw(job.id, "nobody")
                    break
            else:
                unclaimed_since = None
<<<<<<< upstream
            fresh = await status_of(job, lang)
=======
            fresh = await status_of(job, lang, bot)
>>>>>>> changes
            if fresh != said and now - edited >= EDIT_EVERY:
                try:
                    await status.edit_text(fresh)
                    said, edited = fresh, now
                except Exception:
                    pass
            await queue.wait(job, TICK)
        if job.withdrawn or not job.payload:
            key = "farm.nobody" if job.reason in ("nobody", "expired") else "farm.failed"
            code = await incidents.note("farm", "queue" if key == "farm.nobody" else "render", job.reason or "?",
                                        telegram_id=job.requester or None, chat_id=job.chat_id or None, detail=_story(job))
            try:
                await status.edit_text(_with_code(t(key, lang, title=job.title, reason=job.reason or "?"), code, lang))
            except Exception:
                pass
            return
        await deliver(bot, job, asked, status, lang)
    finally:
        try:
            await queue.close(job.id)
        finally:
            if workdir:
                shutil.rmtree(workdir, ignore_errors=True)
            _following.discard(job.id)


class _Kept:
    def __init__(self, bot: Bot, chat_id: int, message_id: Optional[int]):
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.text = ""

    async def edit_text(self, text: str, **more):
        return await self.bot.edit_message_text(text, chat_id=self.chat_id, message_id=self.message_id, **more)

    async def delete(self):
        return await self.bot.delete_message(self.chat_id, self.message_id)

    async def reply_video(self, video, **more):
        reply = types.ReplyParameters(message_id=self.message_id, allow_sending_without_reply=True) if self.message_id else None
        return await self.bot.send_video(self.chat_id, video, reply_parameters=reply, **more)


async def resume(bot: Bot) -> int:
    picked = 0
    for job in await queue.followed():
        if job.id in _following:
            continue
        told = job.told or {}
        if told.get("chat") is None or told.get("status") is None:
            await queue.close(job.id)
            continue
        _following.add(job.id)
        asked = _Kept(bot, told["chat"], told.get("asked"))
        status = _Kept(bot, told["chat"], told["status"])
        asyncio.create_task(follow(bot, job, asked, status, str(told.get("lang") or "en"), str(told.get("workdir") or "")))
        picked += 1
    if picked:
        logger.info("%d render order(s) picked up after a restart", picked)
    return picked

def _story(job: Job) -> dict[str, Any]:
    return {
        "job": job.id, "title": job.title, "map": job.beatmap_md5, "set": job.beatmapset_id, "ruleset": job.ruleset,
        "attempts": job.attempts, "worker": job.worker_name or None, "in_app": job.in_app, "troubles": list(job.troubles),
        "bytes": (job.payload or {}).get("bytes"),
    }

def _telegram_most() -> int:
    return 2000 * 1024 * 1024 if settings.TELEGRAM_BOT_API_URL else 48 * 1024 * 1024

async def deliver(bot: Bot, job: Job, asked: types.Message, status: types.Message, lang: str) -> None:
    payload = job.payload or {}
    meta = payload.get("meta") or {}
    duration = meta.get("duration")
    caption = t("farm.caption", lang, title=job.title, worker=job.worker_name or "?")
    if job.ruleset == 3:
        caption += t("farm.mania_caption", lang)
    if job.in_app:
        kept = app_storage.path_for(payload["video"]) if payload.get("video") is not None else None
        path = str(kept) if kept is not None and kept.is_file() and kept.stat().st_size <= _telegram_most() else None
        caption += t("farm.also_in_app", lang)
    else:
        path = payload.get("path")
    try:
        if path is None:
            await status.edit_text(t("farm.in_app", lang, title=job.title))
            logger.info("job %s appeared in the app for %s", job.id, job.requester)
            return
        await asked.reply_video(
            types.FSInputFile(path, filename="render.mp4"),
            caption=caption[:1024],
            supports_streaming=True,
            width=STANDARD["width"],
            height=STANDARD["height"],
            duration=int(duration) if isinstance(duration, (int, float)) and duration > 0 else None,
        )
        try:
            await status.delete()
        except Exception:
            pass
        logger.info("job %s delivered to %s%s", job.id, job.chat_id, " and the app" if job.in_app else "")
    except Exception as exc:
        logger.warning("could not deliver job %s: %s", job.id, exc)
        story = _story(job)
        story["path"] = path
        code = await incidents.note("farm", "deliver", f"{type(exc).__name__}: {exc}", telegram_id=job.requester or None,
                                    chat_id=job.chat_id or None, detail=story, error=exc)
        try:
            text = t("farm.in_app" if job.in_app else "farm.undelivered", lang, title=job.title)
            await status.edit_text(text if job.in_app else _with_code(text, code, lang))
        except Exception:
            pass
    finally:
        if path and not job.in_app:
            try:
                os.unlink(path)
            except OSError:
                pass
