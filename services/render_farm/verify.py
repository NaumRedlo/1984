import os
import struct
from typing import Optional

from utils import osr

MAX_BOXES = 4096


def has_mp4_header(path: str) -> bool:
    try:
        with open(path, "rb") as source:
            head = source.read(12)
    except OSError:
        return False
    return len(head) >= 12 and head[4:8] == b"ftyp"


def _iter_boxes(source, start: int, end: int):
    pos = start
    seen = 0
    while pos + 8 <= end and seen < MAX_BOXES:
        seen += 1
        source.seek(pos)
        header = source.read(8)
        if len(header) < 8:
            break
        size, kind = struct.unpack(">I4s", header)
        header_size = 8
        if size == 1:
            ext = source.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
            header_size = 16
        elif size == 0:
            size = end - pos
        if size < header_size or pos + size > end:
            break
        yield kind, pos + header_size, pos + size
        pos += size


def mp4_duration_seconds(path: str) -> Optional[float]:
    try:
        file_size = os.path.getsize(path)
        if file_size < 12:
            return None
        with open(path, "rb") as source:
            for kind, body_start, body_end in _iter_boxes(source, 0, file_size):
                if kind != b"moov":
                    continue
                for child, c_start, c_end in _iter_boxes(source, body_start, body_end):
                    if child != b"mvhd":
                        continue
                    source.seek(c_start)
                    head = source.read(min(32, c_end - c_start))
                    if len(head) < 20:
                        return None
                    version = head[0]
                    if version == 0:
                        timescale, duration = struct.unpack(">II", head[12:20])
                    elif version == 1:
                        if len(head) < 32:
                            return None
                        timescale, duration = struct.unpack(">IQ", head[20:32])
                    else:
                        return None
                    if timescale == 0:
                        return None
                    return duration / float(timescale)
    except (OSError, struct.error):
        return None
    return None


def verify_video(video_path: str, replay_path: Optional[str]) -> tuple[Optional[str], Optional[float]]:
    if not has_mp4_header(video_path):
        return "not mp4", None
    video_s = mp4_duration_seconds(video_path)
    if video_s is not None and video_s <= 0.0:
        return "worker returned a video with zero duration", None

    replay_s: Optional[float] = None
    if replay_path and os.path.isfile(replay_path):
        try:
            with open(replay_path, "rb") as source:
                replay_s = osr.real_duration_seconds(source.read())
        except OSError:
            replay_s = None

    if replay_s is not None:
        if video_s is None:
            return "worker returned an unreadable video", None
        if replay_s >= 10.0:
            min_s = replay_s * 0.45
            max_s = replay_s * 2.5 + 30.0
            if video_s < min_s and (replay_s - video_s) > 15.0:
                return (
                    f"video ({video_s:.1f}s) is much shorter than the replay ({replay_s:.1f}s)",
                    video_s,
                )
            if video_s > max_s:
                return (
                    f"video ({video_s:.1f}s) is much longer than the replay ({replay_s:.1f}s)",
                    video_s,
                )

    return None, video_s
