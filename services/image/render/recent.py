import asyncio
import math
from io import BytesIO
from typing import Dict, List, Optional

from PIL import Image, ImageDraw, ImageFont, ImageFilter

from services.image import legibility
from services.image import tint
from services.image.colors import GREY_TRACK
from services.image.constants import (
    status_colours,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    ACCENT_RED,
    ACCENT_GREEN,
    PP_SS,
    RECENT_ACCENT,
    RECENT_LINE,
    RECENT_BG,
    RECENT_PANEL,
    GRADE_COLORS,
    MOD_COLORS,
    SANS_BOLD,
    SANS_SEMI,
    SANS_REG,
)
from services.image.utils import (
    _none_coro,
    _find_font,
    download_image,
    load_icon,
    load_mod_icon,
    mod_ink,
    cover_center_crop,
)
from utils.formatting.pp import round_pp
from utils.osu.pp_calculator import calculate_strains, calculate_pp, note_drift
from utils.osu import assay_service, rulesets, star_rating
from utils.osu.helpers import reported_full_combo
from utils.osu.mod_utils import apply_mods
from utils.logger import get_logger

logger = get_logger("services.image.render.recent")

_SR_STOPS = [
    (0.1, (170, 170, 170)),
    (0.1, (66, 144, 251)),
    (1.25, (79, 192, 255)),
    (2.0, (79, 255, 213)),
    (2.5, (124, 255, 79)),
    (3.3, (246, 240, 92)),
    (4.2, (255, 128, 104)),
    (4.9, (255, 78, 111)),
    (5.8, (198, 69, 184)),
    (6.7, (101, 99, 222)),
    (7.7, (24, 21, 142)),
    (9.0, (0, 0, 0)),
]

def _sr_color(sr: float) -> tuple:
    sr = float(sr or 0.0)
    if sr <= _SR_STOPS[0][0]:
        return _SR_STOPS[0][1]
    if sr >= _SR_STOPS[-1][0]:
        return _SR_STOPS[-1][1]
    for (lo, c_lo), (hi, c_hi) in zip(_SR_STOPS, _SR_STOPS[1:]):
        if lo <= sr <= hi:
            t = (sr - lo) / (hi - lo) if hi > lo else 0.0
            return tuple(int(round(a + (b - a) * t)) for a, b in zip(c_lo, c_hi))
    return _SR_STOPS[-1][1]

def _strain_y_at(series: List[float], frac: float) -> float:
    n = len(series)
    if n == 1:
        return series[0]
    frac = max(0.0, min(1.0, frac))
    x = frac * (n - 1)
    i = min(int(x), n - 2)
    t = x - i
    p0 = series[i - 1] if i - 1 >= 0 else series[i]
    p1 = series[i]
    p2 = series[i + 1]
    p3 = series[i + 2] if i + 2 < n else series[i + 1]
    t2 = t * t
    t3 = t2 * t
    return 0.5 * (
        2 * p1
        + (-p0 + p2) * t
        + (2 * p0 - 5 * p1 + 4 * p2 - p3) * t2
        + (-p0 + 3 * p1 - 3 * p2 + p3) * t3
    )

def _ruleset_icon(ruleset: int, size: int, colour) -> Image.Image:
    """osu!'s mode marks drawn by hand: a ring, and inside it a dot (osu!), a drum (taiko),
    three fruit (catch) or three keys (mania)."""
    ss = 4
    big = size * ss
    layer = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    ink = tuple(colour) + (255,)
    ring = max(2, big // 11)
    d.ellipse((ring // 2, ring // 2, big - ring // 2 - 1, big - ring // 2 - 1), outline=ink, width=ring)
    c = big / 2
    if ruleset == 1:
        r = big * 0.24
        d.ellipse((c - r, c - r, c + r, c + r), outline=ink, width=ring)
        d.line((c, c - r, c, c + r), fill=ink, width=ring)
    elif ruleset == 2:
        r = big * 0.09
        for dx, dy in ((0, -0.16), (-0.15, 0.1), (0.15, 0.1)):
            px, py = c + dx * big, c + dy * big
            d.ellipse((px - r, py - r, px + r, py + r), fill=ink)
    elif ruleset == 3:
        bw = big * 0.08
        for i, top in enumerate((0.3, 0.4, 0.3)):
            px = c + (i - 1) * big * 0.17
            d.rounded_rectangle((px - bw / 2, big * top, px + bw / 2, big * (1 - top)), radius=bw / 2, fill=ink)
    else:
        r = big * 0.18
        d.ellipse((c - r, c - r, c + r, c + r), fill=ink)
    return layer.resize((size, size), Image.LANCZOS)

async def _map_background(covers: str) -> Optional[Image.Image]:
    return await download_image(f"{covers}/raw.jpg") or await download_image(f"{covers}/cover.jpg")

_STATUS_INT = {4: "loved", 3: "qualified", 2: "approved", 1: "ranked",
               0: "pending", -1: "wip", -2: "graveyard"}

_RECENT_STRINGS = {
    "en": {
        "header": "RECENT SCORE", "header_shared": "SCORE", "header_top": "TOP PLAY #{n}",
        "mapped_by": "mapped by", "accuracy": "ACCURACY",
        "combo": "COMBO", "miss": "MISS",
        "section_perf": "MAP DIFFICULTY", "section_details": "DETAILS",
        "section_player": "PLAYER", "played_by": "played by",
        "no_data": "NO DATA", "failed": "FAILED",
        "great": "GREAT", "good": "GOOD", "fruits": "FRUITS", "drops": "DROPS",
        "droplets": "DROPLETS", "max": "MAX", "KEYS": "KEYS",
        "top_place": "TOP #{n}", "score": "SCORE",
    },
    "ru": {
        "header": "ПОСЛЕДНИЙ РЕЗУЛЬТАТ", "header_shared": "РЕЗУЛЬТАТ", "header_top": "ЛУЧШИЙ РЕЗУЛЬТАТ #{n}",
        "mapped_by": "автор карты", "accuracy": "ТОЧНОСТЬ",
        "combo": "КОМБО", "miss": "ПРОМАХИ",
        "section_perf": "СЛОЖНОСТЬ КАРТЫ", "section_details": "ДЕТАЛИ",
        "section_player": "ИГРОК", "played_by": "сыграно",
        "no_data": "НЕТ ДАННЫХ", "failed": "ФЕЙЛ",
        "great": "GREAT", "good": "GOOD", "fruits": "ФРУКТЫ", "drops": "КАПЛИ",
        "droplets": "КАПЕЛЬКИ", "max": "MAX", "KEYS": "КЛАВИШИ",
        "top_place": "ТОП #{n}", "score": "ОЧКИ",
    },
}

def _fnt(path, size, fallback):
    p = _find_font(path)
    return ImageFont.truetype(p, size) if p else fallback

class RecentCardMixin:
    def generate_recent_card(
        self,
        data: Dict,
        cover: Optional[Image.Image] = None,
        mapper_avatar: Optional[Image.Image] = None,
        player_avatar: Optional[Image.Image] = None,
        player_cover: Optional[Image.Image] = None,
        strains: Optional[List[float]] = None,
    ) -> BytesIO:
        tint.wear(data.get("palette"))
        try:
            return self._recent_card(data, cover, mapper_avatar, player_avatar, player_cover, strains)
        finally:
            tint.wear(None)

    def _recent_card(self, data, cover, mapper_avatar, player_avatar, player_cover, strains) -> BytesIO:
        W, H = 1280, 652
        M = 24
        img = Image.new("RGB", (W, H), RECENT_BG)
        draw = ImageDraw.Draw(img)

        if not hasattr(self, "_rc_fonts"):
            from services.image.constants import NUM_BOLD, MPLUS_BOLD, SANS_BOLD, SANS_SEMI, SANS_REG
            mpb = _find_font(MPLUS_BOLD)

            cyrillic_for = {
                SANS_BOLD: _find_font(SANS_BOLD),
                SANS_SEMI: _find_font(SANS_SEMI),
                SANS_REG: _find_font(SANS_REG),
            }
            specs = {
                "head": (SANS_BOLD, 24, self.font_title), "title": (SANS_BOLD, 34, self.font_big),
                "artist": (SANS_SEMI, 20, self.font_subtitle), "chip": (SANS_BOLD, 20, self.font_label),
                "pill": (SANS_BOLD, 15, self.font_stat_label), "section": (SANS_BOLD, 15, self.font_stat_label),
                "val": (NUM_BOLD, 32, self.font_big), "val2": (NUM_BOLD, 26, self.font_stat_value),
                "lbl": (SANS_SEMI, 13, self.font_stat_label), "small": (SANS_REG, 15, self.font_small),
                "grade": (NUM_BOLD, 76, self.font_vs), "player": (SANS_BOLD, 20, self.font_label),
                "score": (NUM_BOLD, 40, self.font_big),
            }
            fonts = {}
            for k, (path, size, fb) in specs.items():
                f = _fnt(path, size, fb)
                if mpb:
                    self._fb_map[id(f)] = ImageFont.truetype(mpb, size)
                px = cyrillic_for.get(path)
                if px:
                    self._fb_cyrillic_map[id(f)] = ImageFont.truetype(px, size)
                fonts[k] = f
            self._rc_fonts = fonts
        F = self._rc_fonts
        f_head, f_title, f_artist = F["head"], F["title"], F["artist"]
        f_chip, f_pill, f_section = F["chip"], F["pill"], F["section"]
        f_val, f_val2, f_lbl = F["val"], F["val2"], F["lbl"]
        f_small, f_grade, f_player = F["small"], F["grade"], F["player"]
        f_score = F["score"]

        lang = (data.get("lang") or "en").lower()
        S = _RECENT_STRINGS.get(lang, _RECENT_STRINGS["en"])

        def panel(x, y, w, h, r=14, fill=RECENT_PANEL):
            draw.rounded_rectangle((x, y, x + w, y + h), radius=r, fill=fill)

        artist = data.get("artist", "Unknown")
        title = data.get("title", "Unknown")
        version = data.get("version", "") or ""
        mapper_name = data.get("mapper_name", "Unknown")
        stars = float(data.get("star_rating", 0.0) or 0.0)
        bpm = float(data.get("bpm", 0.0) or 0.0)
        total_length = int(data.get("total_length", 0) or 0)
        total_objects = int(data.get("total_objects", 0) or 0)
        acc = float(data.get("accuracy", 0.0) or 0.0)
        combo = int(data.get("combo", 0) or 0)
        map_max_combo = int(data.get("max_combo", 0) or 0)
        misses = int(data.get("misses", 0) or 0)
        pp = float(data.get("pp", 0.0) or 0.0)
        pp_if_fc = float(data.get("pp_if_fc", 0.0) or 0.0)
        pp_if_ss = float(data.get("pp_if_ss", 0.0) or 0.0)
        rank_grade = data.get("rank_grade", "F") or "F"
        n300 = int(data.get("count_300", 0) or 0)
        n100 = int(data.get("count_100", 0) or 0)
        n50 = int(data.get("count_50", 0) or 0)
        username = data.get("username", "???")
        is_passed = bool(data.get("passed", rank_grade != "F"))
        full_combo = data.get("is_full_combo")
        if full_combo is None:
            full_combo = misses == 0 and map_max_combo > 0 and combo >= map_max_combo
        is_fc = is_passed and full_combo
        is_ss = is_passed and (rank_grade in ("X", "XH", "SS", "SSH") or acc >= 100.0)

        hit_objects = n300 + n100 + n50 + misses
        completion = min(hit_objects / total_objects, 1.0) if total_objects else (1.0 if is_passed else 0.0)
        if data.get("judged_fraction") is not None:
            completion = 1.0 if is_passed else float(data["judged_fraction"])
        ruleset = int(data.get("ruleset") or 0)

        raw_status = data.get("beatmap_status", "")
        status = _STATUS_INT.get(raw_status, "") if isinstance(raw_status, int) else (str(raw_status or "").lower())

        top = 18

        head_txt = {"shared": S["header_shared"],
                    "top": S["header_top"].format(n=data.get("top_place") or 1)}.get(data.get("card_mode"), S["header"])
        _hicon = load_icon("rsicon", size=24)
        htw = self._text_size(draw, head_txt, f_head)[0]
        icon_w = 32 if _hicon else 0
        hx = (W - (icon_w + htw)) // 2
        head_cy = top + 14
        if _hicon:
            img.paste(_hicon, (hx, int(round(head_cy - _hicon.height / 2))), _hicon)
            draw = ImageDraw.Draw(img)
            hx += icon_w
        self._text_mid(draw, hx, head_cy, head_txt, f_head, tint.tone(RECENT_ACCENT))
        played_at = data.get("played_at", "")
        date_str = ""
        if played_at:
            try:
                from datetime import datetime
                from zoneinfo import ZoneInfo
                from config.settings import TIMEZONE
                dt = datetime.fromisoformat(str(played_at).replace("Z", "+00:00"))
                date_str = dt.astimezone(ZoneInfo(TIMEZONE)).strftime("%d.%m.%Y %H:%M")
            except Exception:
                date_str = str(played_at)[:16]
        if date_str:
            self._text_mid(draw, W - M, head_cy, date_str, f_small, TEXT_SECONDARY, align="right")
        if ruleset:
            self._draw_ruleset_badge(img, M, head_cy, ruleset, f_pill)
            draw = ImageDraw.Draw(img)

        hero_y, hero_h = top + 40, 200
        hero_w = W - 2 * M
        panel(M, hero_y, hero_w, hero_h)
        pad = 20

        if cover:
            bled = self._cover_bleed(cover, hero_w, hero_h)
            img.paste(bled.convert("RGB"), (M, hero_y), bled)
            draw = ImageDraw.Draw(img)

        cov_h = hero_h - 2 * pad
        cov_w = int(cov_h * 1.85)
        cov_x, cov_y = M + pad, hero_y + pad
        if cover:
            thumb = cover_center_crop(cover, cov_w, cov_h).convert("RGB")
            img.paste(thumb, (cov_x, cov_y), self._rounded_mask((cov_w, cov_h), 12))
        else:
            panel(cov_x, cov_y, cov_w, cov_h, r=12, fill=(40, 40, 58))
        draw = ImageDraw.Draw(img)

        ring_r = 76
        ring_cx = W - M - pad - ring_r
        ring_cy = hero_y + hero_h // 2
        self._draw_grade_ring(img, ring_cx, ring_cy, ring_r, rank_grade, completion, is_passed, f_grade, f_pill)
        draw = ImageDraw.Draw(img)

        mx = cov_x + cov_w + 26
        total_score = int(data.get("total_score") or 0)
        score_shown = f"{total_score:,}".replace(",", " ") if total_score > 0 else ""
        score_right = ring_cx - ring_r - 28
        score_w = self._text_size(draw, score_shown, f_score)[0] if score_shown else 0
        mid_right = score_right - score_w - 32 if score_shown else ring_cx - ring_r - 24
        mid_w = mid_right - mx

        mav_sz = 28
        mrow_y = hero_y + 22
        draw = self._paste_ringed_avatar(img, mapper_avatar, mx + 2, mrow_y, mav_sz)
        mav_cy = mrow_y + mav_sz / 2
        self._text_mid(draw, mx + mav_sz + 12, mav_cy - 7, S["mapped_by"], f_lbl, TEXT_SECONDARY)
        self._text_mid(draw, mx + mav_sz + 12, mav_cy + 8, mapper_name[:26], f_small, (210, 210, 222))

        t_y = hero_y + 60
        disp = title
        while self._text_size(draw, disp + "…", f_title)[0] > mid_w and len(disp) > 4:
            disp = disp[:-1]
        if disp != title:
            disp += "…"
        self._draw_text(draw, (mx, t_y), disp, f_title, TEXT_PRIMARY)

        art_txt = artist
        while self._text_size(draw, art_txt + "…", f_artist)[0] > mid_w * 0.55 and len(art_txt) > 4:
            art_txt = art_txt[:-1]
        if art_txt != artist:
            art_txt += "…"
        a_cy = t_y + 58
        apx = self._text_mid(draw, mx, a_cy, art_txt, f_artist, TEXT_SECONDARY) + 12
        if version:
            vlabel = version if len(version) <= 18 else version[:17] + "…"
            vpw = self._text_size(draw, vlabel, f_pill)[0] + 18
            self._aa_rounded_fill(img, (apx, int(a_cy - 12), apx + vpw, int(a_cy + 12)), radius=12, fill=(70, 90, 150))
            self._text_mid(ImageDraw.Draw(img), apx + vpw / 2, a_cy, vlabel, f_pill, (235, 240, 255), align="center")
        draw = ImageDraw.Draw(img)

        chip_y = hero_y + hero_h - 48
        chip_cy = chip_y + 10
        cx = mx
        def chip(icon_name, text):
            nonlocal cx
            ic = load_icon(icon_name, size=16)
            if ic:
                img.paste(ic, (cx, int(round(chip_cy - ic.height / 2))), ic)
                cx += 21
            cx = self._text_mid(ImageDraw.Draw(img), cx, chip_cy, text, f_chip, TEXT_PRIMARY) + 22

        cx = self._draw_sr_pill(img, cx, chip_y, stars, f_chip, center_y=chip_cy)
        chip("timer", f"{total_length // 60}:{total_length % 60:02d}")
        chip("bpm", f"{bpm:g}")

        if status:
            slabel = status.upper()
            sc, sink = status_colours(status)
            spw = self._text_size(draw, slabel, f_pill)[0] + 18
            self._aa_rounded_fill(img, (cx, int(chip_cy - 13), cx + spw, int(chip_cy + 13)), radius=13, fill=sc)
            self._text_mid(ImageDraw.Draw(img), cx + spw / 2, chip_cy, slabel, f_pill, sink, align="center")
            cx += spw + 22
        draw = ImageDraw.Draw(img)

        if score_shown:
            label_cy, value_cy = ring_cy - 24, ring_cy + 10
            self._text_mid(draw, score_right, label_cy, S["score"], f_lbl, TEXT_SECONDARY, align="right")
            self._text_mid(draw, score_right, value_cy, score_shown, f_score, tint.Plain(TEXT_PRIMARY), align="right")

        mod_list = self._normalize_mods(data.get("mods", ""))
        if mod_list:
            mh, mw, gsz, mgap = 26, 38, 22, 6
            room = score_right - cx - 8
            fit = max(1, int((room + mgap) // (mw + mgap)))
            shown_mods = mod_list if len(mod_list) <= fit else mod_list[:fit - 1]
            more = len(mod_list) - len(shown_mods)
            more_txt = f"+{more}" if more else ""
            more_w = self._text_size(draw, more_txt, f_pill)[0] + 6 if more else 0
            row_w = len(shown_mods) * mw + (len(shown_mods) - 1) * mgap + (mgap + more_w if more else 0)
            bx = int(score_right - row_w)
            my = int(round(chip_cy - mh / 2))
            for m in shown_mods:
                col = MOD_COLORS.get(m, (100, 100, 120))
                self._aa_rounded_fill(img, (bx, my, bx + mw, my + mh), radius=7, fill=col)
                glyph = load_mod_icon(m, size=gsz)
                ink = mod_ink(col)
                if glyph:
                    tinted = Image.new("RGBA", glyph.size, ink + (255,))
                    tinted.putalpha(glyph.split()[3])
                    img.paste(tinted, (bx + (mw - glyph.width) // 2, my + (mh - glyph.height) // 2), tinted)
                else:
                    self._text_center(ImageDraw.Draw(img), bx + mw // 2, my + mh // 2 - 8, m, f_pill, ink)
                bx += mw + mgap
            if more:
                self._text_mid(ImageDraw.Draw(img), bx, my + mh / 2, more_txt, f_pill, TEXT_PRIMARY)
            draw = ImageDraw.Draw(img)

        stats_y, stats_h = hero_y + hero_h + 16, 108
        panel(M, stats_y, W - 2 * M, stats_h)
        inner_x = M + 24
        inner_w = W - 2 * M - 48

        counts = data.get("hit_counts") or [
            ("300", n300, (120, 220, 130)), ("100", n100, (230, 205, 90)),
            ("50", n50, (210, 150, 90)), ("miss", misses, ACCENT_RED),
        ]
        weights = [1.2, 1.5, 1.6, 2.2]
        tot = sum(weights)
        xs, acc_x = [], inner_x
        for wgt in weights:
            xs.append(acc_x)
            acc_x += inner_w * wgt / tot
        xs.append(inner_x + inner_w)
        centers = [(xs[i] + xs[i + 1]) / 2 for i in range(len(weights))]
        hit_cols = [max(self._text_size(draw, S.get(key, key), f_lbl)[0], self._text_size(draw, str(val), f_val2)[0])
                    for key, val, _ in counts]
        hit_gap = max(10, min(34, (xs[4] - xs[3] - 24 - sum(hit_cols)) / max(1, len(hit_cols) - 1)))
        hit_x = centers[3] - (sum(hit_cols) + hit_gap * (len(hit_cols) - 1)) / 2
        hit_centers = []
        for col_w in hit_cols:
            hit_centers.append(hit_x + col_w / 2)
            hit_x += col_w + hit_gap
        lbl_cy = stats_y + 24
        val_cy = stats_y + 54

        def bar(cx_i, frac, color):
            bw = (xs[cx_i + 1] - xs[cx_i]) - 34
            bx0 = int(centers[cx_i] - bw / 2)
            by = stats_y + stats_h - 26
            draw.rounded_rectangle((bx0, by, bx0 + bw, by + 6), radius=3, fill=GREY_TRACK)
            fw = max(int(bw * max(0.0, min(1.0, frac))), 0)
            if fw > 0 and tint.shimmers():
                img.paste(tint.strip(fw, 6, RECENT_LINE), (bx0, by), self._rounded_mask((fw, 6), 3))
            elif fw > 0:
                draw.rounded_rectangle((bx0, by, bx0 + fw, by + 6), radius=3, fill=color)

<<<<<<< upstream
        pp_color = (110, 110, 122) if not is_passed else tint.Plain(TEXT_PRIMARY)
=======
        pp_color = TEXT_PRIMARY
        if not is_passed:
            pp_color = (110, 110, 122)
        elif is_ss:
            pp_color = PP_SS
        elif is_fc:
            pp_color = ACCENT_GREEN
>>>>>>> changes

        self._text_mid(draw, centers[0], lbl_cy, "PP", f_lbl, TEXT_SECONDARY, align="center")
        self._text_mid(draw, centers[0], val_cy, f"{round_pp(pp)}" if pp else "—", f_val, pp_color, align="center")
        pp_badges = []
        if not is_ss:
            if not is_fc and pp_if_fc:
                pp_badges.append((f"{round_pp(pp_if_fc)}pp", (60, 140, 60)))
            if pp_if_ss:
                pp_badges.append((f"{round_pp(pp_if_ss)}pp", (160, 135, 10)))
        if pp_badges:
            specs = [(lbl, col, self._text_size(draw, lbl, f_lbl)[0] + 12) for lbl, col in pp_badges]
            tw = sum(bw for _, _, bw in specs) + 5 * (len(specs) - 1)
            bx = int(centers[0] - tw / 2)
            by = stats_y + stats_h - 26
            for lbl, col, bw in specs:
                self._aa_rounded_fill(img, (bx, by, bx + bw, by + 18), radius=5, fill=col)
                self._text_mid(ImageDraw.Draw(img), bx + bw / 2, by + 9, lbl, f_lbl, (255, 255, 255), align="center")
                bx += bw + 5
        draw = ImageDraw.Draw(img)

        self._text_mid(draw, centers[1], lbl_cy, S["accuracy"], f_lbl, TEXT_SECONDARY, align="center")
        self._text_mid(draw, centers[1], val_cy, f"{acc:.2f}%", f_val, TEXT_PRIMARY, align="center")
        bar(1, acc / 100.0, tint.tone(RECENT_LINE))

        self._text_mid(draw, centers[2], lbl_cy, S["combo"], f_lbl, TEXT_SECONDARY, align="center")
        combo_str = f"{combo}x"
        max_str = f"/{map_max_combo}x" if map_max_combo else ""
        combo_w, _ = self._text_size(draw, combo_str, f_val)
        max_w, _ = self._text_size(draw, max_str, f_chip)
        combo_x0 = int(centers[2] - (combo_w + max_w) / 2)
        self._text_mid(draw, combo_x0, val_cy, combo_str, f_val, tint.tone(RECENT_LINE))
        if max_str:
            v_top, v_bottom = draw.textbbox((0, 0), "H", font=f_val)[1::2]
            c_top, c_bottom = draw.textbbox((0, 0), "H", font=f_chip)[1::2]
            baseline = val_cy - (v_top + v_bottom) / 2 + v_bottom
            self._draw_text(draw, (combo_x0 + combo_w + 2, int(round(baseline - c_bottom))),
                                   max_str, f_chip, TEXT_SECONDARY)
        bar(2, (combo / map_max_combo) if map_max_combo else 0.0, tint.tone(RECENT_LINE))

        for i, (key, val, col) in enumerate(counts):
            lbl = S.get(key, key)
            col = tuple(col)
            c = hit_centers[i]
            self._text_mid(draw, c, lbl_cy, lbl, f_lbl, col, align="center")
            self._text_mid(draw, c, val_cy, str(val), f_val2, tint.Plain(TEXT_PRIMARY), align="center")

        mid_y = stats_y + stats_h + 16
        mid_h = H - mid_y - 22
        gap = 16
        perf_w = int((W - 2 * M - 2 * gap) * 0.49)
        det_w = int((W - 2 * M - 2 * gap) * 0.255)
        ply_w = (W - 2 * M - 2 * gap) - perf_w - det_w
        ply_x = M
        perf_x = ply_x + ply_w + gap
        det_x = perf_x + perf_w + gap

        panel(perf_x, mid_y, perf_w, mid_h)
        self._draw_text(draw, (perf_x + 18, mid_y + 14), S["section_perf"], f_section, TEXT_PRIMARY)
        self._draw_perf_graph(img, perf_x + 18, mid_y + 44, perf_w - 36, mid_h - 64,
                              strains, completion, is_passed, f_lbl, S)
        draw = ImageDraw.Draw(img)

        panel(det_x, mid_y, det_w, mid_h)
        self._draw_text(draw, (det_x + 18, mid_y + 14), S["section_details"], f_section, TEXT_PRIMARY)
        params = data.get("details") or [
            ("CS", "cs", data.get("cs", 0.0), 1), ("AR", "ar", data.get("ar", 0.0), 1),
            ("OD", "od", data.get("od", 0.0), 1), ("HP", "hp", data.get("hp", 0.0), 1)]
        drow_gap = (mid_h - 64) // 4
        drow_y = mid_y + 52 + (4 - len(params)) * drow_gap // 2
        for i, (lbl, icon, val, places) in enumerate(params):
            lbl = S.get(lbl, lbl)
            ry = drow_y + i * drow_gap
            lx = det_x + 18
            rcy = ry + 11
            dic = load_icon(icon, size=18)
            if dic:
                img.paste(dic, (lx, int(round(rcy - dic.height / 2))), dic)
                draw = ImageDraw.Draw(img)
                lx += 24
            self._text_mid(draw, lx, rcy, lbl, f_chip, TEXT_SECONDARY)
            self._text_mid(draw, det_x + det_w - 18, rcy, f"{float(val):.{places}f}", f_chip, TEXT_PRIMARY, align="right")
            bw = det_w - 36
            by = ry + 26
            frac = min(float(val) / 10.0, 1.0)
            draw.rounded_rectangle((det_x + 18, by, det_x + 18 + bw, by + 5), radius=2, fill=GREY_TRACK)
            t = frac
            col = (int(90 * (1 - t) + 230 * t), int(200 * (1 - t) + 90 * t), 90)
            if frac > 0:
                draw.rounded_rectangle((det_x + 18, by, det_x + 18 + int(bw * frac), by + 5), radius=2, fill=col)

        panel(ply_x, mid_y, ply_w, mid_h)
        if player_cover or cover:
            pc = cover_center_crop(player_cover or cover, ply_w, mid_h)
            ov = Image.new("RGBA", (ply_w, mid_h), (0, 0, 0, 170))
            pc = legibility.calm(Image.alpha_composite(pc, ov))
            mask = self._rounded_mask((ply_w, mid_h), 14)
            img.paste(pc.convert("RGB"), (ply_x, mid_y), mask)
            draw = ImageDraw.Draw(img)
        self._draw_text(draw, (ply_x + 18, mid_y + 14), S["section_player"], f_section, TEXT_PRIMARY)
        top_place = int(data.get("top_place") or 0)
        if top_place > 0:
            place_txt = S["top_place"].format(n=top_place)
            place_w = self._text_size(draw, place_txt, f_pill)[0] + 18
            place_right, place_cy = ply_x + ply_w - 14, mid_y + 24
            self._aa_rounded_fill(img, (place_right - place_w, place_cy - 12, place_right, place_cy + 12), radius=12, fill=tint.tone(RECENT_ACCENT))
            self._text_mid(ImageDraw.Draw(img), place_right - place_w / 2, place_cy, place_txt, f_pill, (255, 255, 255), align="center")
            draw = ImageDraw.Draw(img)
        played_in = data.get("score_client") if data.get("score_client") in ("lazer", "stable") else None
        pav = 88
        pcx = ply_x + ply_w // 2
        pav_x, pav_y = pcx - pav // 2, mid_y + (50 if played_in else 58)
        if player_avatar:
            circle = self._circle_crop(player_avatar, pav)
            img.paste(circle, (pav_x, pav_y), circle)
        self._tinted_ring(img, (pav_x - 2, pav_y - 2, pav_x + pav + 2, pav_y + pav + 2), RECENT_ACCENT, 3)
        draw = ImageDraw.Draw(img)
        self._text_center(draw, pcx, pav_y + pav + 12, S["played_by"], f_lbl, TEXT_SECONDARY)
        uname = username
        while self._text_size(draw, uname, f_player)[0] > ply_w - 24 and len(uname) > 3:
            uname = uname[:-1]
        if uname != username:
            uname += ".."
        self._text_center(draw, pcx, pav_y + pav + 30, uname, f_player, TEXT_PRIMARY)
        if played_in:
            self._text_center(draw, pcx, pav_y + pav + 60, played_in, f_lbl, TEXT_SECONDARY)

        return self._save(img)

    def _circle_crop(self, src: Image.Image, size: int) -> Image.Image:
        ss = 4
        sq = cover_center_crop(src, size * ss, size * ss).convert("RGBA")
        mask = Image.new("L", (size * ss, size * ss), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size * ss - 1, size * ss - 1), fill=255)
        sq.putalpha(mask)
        return sq.resize((size, size), Image.LANCZOS)

    def _draw_sr_pill(self, img, x, y, stars, f_chip, *, radius=None, height=None, center_y=None,
                      star_size=16):
        col = _sr_color(stars)
        lum = 0.299 * col[0] + 0.587 * col[1] + 0.114 * col[2]

        if stars >= 6.5:
            fg = (255, 204, 64)
        else:
            fg = (20, 20, 24) if lum > 150 else (255, 255, 255)
        text = f"{stars:.2f}"
        d = ImageDraw.Draw(img)
        tw, th = self._text_size(d, text, f_chip)

        bb = d.textbbox((0, 0), text, font=f_chip)
        ink_cy = center_y if center_y is not None else y + (bb[1] + bb[3]) / 2

        text_top = ink_cy - (bb[1] + bb[3]) / 2
        star = load_icon("star", size=star_size)
        if star:
            tinted = Image.new("RGBA", star.size, fg + (255,))
            tinted.putalpha(star.split()[3])
            star = tinted
        sw = (star.width + 4) if star else 0
        pad_x, pad_y = 10, 4
        w = sw + tw + pad_x * 2
        h = height if height is not None else th + pad_y * 2
        top = int(ink_cy - h / 2)
        self._aa_rounded_fill(img, (x, top, x + w, top + h), radius=radius if radius is not None else h // 2, fill=col)
        ix = x + pad_x
        if star:
            img.paste(star, (ix, int(ink_cy - star.height / 2)), star)
            ix += star.width + 4
        self._draw_text(ImageDraw.Draw(img), (ix, text_top), text, f_chip, fg)
        return x + w + 12

    def _draw_grade_ring(self, img, cx, cy, r, grade, completion, passed, f_grade, f_pct):
        ss = 4
        big = r * 2 * ss
        layer = Image.new("RGBA", (big, big), (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        wdt = 7 * ss
        box = (wdt, wdt, big - wdt, big - wdt)

        d.ellipse(box, fill=(10, 9, 13, 165))
        d.ellipse(box, outline=GREY_TRACK + (255,), width=wdt)
        sweep = 360.0 * max(0.0, min(1.0, completion))

        arc_col = ACCENT_RED if (not passed or grade == "F") else GRADE_COLORS.get(grade, tint.tone(RECENT_ACCENT))
        mid = big / 2
        rad = mid - 1.5 * wdt
        cap = wdt / 2

        def _stroke(dd):

            fill = arc_col + (255,)
            steps = max(2, int(math.radians(sweep) * rad / cap))
            for i in range(steps + 1):
                a = math.radians(-90 + sweep * i / steps)
                px, py = mid + rad * math.cos(a), mid + rad * math.sin(a)
                dd.ellipse((px - cap, py - cap, px + cap, py + cap), fill=fill)

        if sweep > 0:

            glow = Image.new("RGBA", (big, big), (0, 0, 0, 0))
            _stroke(ImageDraw.Draw(glow))
            glow = glow.filter(ImageFilter.GaussianBlur(wdt * 0.9))
            layer = Image.alpha_composite(layer, glow)
            _stroke(ImageDraw.Draw(layer))
        layer = layer.resize((r * 2, r * 2), Image.LANCZOS)
        img.paste(layer, (cx - r, cy - r), layer)
        draw = ImageDraw.Draw(img)
        gcol = GRADE_COLORS.get(grade, TEXT_PRIMARY)
        gb = draw.textbbox((0, 0), grade, font=f_grade)
        draw.text((cx - (gb[2] - gb[0]) // 2 - gb[0], cy - (gb[3] - gb[1]) // 2 - gb[1]),
                  grade, font=f_grade, fill=gcol)
        if not passed or completion < 1.0:
            lbl = f"{completion * 100:.0f}%"
            bw = draw.textbbox((0, 0), lbl, font=f_pct)
            w = (bw[2] - bw[0]) + 16
            bh = 24
            by = cy + r - 7 - bh // 2
            col = ACCENT_RED if completion < 0.5 else (205, 180, 55)
            self._aa_rounded_fill(img, (cx - w // 2, by, cx + w // 2, by + bh), radius=7, fill=col)
            self._text_mid(ImageDraw.Draw(img), cx, by + bh / 2, lbl, f_pct, (255, 255, 255), align="center")

    def _draw_perf_graph(self, img, x, y, w, h, series, completion, passed, f_lbl, S, *, show_axis: bool = True):
        draw = ImageDraw.Draw(img)
        plot_x, plot_w = x, w

        for gi in range(1, 4):
            gy = y + int(h * gi / 4)
            draw.line([(plot_x, gy), (plot_x + plot_w, gy)], fill=(44, 36, 42), width=1)
        if not series:
            self._text_center(draw, x + w // 2, y + h // 2 - 8, S["no_data"], f_lbl, TEXT_SECONDARY)
            return
        n = len(series)

        SAMPLES_PER_SEGMENT = 8
        total = max(2, (n - 1) * SAMPLES_PER_SEGMENT + 1)
        pts = []
        for j in range(total):
            frac = j / (total - 1)
            v = max(0.0, min(1.0, _strain_y_at(series, frac)))
            pts.append((plot_x + plot_w * frac, y + h - h * v))

        self._aa_graph_curve(img, plot_x, y, plot_w, h, pts,
                             line_color=tint.tone(RECENT_LINE), line_width=3, fill_color=tint.tone(RECENT_ACCENT + (70,)))
        draw = ImageDraw.Draw(img)

        if show_axis:
            for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
                tx = plot_x + int(plot_w * frac)
                lbl = f"{int(frac * 100)}%"
                lw = self._text_size(draw, lbl, f_lbl)[0]
                lx = plot_x if frac == 0 else (plot_x + plot_w - lw if frac == 1 else tx - lw // 2)
                draw.text((lx, y + h + 4), lbl, font=f_lbl, fill=(120, 108, 116))

        if not passed and 0 < completion < 1.0:
            fx = int(plot_x + plot_w * completion)
            for yy in range(y, y + h, 6):
                draw.line([(fx, yy), (fx, min(yy + 3, y + h))], fill=ACCENT_RED, width=2)
            fv = max(0.0, min(1.0, _strain_y_at(series, completion)))
            fy = int(y + h - h * fv)
            draw.ellipse((fx - 4, fy - 4, fx + 4, fy + 4), fill=ACCENT_RED)
            lbl = f"{S['failed']}  {completion * 100:.0f}%"
            tw = self._text_size(draw, lbl, f_lbl)[0]
            bw = tw + 12
            bx = min(fx + 6, x + w - bw)
            self._aa_rounded_fill(img, (bx, fy - 22, bx + bw, fy - 3), radius=5, fill=ACCENT_RED)
            self._text_mid(ImageDraw.Draw(img), bx + bw / 2, fy - 12.5, lbl, f_lbl, (255, 255, 255), align="center")

    async def generate_recent_card_async(self, data: Dict) -> BytesIO:
        bsid = data.get("beatmapset_id", 0)
        mapper_id = data.get("mapper_id", 0)
        player_id = data.get("player_id", 0)
        beatmap_id = data.get("beatmap_id", 0)
        mods = data.get("mods", "") or ""
        player_cover_url = data.get("player_cover_url") or None

        covers = f"https://assets.ppy.sh/beatmaps/{bsid}/covers" if bsid else None
        mapper_avatar_url = f"https://a.ppy.sh/{mapper_id}" if mapper_id else None
        player_avatar_url = f"https://a.ppy.sh/{player_id}" if player_id else None

        cover, mapper_avatar, player_avatar, player_cover, strains = await asyncio.gather(
            _map_background(covers) if covers else _none_coro(),
            download_image(mapper_avatar_url) if mapper_avatar_url else _none_coro(),
            download_image(player_avatar_url) if player_avatar_url else _none_coro(),
            download_image(player_cover_url) if player_cover_url else _none_coro(),
            calculate_strains(beatmap_id, self._mods_str(mods), checksum=data.get("checksum"),
                              ruleset=int(data.get("ruleset") or 0)) if beatmap_id else _none_coro(),
        )
        return await asyncio.to_thread(
            self.generate_recent_card, data, cover, mapper_avatar,
            player_avatar, player_cover, strains,
        )

    def _draw_ruleset_badge(self, img, x, cy, ruleset, font):
        """The mode a play was in, as osu! marks it: its ring icon and its name."""
        label = rulesets.TITLES.get(ruleset, "osu!")
        draw = ImageDraw.Draw(img)
        size, pad = 22, 10
        tw = self._text_size(draw, label, font)[0]
        w, h = pad + size + 8 + tw + pad + 2, 30
        y0 = int(cy - h / 2)
        self._aa_rounded_fill(img, (x, y0, x + w, y0 + h), radius=h // 2, fill=(40, 34, 44))
        icon = _ruleset_icon(ruleset, size, tint.tone(RECENT_ACCENT))
        img.paste(icon, (x + pad, int(round(cy - size / 2))), icon)
        self._text_mid(ImageDraw.Draw(img), x + pad + size + 8, cy, label, font, TEXT_PRIMARY)

    @staticmethod
    def _mods_str(mods) -> str:
        if isinstance(mods, str):
            return mods.replace("+", "").replace(",", "").replace(" ", "")
        if isinstance(mods, list):
            out = []
            for m in mods:
                if isinstance(m, str):
                    out.append(m)
                elif isinstance(m, dict):
                    out.append(m.get("acronym", ""))
            return "".join(out)
        return ""

def _pick_score_value(score: dict) -> int:
    legacy = score.get("legacy_total_score")
    total = score.get("total_score")
    classic = score.get("score")

    if isinstance(legacy, (int, float)) and legacy > 0:
        return int(legacy)
    if isinstance(total, (int, float)) and total > 0:
        return int(total)
    if isinstance(classic, (int, float)) and classic > 0:
        return int(classic)
    return 0

def _detect_client(score: dict) -> str:
    from utils.osu.score_client import of_score

    return of_score(score) or "lazer"

async def _top_place(client, raw_score: dict, player_id: int, ruleset: int) -> Optional[int]:
    score_id = raw_score.get("id")
    if client is None or not score_id or not raw_score.get("passed", True) or not (raw_score.get("pp") or 0) > 0:
        return None
    try:
        best = await client.get_user_best_scores(player_id, limit=100, mode=rulesets.RULESETS.get(ruleset, "osu"))
    except Exception:
        logger.debug("build_recent_card_data: best scores not read", exc_info=True)
        return None
    for place, found in enumerate(best, 1):
        if found.get("id") == score_id:
            return place
    return None

_RATE_MODS = {"DT", "NC", "HT", "DC"}

def _hit_counts(ruleset: int, stats: dict) -> list:
    """The judgement columns a mode shows, as (label key, count, colour)."""
    def n(*keys):
        return sum(int(stats.get(k) or 0) for k in keys)
    good, fine, poor, bad = (120, 220, 130), (230, 205, 90), (210, 150, 90), ACCENT_RED
    if ruleset == 1:
        return [("great", n("great"), good), ("good", n("ok"), fine), ("miss", n("miss"), bad)]
    if ruleset == 2:
        return [("fruits", n("great"), good), ("drops", n("large_tick_hit"), fine),
                ("droplets", n("small_tick_hit"), poor), ("miss", n("miss", "large_tick_miss"), bad)]
    if ruleset == 3:
        return [("max", n("perfect"), (160, 220, 255)), ("300", n("great"), good), ("200", n("good"), (180, 215, 110)),
                ("100", n("ok"), fine), ("50", n("meh"), poor), ("miss", n("miss"), bad)]
    return [("300", n("great", "count_300"), good), ("100", n("ok", "count_100"), fine),
            ("50", n("meh", "count_50"), poor), ("miss", n("miss", "count_miss"), bad)]

_BASIC_RESULTS = ("perfect", "great", "good", "ok", "meh", "miss", "large_tick_hit", "large_tick_miss",
                  "small_tick_hit", "small_tick_miss")

def _judged_fraction(raw_score: dict) -> Optional[float]:
    """How much of the map a play got through, from what osu! says the whole map holds."""
    most = raw_score.get("maximum_statistics") or {}
    stats = raw_score.get("statistics") or {}
    whole = sum(int(most.get(k) or 0) for k in _BASIC_RESULTS)
    if not whole:
        return None
    judged = sum(int(stats.get(k) or 0) for k in _BASIC_RESULTS)
    return max(0.0, min(1.0, judged / whole))

def _details(ruleset: int, beatmap: dict, mods: list, adjusted: dict, key_count) -> list:
    """The map settings a mode is played by, as (label, icon, value, decimals)."""
    if ruleset == 0:
        return [("CS", "cs", adjusted["cs"], 1), ("AR", "ar", adjusted["ar"], 1),
                ("OD", "od", adjusted["od"], 1), ("HP", "hp", adjusted["hp"], 1)]
    od = float(beatmap.get("accuracy", 0) or 0)
    hp = float(beatmap.get("drain", 0) or 0)
    if ruleset == 1:
        still = apply_mods(0, 0, od, hp, 0, 0, "".join(m for m in mods if m not in _RATE_MODS))
        return [("OD", "od", still["od"], 1), ("HP", "hp", still["hp"], 1)]
    if ruleset == 2:
        return [("CS", "cs", adjusted["cs"], 1), ("AR", "ar", adjusted["ar"], 1), ("HP", "hp", adjusted["hp"], 1)]
    keys = key_count or (float(beatmap.get("cs") or 0) if beatmap.get("mode") == "mania" else 0)
    return [("KEYS", "cs", float(keys or 0), 0), ("OD", "od", od, 1), ("HP", "hp", hp, 1)]

async def _palette(osu_id) -> Optional[dict]:
    try:
        from services.render_farm.billing import palette_of, player_of_osu
        return await palette_of(await player_of_osu(osu_id), osu_id)
    except Exception:
        return None

async def build_recent_card_data(
    raw_score: dict,
    *,
    username: str,
    player_id: int,
    player_cover_url: str = "",
    requester_name: str = "",
    lang: str = "en",
    card_mode: str = "recent",
    client=None,
) -> Dict:
    beatmap = raw_score.get("beatmap", {}) or {}
    beatmapset = raw_score.get("beatmapset", {}) or {}
    ruleset = rulesets.of_score(raw_score)

    artist = beatmapset.get("artist", "Unknown")
    title = beatmapset.get("title", "Unknown")
    version = beatmap.get("version", "Unknown")
    stars = beatmap.get("difficulty_rating", 0.0)

    acc = raw_score.get("accuracy", 0) * 100
    passed = raw_score.get("passed", True)
    rank = raw_score.get("rank", "F") if passed else "F"
    pp = raw_score.get("pp") or 0.0
    combo = raw_score.get("max_combo", 0)

    raw_mods = raw_score.get("mods", [])
    mods_list = []
    for m in raw_mods:
        if isinstance(m, dict):
            mods_list.append(m.get("acronym", ""))
        else:
            mods_list.append(str(m))
    mods_joined = "".join(mods_list) if mods_list else ""


    stats = raw_score.get("statistics", {}) or {}
    counts = _hit_counts(ruleset, stats)
    misses = counts[-1][1]
    count_300 = stats.get("great") or stats.get("count_300") or 0
    count_100 = stats.get("ok") or stats.get("count_100") or 0
    count_50 = stats.get("meh") or stats.get("count_50") or 0
    beatmap_id = beatmap.get("id", 0)

    raw_cs = float(beatmap.get("cs", 0) or 0)
    raw_ar = float(beatmap.get("ar", 0) or 0)
    raw_od = float(beatmap.get("accuracy", 0) or 0)
    raw_hp = float(beatmap.get("drain", 0) or 0)
    raw_bpm = float(beatmap.get("bpm", 0) or 0)
    raw_length = int(beatmap.get("total_length", 0) or 0)
    adjusted = apply_mods(raw_cs, raw_ar, raw_od, raw_hp, raw_bpm, raw_length, mods_joined)

    pp_if_fc = 0.0
    pp_if_ss = 0.0
    modded_stars = stars

    total_objects = (
        (beatmap.get("count_circles", 0) or 0)
        + (beatmap.get("count_sliders", 0) or 0)
        + (beatmap.get("count_spinners", 0) or 0)
    )

    map_max_combo = int(beatmap.get("max_combo") or 0)
    pp_result = None
    try:
        pp_result = await calculate_pp(
            beatmap_id=beatmap_id,
            mods=raw_mods or mods_joined,
            statistics=stats or {"great": count_300, "ok": count_100, "meh": count_50, "miss": misses},
            accuracy=acc,
            combo=combo,
            checksum=beatmap.get("checksum"),
            legacy_total_score=raw_score.get("legacy_total_score") or None,
            is_legacy=bool(raw_score.get("legacy_score_id")),
            ruleset=ruleset,
        )
        if pp_result:
            pp_if_fc = pp_result["pp_if_fc"] or 0.0
            pp_if_ss = pp_result["pp_if_ss"] or 0.0

            if ruleset or not map_max_combo:
                map_max_combo = int(pp_result.get("max_combo") or 0)
            if not pp:

                pp = pp_result["pp_current"]
            elif pp_result.get("pp_current"):
                note_drift(raw_score.get("id"), beatmap_id, pp, pp_result)

                anchor = pp / pp_result["pp_current"]
                pp_if_fc = round(pp_if_fc * anchor, 2)
                pp_if_ss = round(pp_if_ss * anchor, 2)
    except Exception:
        logger.debug("build_recent_card_data: PP calculation failed", exc_info=True)

    key_count = ((pp_result or {}).get("attributes") or {}).get("key_count")
    if ruleset == 0:
        modded_stars = await star_rating.resolve(client, beatmap_id, raw_mods or mods_joined, stars, beatmap.get("checksum"))
    elif pp_result:
        modded_stars = pp_result["star_rating"]
    else:
        served = await assay_service.beatmap(beatmap_id, mods=raw_mods or mods_joined,
                                             checksum=beatmap.get("checksum"), ruleset=ruleset)
        modded_stars = served["star_rating"] if served else stars
        key_count = key_count or ((served or {}).get("attributes") or {}).get("key_count")

    return {
        "lang": lang,
        "card_mode": card_mode,
        "score_id": raw_score.get("id", 0),
        "username": username,
        "artist": artist,
        "title": title,
        "version": version,
        "star_rating": modded_stars,
        "mods": mods_joined,
        "rank_grade": rank,
        "accuracy": acc,
        "combo": combo,
        "misses": misses,
        "is_full_combo": reported_full_combo(raw_score),
        "pp": pp,
        "beatmap_id": beatmap_id,
        "beatmapset_id": beatmapset.get("id", 0),
        "max_combo": map_max_combo,

        "cs": adjusted["cs"],
        "ar": adjusted["ar"],
        "od": adjusted["od"],
        "hp": adjusted["hp"],
        "ruleset": ruleset,
        "hit_counts": counts,
        "details": _details(ruleset, beatmap, mods_list, adjusted, key_count),
        "judged_fraction": _judged_fraction(raw_score) if ruleset else None,
        "checksum": beatmap.get("checksum"),
        "bpm": adjusted["bpm"],
        "total_length": adjusted["total_length"],

        "total_score": _pick_score_value(raw_score),
        "score_client": _detect_client(raw_score),
        "top_place": None if card_mode == "top" else await _top_place(client, raw_score, player_id, ruleset),

        "mapper_name": beatmapset.get("creator", "Unknown"),
        "mapper_id": beatmapset.get("user_id", 0),

        "player_id": player_id,
        "player_cover_url": player_cover_url,
        "palette": await _palette(player_id),

        "count_300": count_300,
        "count_100": count_100,
        "count_50": count_50,
        "pp_if_fc": pp_if_fc,
        "pp_if_ss": pp_if_ss,

        "requester_name": requester_name,
        "beatmap_status": beatmap.get("status", ""),
        "played_at": raw_score.get("ended_at") or raw_score.get("created_at", ""),

        "passed": passed,
        "total_objects": total_objects,
    }
