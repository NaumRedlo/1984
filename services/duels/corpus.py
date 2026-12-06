import re
from dataclasses import dataclass
from typing import Optional

from services.duels.rules import RETIRED_SLOTS, SLOTS, reserved as _reserved

CORPUS_VERSION = "owc-2021-2025-v1"
OWN_VERSION = "own-v1"
LEARNED = (CORPUS_VERSION, OWN_VERSION)
EXCLUDED = "NONE"
LABELS = SLOTS + ("OTHER", EXCLUDED)
_HEADING = re.compile(r"^#{2,6}\s+(.+?)\s*$")
_SLOT = re.compile(r"(?<![A-Z0-9])(NM\d|HD\d|HR\d|DT\d|FM\d|EZ\d|FL\d|TB)(?![A-Z0-9])")
_LINK = re.compile(r"osu\.ppy\.sh/(?:beatmapsets/(\d+)#osu/(\d+)|b/(\d+)|beatmaps/(\d+))")
_STAGES = re.compile(r"(qualifiers|group stage|round of 32|round of 16|quarterfinals|semifinals|finals|grand finals)", re.I)

@dataclass(frozen=True)
class Example:
    year: int
    stage: str
    original_slot: str
    beatmap_id: int
    beatmapset_id: Optional[int]
    source: str

def normalised(slot: str) -> Optional[str]:
    return slot if slot in SLOTS else None

def read_pools(markdown: str, year: int, source: str) -> list[Example]:
    found: list[Example] = []
    stage = "unknown"
    for line in markdown.splitlines():
        heading = _HEADING.match(line)
        if heading:
            named = _STAGES.search(heading.group(1))
            if named:
                stage = named.group(1).lower()
            continue
        slot = _SLOT.search(line)
        link = _LINK.search(line)
        if not slot or not link:
            continue
        set_id = int(link.group(1)) if link.group(1) else None
        beatmap = int(link.group(2) or link.group(3) or link.group(4))
        found.append(Example(year, stage, slot.group(1), beatmap, set_id, source))
    return found

def read_batch(text: str, year: int, source: str) -> list[Example]:
    found, seen = [], set()
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        slot = parts[0].upper()
        labelled = slot in SLOTS or reserved(slot)
        token = parts[1] if labelled and len(parts) > 1 else parts[0]
        match = _LINK.fullmatch(token.removeprefix("https://").removeprefix("http://"))
        set_id = int(match.group(1)) if match and match.group(1) else None
        value = (match.group(2) or match.group(3) or match.group(4)) if match else token
        if not value.isascii() or not value.isdigit() or int(value) <= 0:
            continue
        beatmap = int(value)
        if beatmap not in seen:
            seen.add(beatmap)
            found.append(Example(year, "unknown", slot if labelled else "PENDING", beatmap, set_id, source))
    return found

_GROUPS = {"no mod": "NM", "nomod": "NM", "hidden": "HD", "hard rock": "HR", "hardrock": "HR", "double time": "DT",
           "doubletime": "DT", "free mod": "FM", "freemod": "FM", "tiebreaker": "TB", "tie breaker": "TB", "easy": "EZ",
           "flashlight": "FL"}
_GROUP = re.compile(r"^\s*[-*]\s+\**([A-Za-z ]+?)\**\s*:?\s*$")
_ITEM = re.compile(r"^\s+(\d+)\.\s")
_WIKI_PAGE = re.compile(r"^https?://osu\.ppy\.sh/wiki/(.+?)/?$", re.I)
_WIKI_BLOB = re.compile(r"^https?://github\.com/ppy/osu-wiki/blob/([^/]+/.+\.md)$", re.I)
_WIKI_RAW = re.compile(r"^https?://raw\.githubusercontent\.com/ppy/osu-wiki/(.+\.md)$", re.I)
_LANG_SEG = re.compile(r"^[a-z]{2}(?:-[a-z]{2,4})?$", re.I)
_YEAR_SEG = re.compile(r"\b(20\d{2})\b")

def wiki_raw_url(url: str) -> Optional[str]:
    cleaned = url.strip().split("#", 1)[0].split("?", 1)[0].strip()
    if not cleaned:
        return None
    if _WIKI_RAW.match(cleaned):
        return cleaned
    blob = _WIKI_BLOB.match(cleaned)
    if blob:
        return f"https://raw.githubusercontent.com/ppy/osu-wiki/{blob.group(1)}"
    page = _WIKI_PAGE.match(cleaned)
    if not page:
        return None
    parts = [part for part in page.group(1).split("/") if part]
    if not parts or any(part in (".", "..") for part in parts):
        return None
    if len(parts) > 1 and _LANG_SEG.fullmatch(parts[0]):
        parts = parts[1:]
    rest = "/".join(parts)
    if rest.lower().endswith(".md"):
        return f"https://raw.githubusercontent.com/ppy/osu-wiki/master/wiki/{rest}"
    return f"https://raw.githubusercontent.com/ppy/osu-wiki/master/wiki/{rest}/en.md"

def wiki_title(url: str) -> tuple[str, int]:
    cleaned = url.strip().split("#", 1)[0].split("?", 1)[0].strip()
    parts = [part for part in cleaned.split("/") if part]
    if parts and parts[-1].lower().endswith(".md"):
        parts = parts[:-1]
    lower = [part.lower() for part in parts]
    if "tournaments" in lower:
        parts = parts[lower.index("tournaments") + 1:]
    elif "wiki" in lower:
        parts = parts[lower.index("wiki") + 1:]
        if len(parts) > 1 and _LANG_SEG.fullmatch(parts[0]):
            parts = parts[1:]
    year = 0
    words: list[str] = []
    for part in parts:
        text = part.replace("_", " ").strip()
        if re.fullmatch(r"20\d{2}", text):
            year = int(text)
            continue
        found_year = _YEAR_SEG.search(text)
        if found_year and year == 0:
            year = int(found_year.group(1))
        if text:
            words.append(text)
    name = " ".join(words).strip()
    if not name and year:
        name = f"Tournament {year}"
    return name[:120], year

def read_wiki(markdown: str, year: int, source: str) -> list[Example]:
    found: list[Example] = []
    stage, group, inside = "unknown", None, False
    for line in markdown.splitlines():
        if line.startswith("## "):
            inside = line[3:].strip().lower() in ("mappools", "mappool")
            continue
        if not inside:
            continue
        heading = _HEADING.match(line)
        if heading:
            named = _STAGES.search(heading.group(1))
            stage = named.group(1).lower() if named else heading.group(1).strip().lower()
            group = None
            continue
        named_group = _GROUP.match(line)
        if named_group:
            group = _GROUPS.get(named_group.group(1).strip().lower())
            continue
        link = _LINK.search(line)
        if not link:
            continue
        item = _ITEM.match(line)
        if group is not None and item:
            slot = "TB" if group == "TB" else f"{group}{item.group(1)}"
        elif line.lstrip().startswith("|"):
            matched_slot = _SLOT.search(line)
            if not matched_slot:
                continue
            slot = matched_slot.group(1)
        else:
            continue
        set_id = int(link.group(1)) if link.group(1) else None
        beatmap = int(link.group(2) or link.group(3) or link.group(4))
        found.append(Example(year, stage, slot, beatmap, set_id, source))
    return found

def reserved(label: str) -> bool:
    return _reserved(label)

def allowed(label: str) -> bool:
    return label in LABELS or reserved(label)

def read_back(label: Optional[str], original_slot: str) -> Optional[str]:
    return original_slot if label == "OTHER" and reserved(original_slot) else label

def learned(label: str) -> str:
    return label

def label(slot: str) -> Optional[str]:
    if slot in SLOTS or reserved(slot):
        return slot
    if slot in RETIRED_SLOTS:
        return None
    if slot[:2] in ("NM", "HD", "HR", "DT", "FM"):
        return "OTHER"
    return None

def conflicts(examples: list[Example]) -> set[int]:
    slots: dict[int, set[str]] = {}
    for example in examples:
        slots.setdefault(example.beatmap_id, set()).add(example.original_slot)
    return {beatmap for beatmap, seen in slots.items() if len(seen) > 1}

def distinct(examples: list[Example]) -> list[Example]:
    seen: set[tuple[int, str]] = set()
    kept = []
    for example in sorted(examples, key=lambda e: (e.year, e.stage, e.original_slot, e.beatmap_id)):
        key = (example.beatmap_id, example.original_slot)
        if key in seen:
            continue
        seen.add(key)
        kept.append(example)
    return kept
