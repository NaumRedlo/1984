import asyncio
from datetime import datetime, timezone
from io import BytesIO
from typing import Dict, List, Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from services.image import tint
from services.image import legibility
from services.image.constants import (
    ACCENT_GREEN,
    PP_SS,
    SANS_BOLD,
    NUM_BOLD,
    SANS_SEMI,
    SANS_REG,
    MPLUS_BOLD,
    MPLUS_REG,
    GRADE_COLORS,
)
from services.image.utils import (
    load_flag,
    load_icon,
    _find_font,
    cover_center_crop,
)
from services.image.render.profile import (
    CARD_M,
    COL_BG,
    COL_CARD,
    COL_CARD_BORDER,
    COL_PANEL,
    COL_PANEL_BORDER,
    COL_CORAL,
    COL_WHITE,
    COL_MUTED,
    _sp,
)
from utils.formatting.pp import round_pp

TP_W = 820

TP_H = 660
INNER_L = CARD_M + 28
INNER_R = TP_W - CARD_M - 28

HEAD_Y0 = CARD_M
HEAD_Y1 = 76
STRIP_Y0 = 92
STRIP_Y1 = 176
BODY_Y0 = 192
BODY_Y1 = TP_H - CARD_M - 12

ROWS_PER_PAGE = 5
ROW_CORNER_R = 12
GRADE_BADGE_R = 26

_TP_STRINGS = {
    "en": {
        "header": "TOP PLAYS",
        "no_scores": "No ranked plays yet",
    },
    "ru": {
        "header": "ЛУЧШИЕ РЕЗУЛЬТАТЫ",
        "no_scores": "Пока нет результатов на ранкнутых картах",
    },
}

def _tp_lang(data) -> dict:
    lang = (data.get("lang") or "en").lower()
    return _TP_STRINGS.get(lang, _TP_STRINGS["en"])

class TopPlaysCardMixin:

    def _tp_fonts(self) -> dict:
        cache = getattr(self, "_tp_font_cache", None)
        if cache is not None:
            return cache
        b = _find_font(SANS_BOLD)
        s = _find_font(SANS_SEMI) or b
        r = _find_font(SANS_REG) or b
        m = _find_font(NUM_BOLD) or b

        def mk(path, size, fallback):
            try:
                return ImageFont.truetype(path, size) if path else fallback
            except Exception:
                return fallback

        f = {
            "h_title": mk(b, 24, self.font_row),
            "name": mk(b, 28, self.font_big),
            "handle": mk(r, 16, self.font_subtitle),
            "row_title": mk(b, 17, self.font_row),
            "row_artist": mk(r, 14, self.font_small),
            "version_pill": mk(b, 12, self.font_stat_label),
            "row_meta": mk(s, 14, self.font_stat_label),
            "sr_chip": mk(b, 14, self.font_label),
            "grade_badge": mk(m, 24, self.font_label),
            "pp_big": mk(m, 24, self.font_row),
            "pp_lbl": mk(s, 13, self.font_stat_label),
            "client": mk(s, 12, self.font_stat_label),
        }

        mpb = _find_font(MPLUS_BOLD)
        mpr = _find_font(MPLUS_REG) or mpb

        def mfb(path, size):
            try:
                return ImageFont.truetype(path, size) if path else None
            except Exception:
                return None

        fb_map = getattr(self, "_fb_map", None)
        pxb = _find_font(SANS_BOLD)
        pxs = _find_font(SANS_SEMI) or pxb
        pxr = _find_font(SANS_REG) or pxb
        fb_cy_map = getattr(self, "_fb_cyrillic_map", None)

        sizes = {
            "h_title": (mpb, pxb, 24),
            "name": (mpb, pxb, 28), "handle": (mpr, pxr, 16),
            "row_title": (mpb, pxb, 17), "row_artist": (mpr, pxr, 14),
            "version_pill": (mpb, pxs, 12), "row_meta": (mpb, pxs, 14),
            "sr_chip": (mpb, pxb, 14),
            "grade_badge": (mpb, pxb, 24),
            "pp_big": (mpb, pxb, 24), "pp_lbl": (mpb, pxs, 13),
            "client": (mpb, pxs, 12),
        }
        if isinstance(fb_map, dict):
            for key, (mp_path, _, size) in sizes.items():
                fb_map[id(f[key])] = mfb(mp_path, size)
        if isinstance(fb_cy_map, dict):
            for key, (_, px_path, size) in sizes.items():
                fb_cy_map[id(f[key])] = mfb(px_path, size)

        self._tp_font_cache = f
        return f

    def generate_top_plays_card(self, data: Dict, avatar: Optional[Image.Image] = None,
                                 covers: Optional[List[Optional[Image.Image]]] = None,
                                 player_cover: Optional[Image.Image] = None) -> BytesIO:
        tint.wear(data.get("palette"))
        try:
            return self._top_plays_card(data, avatar, covers, player_cover)
        finally:
            tint.wear(None)

    def _top_plays_card(self, data, avatar, covers, player_cover) -> BytesIO:
        W, H = TP_W, TP_H
        img, draw = self._create_canvas(W, H)
        draw.rectangle([(0, 0), (W, H)], fill=COL_BG)
        self._pf_panel(img, (CARD_M, CARD_M, W - CARD_M, H - CARD_M),
                       radius=24, fill=COL_CARD, border=COL_CARD_BORDER)
        fonts = self._tp_fonts()

        self._tp_header(img, data, fonts)
        self._tp_strip(img, data, avatar, player_cover, fonts)
        self._tp_rows(img, data, fonts, covers or [])
        return self._save(img)

    async def generate_top_plays_card_async(self, data: Dict) -> BytesIO:
        from services.image.utils import download_image, _none_coro
        avatar_url = data.get("avatar_url")
        cover_url = data.get("cover_url")
        rows = data.get("rows", []) or []
        cover_urls = [
            f"https://assets.ppy.sh/beatmaps/{r['beatmapset_id']}/covers/cover.jpg" if r.get("beatmapset_id") else None
            for r in rows
        ]
        tasks = [
            download_image(avatar_url) if avatar_url else _none_coro(),
            download_image(cover_url) if cover_url else _none_coro(),
        ] + [download_image(u) if u else _none_coro() for u in cover_urls]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        def _ok(r):
            return r if not isinstance(r, Exception) and r is not None else None

        avatar = _ok(results[0])
        player_cover = _ok(results[1])
        covers = [_ok(r) for r in results[2:]]
        return await asyncio.to_thread(self.generate_top_plays_card, data, avatar, covers, player_cover)

    def _tp_header(self, img, data, fonts):
        draw = ImageDraw.Draw(img)
        S = _tp_lang(data)
        title = S["header"]
        sparkle = load_icon("startpp", 20)
        title_w = self._text_size(draw, title, fonts["h_title"])[0]
        gap = (sparkle.width + 10) if sparkle else 0
        total_w = gap + title_w
        start_x = (TP_W - total_w) // 2
        cy = (HEAD_Y0 + STRIP_Y0) // 2
        if sparkle:
            tinted = Image.new("RGBA", sparkle.size, tint.tone((228, 76, 76, 255)))
            tinted.putalpha(sparkle.split()[3])
            img.paste(tinted, (start_x, int(round(cy - sparkle.height / 2))), tinted)
            draw = ImageDraw.Draw(img)
        self._text_mid(draw, start_x + gap, cy, title, fonts["h_title"], COL_WHITE)

    def _tp_bg_wash(self, img, cover, x, y, w, h, *, radius, darken):
        if not cover or w <= 0 or h <= 0:
            return
        try:
            bg = cover_center_crop(cover, w, h).convert("RGBA")
        except Exception:
            return
        bg = legibility.calm(Image.alpha_composite(bg, Image.new("RGBA", (w, h), (16, 12, 14, darken))))
        mask = self._rounded_mask((w, h), radius)
        img.paste(bg.convert("RGB"), (x, y), mask)

    def _tp_strip(self, img, data, avatar, player_cover, fonts):
        self._pf_panel(img, (INNER_L, STRIP_Y0, INNER_R, STRIP_Y1), radius=14)
        self._tp_bg_wash(img, player_cover, INNER_L, STRIP_Y0, INNER_R - INNER_L, STRIP_Y1 - STRIP_Y0, radius=14, darken=190)
        draw = ImageDraw.Draw(img)

        d = 56
        ax, ay = INNER_L + 18, STRIP_Y0 + (STRIP_Y1 - STRIP_Y0 - d) // 2
        glow = Image.new("RGBA", (d + 40, d + 40), (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse((20 - 8, 20 - 8, 20 + d + 8, 20 + d + 8), fill=tint.tone((228, 72, 72, tint.glow(120))))
        glow = glow.filter(ImageFilter.GaussianBlur(8))
        img.paste(glow, (ax - 20, ay - 20), glow)
        if avatar:
            av = avatar.resize((d, d), Image.LANCZOS).convert("RGBA")
            cmask = Image.new("L", (d, d), 0)
            ImageDraw.Draw(cmask).ellipse((0, 0, d - 1, d - 1), fill=255)
            img.paste(av, (ax, ay), cmask)
        else:
            self._aa_ellipse_fill(img, (ax, ay, ax + d, ay + d), fill=(52, 40, 42))
        self._tinted_ring(img, (ax, ay, ax + d, ay + d), (228, 76, 76), 3)
        if data.get("ruleset") in (1, 2, 3):
            self._pf_ruleset_badge(img, int(round(ax + d / 2 + d / 2 * 0.7071)), int(round(ay + d / 2 + d / 2 * 0.7071)), data["ruleset"], side=28)
        draw = ImageDraw.Draw(img)

        tx = ax + d + 16
        name = str(data.get("username", "???"))
        self._draw_text(draw, (tx, STRIP_Y0 + 18), name, fonts["name"], COL_WHITE)
        yy = STRIP_Y0 + 50
        handle = data.get("handle")
        label_x = tx
        if handle:
            self._draw_text(draw, (tx, yy), handle, fonts["handle"], (188, 150, 152))
            label_x = tx + self._text_size(draw, handle, fonts["handle"])[0] + 10
        flag = load_flag(str(data.get("country", "") or ""), height=16)
        if flag:
            img.paste(flag, (label_x, yy + 2), flag)
            draw = ImageDraw.Draw(img)

    def _tp_rows(self, img, data, fonts, covers: List[Optional[Image.Image]]):
        rows = data.get("rows", []) or []
        S = _tp_lang(data)
        draw = ImageDraw.Draw(img)
        if not rows:
            self._text_center(draw, (INNER_L + INNER_R) // 2, (BODY_Y0 + BODY_Y1) // 2,
                              S["no_scores"], fonts["row_title"], COL_MUTED)
            return
        avail = BODY_Y1 - BODY_Y0
        rh = avail / ROWS_PER_PAGE
        for i in range(min(ROWS_PER_PAGE, len(rows))):
            ry = int(BODY_Y0 + i * rh)
            cover = covers[i] if i < len(covers) else None
            self._tp_row(img, INNER_L, ry, INNER_R - INNER_L, int(rh) - 9, rows[i], fonts, cover)

    def _tp_row(self, img, x, y, w, h, t, fonts, cover=None):
        self._pf_panel(img, (x, y, x + w, y + h), radius=ROW_CORNER_R, fill=COL_PANEL, border=COL_PANEL_BORDER)
        self._tp_bg_wash(img, cover, x, y, w, h, radius=ROW_CORNER_R, darken=200)
        mid = y + h // 2

        badge_cx = x + 16 + GRADE_BADGE_R
        self._tp_grade_badge(img, badge_cx, mid, t.get("rank", "F") or "F", fonts)

        pp_txt = str(round_pp(t.get("pp") or 0))
        draw = ImageDraw.Draw(img)
        pp_right = x + w - 18
        pp_w = self._text_size(draw, pp_txt, fonts["pp_big"])[0]
        suffix_w = self._text_size(draw, "pp", fonts["pp_lbl"])[0]

        client = t.get("client")
        pp_cy = mid - 7 if client else mid
        big_top, big_bot = draw.textbbox((0, 0), "H", font=fonts["pp_big"])[1::2]
        base = pp_cy + (big_bot - big_top) / 2
        lbl_top, lbl_bot = draw.textbbox((0, 0), "H", font=fonts["pp_lbl"])[1::2]
        self._text_mid(draw, pp_right, base - (lbl_bot - lbl_top) / 2, "pp", fonts["pp_lbl"], COL_MUTED, align="right")
        pp_color = tint.tone(COL_CORAL)
        if t.get("rank") in ("X", "XH", "SS", "SSH"):
            pp_color = PP_SS
        elif t.get("is_fc"):
            pp_color = ACCENT_GREEN
        pp_left = self._text_mid(draw, pp_right - suffix_w - 4, pp_cy, pp_txt, fonts["pp_big"], pp_color,
                                 align="right") - pp_w
        if client:
            self._text_mid(draw, pp_right, base + 14, client, fonts["client"], COL_MUTED, align="right")

        text_x = badge_cx + GRADE_BADGE_R + 18
        text_right = pp_left - 16
        self._tp_row_text_and_chips(img, text_x, y, h, text_right, t, fonts)

    def _tp_grade_badge(self, img, cx, cy, grade, fonts):
        col = GRADE_COLORS.get(grade, GRADE_COLORS.get("F", COL_MUTED))
        r = GRADE_BADGE_R
        pad = 10
        gs = (r + pad) * 2
        glow = Image.new("RGBA", (gs, gs), (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse((pad - 4, pad - 4, gs - pad + 4, gs - pad + 4), fill=col + (110,))
        glow = glow.filter(ImageFilter.GaussianBlur(6))
        img.paste(glow, (cx - gs // 2, cy - gs // 2), glow)
        self._aa_ellipse_fill(img, (cx - r, cy - r, cx + r, cy + r), fill=(22, 17, 19))
        self._aa_ellipse_outline(img, (cx - r, cy - r, cx + r, cy + r), outline=col, width=3)
        draw = ImageDraw.Draw(img)
        label = "SS" if grade in ("X", "XH") else ("S" if grade in ("S", "SH") else grade)
        self._text_center(draw, cx, self._tp_cy(label, fonts["grade_badge"], cy), label, fonts["grade_badge"], col)

    def _tp_row_text_and_chips(self, img, x, y, h, right_limit, t, fonts):
        draw = ImageDraw.Draw(img)
        max_w = right_limit - x
        title = t.get("title") or "?"
        version = t.get("version") or ""
        vlabel = ""
        vpw = 0
        if version:
            vlabel = version if len(version) <= 18 else version[:17] + "…"
            vpw = self._text_size(draw, vlabel, fonts["version_pill"])[0] + 16
        title_max_w = max_w - (vpw + 10 if vpw else 0)
        title = self._tp_ellipsize(draw, title, fonts["row_title"], title_max_w)
        t_cy = y + 17
        tpx = self._text_mid(draw, x, t_cy, title, fonts["row_title"], COL_WHITE) + 10
        draw = ImageDraw.Draw(img)
        if vlabel:
            if tpx + vpw <= x + max_w:
                vcy = t_cy
                self._aa_rounded_fill(img, (tpx, vcy - 10, tpx + vpw, vcy + 10), radius=10, fill=(70, 90, 150))
                draw = ImageDraw.Draw(img)
                self._text_mid(draw, tpx + vpw / 2, vcy, vlabel, fonts["version_pill"], (235, 240, 255), align="center")

        artist = t.get("artist") or ""
        if artist:
            art_txt = self._tp_ellipsize(draw, artist, fonts["row_artist"], max_w)
            self._text_mid(draw, x, y + 37, art_txt, fonts["row_artist"], (200, 196, 204))
            draw = ImageDraw.Draw(img)

        chip_y = y + h - 28
        chip_cy = chip_y + 10

        sr = t.get("eff_sr") or t.get("star_rating", 0.0)
        cxp = self._draw_sr_pill(img, x, chip_y, sr, fonts["sr_chip"], height=24, center_y=chip_cy) - 4
        draw = ImageDraw.Draw(img)
        for m in t.get("mods", []):
            if m in ("CL", "NM"):
                continue
            cxp = self._tt_mod_pill(img, cxp, chip_cy, m, dim=False) + 6
            draw = ImageDraw.Draw(img)
        acc_txt = f"{t.get('accuracy', 0.0):.2f}%"
        cxp = self._text_mid(draw, cxp + 4, chip_cy, acc_txt, fonts["row_meta"], (208, 206, 214)) + 20
        combo_txt = f"{_sp(t.get('max_combo', 0))}x"
        self._text_mid(draw, cxp, chip_cy, combo_txt, fonts["row_meta"], COL_MUTED)

    def _tp_cy(self, text, font, yc):
        try:
            _, a, _, b = font.getbbox(text)
        except Exception:
            a, b = 0, getattr(font, "size", 16)
        return int(yc - (a + b) / 2)

    def _tp_ellipsize(self, draw, text, font, max_w):
        if max_w <= 0 or self._text_size(draw, text, font)[0] <= max_w:
            return text
        disp = text
        while len(disp) > 1 and self._text_size(draw, disp + "…", font)[0] > max_w:
            disp = disp[:-1]
        return disp + "…"

def build_top_plays_card_data(
    username: str,
    handle: Optional[str],
    country: Optional[str],
    built_list: List[Dict],
    *,
    page: int = 0,
    avatar_url: Optional[str] = None,
    cover_url: Optional[str] = None,
    lang: str = "en",
    global_rank: Optional[int] = None,
    player_pp: Optional[float] = None,
    accuracy: Optional[float] = None,
) -> Dict:
    total_pages = max(1, (len(built_list) + ROWS_PER_PAGE - 1) // ROWS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    rows = built_list[page * ROWS_PER_PAGE:(page + 1) * ROWS_PER_PAGE]
    return {
        "username": username,
        "handle": handle,
        "country": country,
        "avatar_url": avatar_url,
        "cover_url": cover_url,
        "global_rank": global_rank,
        "player_pp": player_pp,
        "accuracy": accuracy,
        "updated_at": datetime.now(timezone.utc),
        "lang": lang,
        "page": page,
        "total_pages": total_pages,
        "rows": rows,
    }
