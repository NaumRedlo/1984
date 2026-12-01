import json
import lzma
import struct
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional

MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_COMPRESSED_BYTES = 16 * 1024 * 1024
SEED_FRAME_TIME = -12345

_MOD_DT = 1 << 6
_MOD_HT = 1 << 8
_MOD_NC = 1 << 9
_MOD_TARGET = 1 << 23

@dataclass
class Header:
    mode: int
    version: int
    beatmap_md5: str
    player: str
    replay_md5: str
    count300: int
    count100: int
    count50: int
    geki: int
    katu: int
    misses: int
    score: int
    combo: int
    perfect: bool
    mods: int
    played_at: Optional[datetime] = None

class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.at = 0

    def take(self, size: int) -> bytes:
        if self.at + size > len(self.data):
            raise ValueError("the replay ends too early")
        piece = self.data[self.at:self.at + size]
        self.at += size
        return piece

    def number(self, form: str) -> int:
        size = struct.calcsize(form)
        return struct.unpack(form, self.take(size))[0]

    def uleb(self) -> int:
        value, shift = 0, 0
        while True:
            byte = self.take(1)[0]
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value
            shift += 7
            if shift > 35:
                raise ValueError("a length that does not end")

    def words(self) -> str:
        mark = self.take(1)[0]
        if mark == 0x00:
            return ""
        if mark != 0x0B:
            raise ValueError("a string without its mark")
        return self.take(self.uleb()).decode("utf-8", errors="replace")

def header(data: bytes) -> Optional[Header]:
    try:
        read = _Reader(data)
        mode = read.number("<B")
        version = read.number("<i")
        beatmap_md5 = read.words()
        player = read.words()
        replay_md5 = read.words()
        counts = [read.number("<H") for _ in range(6)]
        score = read.number("<i")
        combo = read.number("<H")
        perfect = bool(read.number("<B"))
        mods = read.number("<i")
    except (ValueError, struct.error):
        return None
    if len(beatmap_md5) != 32 or not all(c in "0123456789abcdefABCDEF" for c in beatmap_md5):
        return None
    try:
        read.words()
        played_at = _moment(read.number("<q"))
    except (ValueError, struct.error):
        played_at = None
    return Header(mode, version, beatmap_md5.lower(), player, replay_md5, counts[0], counts[1], counts[2],
                  counts[3], counts[4], counts[5], score, combo, perfect, mods, played_at)

def _moment(ticks: int) -> Optional[datetime]:
    if ticks <= 0:
        return None
    try:
        return datetime(1, 1, 1) + timedelta(microseconds=ticks // 10)
    except OverflowError:
        return None


def _decompress(blob: bytes) -> Optional[str]:
    if not blob or len(blob) > MAX_COMPRESSED_BYTES:
        return None
    try:
        decomp = lzma.LZMADecompressor()
        raw = decomp.decompress(blob, max_length=MAX_DECOMPRESSED_BYTES + 1)
    except lzma.LZMAError:
        return None
    if len(raw) > MAX_DECOMPRESSED_BYTES:
        return None
    return raw.decode("utf-8", errors="replace")


def _clock_rate(mods: int, score_info: Optional[dict[str, Any]] = None) -> float:
    if isinstance(score_info, dict):
        items = score_info.get("mods")
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                acronym = str(item.get("acronym") or "")
                if acronym not in ("DT", "NC", "HT", "DC"):
                    continue
                settings = item.get("settings")
                if isinstance(settings, dict):
                    speed = settings.get("speed_change")
                    if isinstance(speed, (int, float)) and not isinstance(speed, bool) and speed > 0:
                        return max(0.25, min(float(speed), 4.0))
                return 1.5 if acronym in ("DT", "NC") else 0.75
    if mods & (_MOD_DT | _MOD_NC):
        return 1.5
    if mods & _MOD_HT:
        return 0.75
    return 1.0


def real_duration_seconds(data: bytes) -> Optional[float]:
    try:
        read = _Reader(data)
        read.number("<B")  # mode
        read.number("<i")  # version
        beatmap_md5 = read.words()
        if len(beatmap_md5) != 32 or not all(c in "0123456789abcdefABCDEF" for c in beatmap_md5):
            return None
        read.words()  # player
        read.words()  # replay_md5
        for _ in range(6):
            read.number("<H")
        read.number("<i")  # score
        read.number("<H")  # combo
        read.number("<B")  # perfect
        mods = read.number("<i")
        read.words()  # life_bar
        read.number("<q")  # timestamp
        compressed_len = read.number("<i")
        if compressed_len <= 0 or compressed_len > MAX_COMPRESSED_BYTES:
            return None
        compressed = read.take(compressed_len)
    except (ValueError, struct.error):
        return None

    score_info: Optional[dict[str, Any]] = None
    try:
        if len(data) - read.at >= 8:
            read.number("<q")  # online_score_id
        if (mods & _MOD_TARGET) and len(data) - read.at >= 8:
            read.number("<d")  # target_practice_accuracy
        if len(data) - read.at >= 4:
            info_len = read.number("<i")
            if 0 < info_len <= len(data) - read.at:
                info_text = _decompress(read.take(info_len))
                if info_text:
                    parsed = json.loads(info_text)
                    if isinstance(parsed, dict):
                        score_info = parsed
    except (ValueError, struct.error, json.JSONDecodeError):
        pass

    text = _decompress(compressed)
    if not text:
        return None

    now_ms = 0
    first_ms: Optional[int] = None
    last_ms: Optional[int] = None
    for chunk in text.split(","):
        if not chunk:
            continue
        sep = chunk.find("|")
        if sep <= 0:
            continue
        try:
            delta = int(chunk[:sep])
        except ValueError:
            continue
        if delta == SEED_FRAME_TIME:
            continue
        now_ms += delta
        if first_ms is None:
            first_ms = now_ms
        last_ms = now_ms

    if first_ms is None or last_ms is None:
        return None
    span_ms = last_ms - first_ms
    if span_ms <= 0:
        return None
    return (span_ms / 1000.0) / _clock_rate(mods, score_info)
