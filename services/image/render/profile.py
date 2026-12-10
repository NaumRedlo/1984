import asyncio
from datetime import datetime, timezone
from io import BytesIO
from typing import Dict, Optional, List

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from services.image import tint
from services.image import colors
from services.image.constants import (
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
    _none_coro,
    download_image,
    cover_center_crop,
)

from utils.formatting.pp import round_pp

DASH_W = 1280
DASH_H = 900
CARD_M = 16
CARD_PAD = 28
INNER_L = CARD_M + CARD_PAD
INNER_R = DASH_W - CARD_M - CARD_PAD

HERO_BOTTOM = 300
STATS_Y0, STATS_Y1 = 316, 430
MID_Y0 = 446
PANEL_Y1 = 846
SPLIT_X = 680
LEFT_X0, LEFT_X1 = INNER_L, SPLIT_X - 8
RIGHT_X0, RIGHT_X1 = SPLIT_X + 8, INNER_R

COL_BG = colors.BG
COL_CARD = colors.CARD
COL_CARD_BORDER = colors.CARD_BORDER
COL_PANEL = colors.PANEL
COL_PANEL_BORDER = colors.PANEL_BORDER
COL_RED = colors.ACCENT
COL_CORAL = colors.ACCENT_PP
COL_WHITE = colors.TEXT_PRIMARY
COL_MUTED = colors.TEXT_MUTED
COL_GREEN = colors.POSITIVE
COL_TRACK = colors.GREY_TRACK
COL_DIVIDER = colors.DIVIDER
COL_HEART = colors.HEART

GRADES = [
    ("A", "a", GRADE_COLORS["A"]),
    ("S", "s", GRADE_COLORS["S"]),
    ("S", "sh", GRADE_COLORS["SH"]),
    ("SS", "ss", GRADE_COLORS["X"]),
    ("SS", "ssh", GRADE_COLORS["XH"]),
]

_PF_STRINGS = {
    "en": {
        "global_ranking": "Global Ranking", "country_ranking": "Country Ranking",
        "unknown_country": "Unknown", "level": "Level", "performance": "Performance",
        "accuracy": "Accuracy", "play_count": "Play Count",
        "join_date": "Join Date", "last_seen": "Last Seen",
        "online": "Online", "hidden": "Hidden",
        "grades": "GRADES", "top_plays": "TOP PLAYS", "player_stats": "PLAYER STATS",
        "rank_history": "RANK HISTORY", "total_maps": "TOTAL GRADES:",
        "total_hits": "Total Hits", "avg_hits": "Avg Hits / Play",
        "max_combo": "Maximum Combo", "replays_watched": "Replays Watched by Others",
        "total_score": "Total Score", "hours_played": "Hours Played",
        "not_enough_data": "Not enough data",
        "axis_90d": "90 days ago", "axis_60d": "60 days ago",
        "axis_30d": "30 days ago", "axis_now": "now",
        "hours_suffix": "h",
    },
    "ru": {
        "global_ranking": "Мировой рейтинг", "country_ranking": "Рейтинг страны",
        "unknown_country": "Неизвестно", "level": "Уровень", "performance": "PP",
        "accuracy": "Точность", "play_count": "Сыграно игр",
        "join_date": "Дата регистрации", "last_seen": "Последний визит",
        "online": "В сети", "hidden": "Скрыто",

        "grades": "ОЦЕНКИ", "top_plays": "ЛУЧШИЕ РЕЗУЛЬТАТЫ", "player_stats": "СТАТИСТИКА ИГРОКА",
        "rank_history": "ИСТОРИЯ РЕЙТИНГА", "total_maps": "ВСЕГО ОЦЕНОК:",
        "total_hits": "Всего попаданий", "avg_hits": "Ср. попаданий на игру",
        "max_combo": "Макс. комбо", "replays_watched": "Просмотров реплеев",
        "total_score": "Всего очков", "hours_played": "Часов в игре",
        "not_enough_data": "Недостаточно данных",
        "axis_90d": "90 дн. назад", "axis_60d": "60 дн. назад",
        "axis_30d": "30 дн. назад", "axis_now": "сейчас",
        "hours_suffix": "ч",
    },
}

def _pf_lang(data) -> dict:
    lang = (data.get("lang") or "en").lower()
    return _PF_STRINGS.get(lang, _PF_STRINGS["en"])

def _sp(n) -> str:
    try:
        return f"{int(n):,}".replace(",", " ")
    except Exception:
        return str(n)

def _fmt_date(iso: Optional[str]) -> str:
    if not iso:
        return "—"
    try:
        date_part = str(iso).split("T")[0]
        y, m, d = date_part.split("-")[:3]
        return f"{d}.{m}.{y}"
    except Exception:
        return "—"

def _fmt_last_seen(iso: Optional[str], lang: str = "en") -> str:
    S = _PF_STRINGS.get((lang or "en").lower(), _PF_STRINGS["en"])
    if not iso:
        return S["hidden"]
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except Exception:
        return _fmt_date(iso)
    secs = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
    ru = (lang or "en").lower() == "ru"
    if secs < 60:
        return f"{int(secs)}с назад" if ru else f"{int(secs)}s ago"
    if secs < 3600:
        return f"{int(secs // 60)}м назад" if ru else f"{int(secs // 60)}m ago"
    if secs < 86400:
        return f"{int(secs // 3600)}ч назад" if ru else f"{int(secs // 3600)}h ago"
    days = secs / 86400
    if days < 7:
        return f"{int(days)}д назад" if ru else f"{int(days)}d ago"
    if days < 35:
        return f"{int(days // 7)}нед назад" if ru else f"{int(days // 7)}w ago"
    return _fmt_date(iso)

def _grade_color(g: str):
    g = (g or "").upper()
    key = {"SS": "X", "SSH": "XH"}.get(g, g)
    return GRADE_COLORS.get(key, GRADE_COLORS["F"])

def _grade_letter(g: str) -> str:
    g = (g or "").upper()
    return {"X": "X", "XH": "X", "SS": "X", "SSH": "X", "S": "S", "SH": "S"}.get(g, g)

class ProfileCardMixin:

    def _pf_fonts(self) -> dict:
        cache = getattr(self, "_pf_font_cache", None)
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
            "name": mk(b, 58, self.font_big),
            "handle": mk(r, 28, self.font_subtitle),
            "country": mk(s, 23, self.font_subtitle),
            "country_sm": mk(s, 20, self.font_subtitle),
            "atitle": mk(b, 33, self.font_big),
            "rank_val": mk(m, 48, self.font_big),
            "rank_lbl": mk(s, 20, self.font_label),
            "country_val": mk(m, 42, self.font_big),
            "title": mk(s, 18, self.font_stat_label),
            "stat_val": mk(m, 36, self.font_stat_value),
            "stat_lbl": mk(s, 16, self.font_stat_label),
            "grade": mk(m, 34, self.font_row),
            "count": mk(m, 20, self.font_label),
            "ps_lbl": mk(r, 19, self.font_label),
            "ps_val": mk(m, 19, self.font_row),
            "poster_pp": mk(m, 16, self.font_row),
            "poster_acc": mk(r, 13, self.font_small),
            "poster_grade": mk(m, 40, self.font_grade),
            "poster_grade_ss": mk(m, 30, self.font_grade),
            "poster_pp_sm": mk(m, 14, self.font_row),
            "axis": mk(r, 14, self.font_small),
            "pill": mk(b, 18, self.font_label),
            "footer": mk(r, 17, self.font_small),
            "total": mk(s, 17, self.font_stat_label),
        }

        mpb = _find_font(MPLUS_BOLD)
        mpr = _find_font(MPLUS_REG) or mpb

        def mfb(path, size):
            try:
                return ImageFont.truetype(path, size) if path else None
            except Exception:
                return None

        fb_map = getattr(self, "_fb_map", None)
        if isinstance(fb_map, dict):
            fb_map[id(f["name"])] = mfb(mpb, 58)
            fb_map[id(f["handle"])] = mfb(mpr, 28)
            fb_map[id(f["country"])] = mfb(mpr, 23)
            fb_map[id(f["country_sm"])] = mfb(mpr, 20)

        pxb = _find_font(SANS_BOLD)
        pxs = _find_font(SANS_SEMI) or pxb
        pxr = _find_font(SANS_REG) or pxb
        fb_cy_map = getattr(self, "_fb_cyrillic_map", None)
        if isinstance(fb_cy_map, dict):
            cy_sizes = {
                "name": (pxb, 58), "handle": (pxr, 28), "country": (pxs, 23), "country_sm": (pxs, 20),
                "atitle": (pxb, 33), "rank_lbl": (pxs, 20), "title": (pxs, 18),
                "stat_lbl": (pxs, 16), "ps_lbl": (pxr, 19), "ps_val": (pxb, 19),
                "axis": (pxr, 14), "total": (pxs, 17),
            }
            for key, (path, size) in cy_sizes.items():
                fb_cy_map[id(f[key])] = mfb(path, size)

        self._pf_font_cache = f
        return f

    def generate_profile_dashboard(
        self,
        data: Dict,
        avatar: Optional[Image.Image] = None,
        cover: Optional[Image.Image] = None,
        top_bg_images: Optional[List[Optional[Image.Image]]] = None,
    ) -> BytesIO:
        tint.wear(data.get("palette"))
        try:
            return self._profile_dashboard(data, avatar, cover, top_bg_images)
        finally:
            tint.wear(None)

    def _profile_dashboard(self, data, avatar, cover, top_bg_images) -> BytesIO:
        W, H = DASH_W, DASH_H
        img, draw = self._create_canvas(W, H)
        draw.rectangle([(0, 0), (W, H)], fill=tint.ground(COL_BG))

        self._pf_panel(img, (CARD_M, CARD_M, W - CARD_M, H - CARD_M),
                       radius=24, fill=tint.ground(COL_CARD), border=tint.ground(COL_CARD_BORDER))
        draw = ImageDraw.Draw(img)
        fonts = self._pf_fonts()

        self._pf_hero(img, data, avatar, cover, fonts)
        self._pf_stats_strip(img, data, fonts)
        self._pf_left_panel(img, data, top_bg_images, fonts)
        self._pf_right_panel(img, data, fonts)

        self._aa_rounded_outline(img, (CARD_M, CARD_M, W - CARD_M, H - CARD_M),
                                 radius=24, outline=tint.ground(COL_CARD_BORDER), width=1)

        return self._save(img)

    async def generate_profile_dashboard_async(self, data: Dict) -> BytesIO:
        avatar_url = data.get("avatar_url")
        cover_url = data.get("cover_url")
        scores = (data.get("top_scores", []) or [])[:5]
        cover_urls = []
        for sc in scores:
            bsid = sc.get("beatmapset_id", 0)
            cover_urls.append(
                f"https://assets.ppy.sh/beatmaps/{bsid}/covers/cover.jpg" if bsid else None
            )

        team = data.get("team") or {}
        flag_url = team.get("flag_url") if data.get("team_flag") is None else None
        tasks = [
            download_image(avatar_url) if avatar_url else _none_coro(),
            download_image(cover_url) if cover_url else _none_coro(),
            download_image(flag_url) if flag_url else _none_coro(),
        ] + [download_image(u) if u else _none_coro() for u in cover_urls]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        def _ok(r):
            return r if not isinstance(r, Exception) and r is not None else None

        avatar = _ok(results[0])
        cover = _ok(results[1])
        if flag_url and _ok(results[2]) is not None:
            data = dict(data, team_flag=_ok(results[2]))
        top_bg_images = [_ok(r) for r in results[3:]]

        return await asyncio.to_thread(
            self.generate_profile_dashboard, data, avatar, cover, top_bg_images
        )

    def _pf_panel(self, img, box, *, radius=16, fill=COL_PANEL, border=COL_PANEL_BORDER):
        fill, border = tint.ground(fill), tint.ground(border) if border else border
        self._aa_rounded_fill(img, box, radius=radius, fill=fill)
        if border:
            self._aa_rounded_outline(img, box, radius=radius, outline=border, width=1)

    def _pf_title(self, img, draw, x, cy, title, font, data):
        palette = data.get("title_palette")
        colour = data.get("title_color") or tint.tone(COL_RED)
        if not palette or int(palette.get("stage") or 1) < 2:
            self._text_mid(draw, x, cy, title, font, colour)
            return
        layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
        right = self._text_mid(ImageDraw.Draw(layer), x, cy, title, font, (255, 255, 255))
        left, top, _, bottom = layer.getbbox() or (int(x), 0, right, 1)
        held = tint.worn()
        tint.wear(palette)
        try:
            fill = tint.strip(max(1, right - left), max(1, bottom - top), (226, 72, 72), diagonal=True)
        finally:
            tint.wear(held)
        mask = layer.getchannel("A").crop((left, top, left + fill.width, top + fill.height))
        img.paste(fill, (left, top), mask)

    def _pf_section_title(self, draw, x, y, text, fonts):
        self._draw_text(draw, (x, y), text, fonts["title"], COL_WHITE)

    def _pf_hero(self, img, data, avatar, cover, fonts):
        S = _pf_lang(data)
        cw = DASH_W - 2 * CARD_M
        hero_h = HERO_BOTTOM - CARD_M

        if cover:
            try:
                bled = self._cover_bleed(cover, cw, hero_h, darken_alpha=96, radius=24)
                img.paste(bled.convert("RGB"), (CARD_M, CARD_M), bled)
            except Exception:
                pass
        draw = ImageDraw.Draw(img)

        d = 212
        ax, ay = 46, 46
        glow = Image.new("RGBA", (d + 80, d + 80), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow)
        gd.ellipse((40 - 16, 40 - 16, 40 + d + 16, 40 + d + 16), fill=tint.tone((228, 72, 72, tint.glow(150))))
        glow = glow.filter(ImageFilter.GaussianBlur(18))
        img.paste(glow, (ax - 40, ay - 40), glow)
        if avatar:
            av = avatar.resize((d, d), Image.LANCZOS).convert("RGBA")
            cmask = Image.new("L", (d, d), 0)
            ImageDraw.Draw(cmask).ellipse((0, 0, d - 1, d - 1), fill=255)
            img.paste(av, (ax, ay), cmask)
        else:
            self._aa_ellipse_fill(img, (ax, ay, ax + d, ay + d), fill=(52, 40, 42))
        self._tinted_ring(img, (ax, ay, ax + d, ay + d), (228, 76, 76), 7)
        if data.get("ruleset") in (1, 2, 3):
            corner = int(round(ax + d / 2 + d / 2 * 0.7071))
            self._pf_ruleset_badge(img, corner, corner, data["ruleset"])
        draw = ImageDraw.Draw(img)

        nx = ax + d + 28
        name = str(data.get("username", "???"))
        handle = data.get("handle")
        title = data.get("title")
        team = data.get("team") if data.get("team_flag") is not None or (data.get("team") or {}).get("name") else None
        if team:
            lines = [("name", 52)] + ([("handle", 38)] if handle else []) + ([("title", 42)] if title else [])
            lines += [("country", 32), ("team", 0)]
        else:
            lines = [("name", 56)] + ([("handle", 42)] if handle else []) + ([("title", 46)] if title else [])
            lines.append(("country", 0))
        span = sum(step for _, step in lines)
        cy = ay + d / 2 - span / 2
        for kind, step in lines:
            if kind == "name":
                nr = self._text_mid(draw, nx, cy, name, fonts["name"], COL_WHITE)
                mark = data.get("dossier_mark")
                if mark:
                    nr = self._pf_dossier_mark(img, nr + 24, cy + self._cap_shift(fonts["name"]), mark)
                if data.get("is_supporter"):
                    self._pf_supporter_badge(img, nr + 14, int(round(cy)), int(data.get("support_level") or 1))
            elif kind == "handle":
                self._text_mid(draw, nx, cy, handle, fonts["handle"], tint.ground((188, 150, 152)))
            elif kind == "title":
                self._pf_title(img, draw, nx, cy, title, fonts["atitle"], data)
            elif kind == "team":
                self._pf_team_line(img, team, data.get("team_flag"), nx, cy, fonts)
            else:
                self._pf_country_line(img, data, nx, cy, fonts, S, small=bool(team))
            draw = ImageDraw.Draw(img)
            cy += step

        rank_x = 872
        gr = data.get("global_rank", 0) or 0
        cr = data.get("country_rank", 0) or 0
        self._draw_text(draw, (rank_x, 56), S["global_ranking"], fonts["rank_lbl"], tint.ground(COL_MUTED))
        self._draw_text(draw, (rank_x, 80), f"#{_sp(gr)}" if gr else "—", fonts["rank_val"], COL_WHITE)
        self._draw_text(draw, (rank_x, 182), S["country_ranking"], fonts["rank_lbl"], tint.ground(COL_MUTED))
        self._draw_text(draw, (rank_x, 206), f"#{_sp(cr)}" if cr else "—", fonts["country_val"], tint.tone(COL_CORAL))

    def _pf_country_line(self, img, data, x, cy, fonts, S, small=False):
        flag = load_flag(str(data.get("country", "") or ""), height=24 if small else 30)
        cur = x
        if flag:
            fy = int(round(cy - flag.height / 2))
            self._aa_rounded_outline(img, (x, fy, x + flag.width, fy + flag.height),
                                     radius=4, outline=(82, 58, 60), width=1)
            img.paste(flag, (x, fy), flag)
            cur = x + flag.width + (12 if small else 14)
        raw_cc = str(data.get("country", "") or "").strip()
        cname = data.get("country_name") or (
            raw_cc.upper() if raw_cc and raw_cc not in ("—", "__", "--") else ""
        )
        if not cname or cname in ("—", "__", "--"):
            cname = S["unknown_country"]
        return self._text_mid(ImageDraw.Draw(img), cur, cy, cname, fonts["country_sm" if small else "country"], COL_WHITE)

    def _pf_team_line(self, img, team, flag, x, cy, fonts):
        cur = self._team_flag(img, x, cy, flag, 24)
        cur = cur + 12 if cur != int(round(x)) else cur
        draw = ImageDraw.Draw(img)
        cur = self._text_mid(draw, cur, cy, team.get("name") or "", fonts["country_sm"], COL_WHITE)
        tag = team.get("short_name")
        if tag and tag.lower() != (team.get("name") or "").lower():
            cur = self._text_mid(draw, cur + 10, cy, tag, fonts["country_sm"], tint.ground(COL_MUTED))
        return cur

    def _pf_ruleset_badge(self, img, cx, cy, ruleset, side=64):
        k = 4
        big = side * k
        badge = Image.new("RGBA", (big, big), (0, 0, 0, 0))
        g = ImageDraw.Draw(badge)
        g.ellipse((0, 0, big - 1, big - 1), fill=tint.ground(COL_PANEL))
        edge = max(2 * k, round(big * 0.07))
        g.ellipse((edge, edge, big - 1 - edge, big - 1 - edge), fill=tint.tone((228, 76, 76)))
        white = (255, 255, 255, 255)
        c = big / 2
        small = side < 40
        r = (big / 2 - edge) * (0.8 if small else 0.72)
        stroke = max(r * (0.2 if small else 0.16), 1.6 * k)

        def disc(x, y, radius):
            g.ellipse((c + x - radius, c + y - radius, c + x + radius, c + y + radius), fill=white)

        def bar(x, half, wide=r * (0.25 if small else 0.21)):
            g.rounded_rectangle((c + x - wide / 2, c - half, c + x + wide / 2, c + half), radius=wide / 2, fill=white)

        g.ellipse((c - r, c - r, c + r, c + r), outline=white, width=round(stroke))
        if ruleset == 3:
            bar(0.0, r * 0.63)
            bar(-r * 0.33, r * 0.33)
            bar(r * 0.33, r * 0.33)
        elif ruleset == 1:
            inner = r * 0.63
            g.ellipse((c - inner, c - inner, c + inner, c + inner), outline=white, width=round(r * (0.22 if small else 0.19)))
            bar(0.0, inner - r * 0.05)
        elif ruleset == 2:
            for x, y in ((-r * 0.13, -r * 0.32), (r * 0.23, 0.0), (-r * 0.13, r * 0.32)):
                disc(x, y, r * (0.2 if small else 0.17))
        else:
            disc(0.0, 0.0, r * 0.5)
        badge = badge.resize((side, side), Image.LANCZOS)
        img.paste(badge, (cx - side // 2, cy - side // 2), badge)

    def _pf_dossier_mark(self, img, x, cy, mark):
        return self._subscriber_mark(img, x, cy, mark, 36)

    def _pf_supporter_badge(self, img, x, cy, level=1):
        hearts = max(1, min(3, level))
        ph, pw = 42, 68 + (hearts - 1) * 34
        y0 = cy - ph // 2
        glow = Image.new("RGBA", (pw + 40, ph + 40), (0, 0, 0, 0))
        ImageDraw.Draw(glow).rounded_rectangle(
            (20, 20, 20 + pw, 20 + ph), radius=ph // 2, fill=(255, 110, 178, 130))
        glow = glow.filter(ImageFilter.GaussianBlur(10))
        img.paste(glow, (x - 20, y0 - 20), glow)
        self._aa_rounded_fill(img, (x, y0, x + pw, y0 + ph), radius=ph // 2, fill=COL_HEART)
        heart = load_icon("heart", 32)
        if heart:
            white = Image.new("RGBA", heart.size, (255, 255, 255, 255))
            white.putalpha(heart.split()[3])
            gap = 2
            row = hearts * heart.width + (hearts - 1) * gap
            hx = x + (pw - row) // 2
            for _ in range(hearts):
                img.paste(white, (hx, y0 + (ph - heart.height) // 2), white)
                hx += heart.width + gap

    def _pf_stats_strip(self, img, data, fonts):
        S = _pf_lang(data)
        self._pf_panel(img, (INNER_L, STATS_Y0, INNER_R, STATS_Y1), radius=14)
        draw = ImageDraw.Draw(img)
        y_lbl = STATS_Y0 + 18
        y_val = STATS_Y0 + 44

        pp = data.get("pp", 0) or 0
        cols = [
            (72, S["performance"], f"{_sp(round_pp(pp))}pp" if pp else "—", COL_WHITE),
            (286, S["accuracy"], f"{(data.get('accuracy', 0) or 0):.2f}%", COL_WHITE),
            (496, S["play_count"], _sp(data.get("play_count", 0) or 0), COL_WHITE),
        ]
        for x, label, value, vcol in cols:
            self._draw_text(draw, (x, y_lbl), label, fonts["stat_lbl"], tint.ground(COL_MUTED))
            self._draw_text(draw, (x, y_val), value, fonts["stat_val"], vcol)

        lx = 700
        level = data.get("level", 0) or 0
        prog = data.get("level_progress", 0) or 0
        self._draw_text(draw, (lx, y_lbl), S["level"], fonts["stat_lbl"], tint.ground(COL_MUTED))
        lvl_str = str(level)
        lvw, lvh = self._text_size(draw, lvl_str, fonts["stat_val"])
        self._draw_text(draw, (lx, y_val), lvl_str, fonts["stat_val"], tint.tone(COL_CORAL))

        pct = f"{int(prog)}%"
        pct_w = self._text_size(draw, pct, fonts["count"])[0]
        bar_x0, bar_x1 = lx + lvw + 18, 968 - pct_w - 12
        bar_h = 10

        try:
            _, gy0, _, gy1 = fonts["stat_val"].getbbox(lvl_str)
        except Exception:
            gy0, gy1 = 0, lvh
        bar_cy = y_val + (gy0 + gy1) / 2
        bar_y = int(round(bar_cy - bar_h / 2))
        self._aa_rounded_fill(img, (bar_x0, bar_y, bar_x1, bar_y + bar_h), radius=5, fill=COL_TRACK)
        inner = int((bar_x1 - bar_x0) * max(0, min(100, prog)) / 100)
        if inner > 6:
            if tint.shimmers():
                img.paste(tint.strip(inner, bar_h, (226, 72, 72)), (bar_x0, bar_y), self._rounded_mask((inner, bar_h), 5))
            else:
                self._pf_hgrad(img, bar_x0, bar_y, inner, bar_h, *tint.tones((200, 52, 52), (240, 124, 96)), radius=5)
        draw = ImageDraw.Draw(img)

        self._text_mid(draw, 968, bar_cy, pct, fonts["count"], tint.tone(COL_CORAL), align="right")

        jx = 1020
        lines = (14, 34, 62, 82)
        ink_top = lines[0] + draw.textbbox((0, 0), "H", font=fonts["stat_lbl"])[1]
        ink_bottom = lines[3] + draw.textbbox((0, 0), "0", font=fonts["ps_val"])[3]
        jy = STATS_Y0 + int(round((STATS_Y1 - STATS_Y0 - ink_top - ink_bottom) / 2))
        self._draw_text(draw, (jx, jy + lines[0]), S["join_date"], fonts["stat_lbl"], tint.ground(COL_MUTED))
        self._draw_text(draw, (jx, jy + lines[1]), _fmt_date(data.get("join_date")), fonts["ps_val"], COL_WHITE)
        self._draw_text(draw, (jx, jy + lines[2]), S["last_seen"], fonts["stat_lbl"], tint.ground(COL_MUTED))
        lang = data.get("lang") or "en"
        if data.get("is_online"):
            seen_text, seen_col = S["online"], COL_GREEN
        else:
            seen_text = _fmt_last_seen(data.get("last_visit"), lang)
            seen_col = tint.ground(COL_MUTED) if seen_text == S["hidden"] else COL_WHITE
        self._draw_text(draw, (jx, jy + lines[3]), seen_text, fonts["ps_val"], seen_col)

    def _pf_left_panel(self, img, data, top_bg_images, fonts):
        S = _pf_lang(data)
        self._pf_panel(img, (LEFT_X0, MID_Y0, LEFT_X1, PANEL_Y1), radius=16)
        draw = ImageDraw.Draw(img)
        cx0 = LEFT_X0 + 28
        cx1 = LEFT_X1 - 28
        self._pf_section_title(draw, cx0, MID_Y0 + 20, S["grades"], fonts)

        gc = data.get("grade_counts", {}) or {}

        def gcount(key):
            return int(gc.get(key, 0) or 0)

        width = cx1 - cx0
        slot = width / len(GRADES)
        circ_top = MID_Y0 + 52
        cd = 52

        cyl = circ_top + cd // 2
        glow = Image.new("RGBA", img.size, (0, 0, 0, 0))
        gdraw = ImageDraw.Draw(glow)
        letters = []
        for i, (letter, key, color) in enumerate(GRADES):
            cc = int(cx0 + slot * i + slot / 2)

            try:
                bx0, by0, bx1, by1 = fonts["grade"].getbbox(letter)
            except Exception:
                lw_, lh_ = self._text_size(gdraw, letter, fonts["grade"])
                bx0, by0, bx1, by1 = 0, 0, lw_, lh_
            lx_ = int(cc - (bx0 + bx1) / 2)
            ly_ = int(cyl - (by0 + by1) / 2)
            self._draw_text(gdraw, (lx_, ly_), letter, fonts["grade"], color)
            letters.append((cc, lx_, ly_, letter, color, gcount(key)))
        glow = glow.filter(ImageFilter.GaussianBlur(9))
        base = Image.alpha_composite(Image.alpha_composite(img.convert("RGBA"), glow), glow)
        img.paste(base.convert("RGB"))
        draw = ImageDraw.Draw(img)
        for cc, lx_, ly_, letter, color, cnt in letters:
            self._draw_text(draw, (lx_, ly_), letter, fonts["grade"], color)
            self._text_center(draw, cc, circ_top + cd, _sp(cnt), fonts["count"], tint.Plain(COL_WHITE))

        bar_y = circ_top + cd + 40
        segments = [(gcount(key), color) for (letter, key, color) in GRADES]
        self._pf_grade_bar(img, cx0, bar_y, width, 14, segments)
        draw = ImageDraw.Draw(img)

        total = data.get("total_maps", 0) or 0
        label, val = S["total_maps"], _sp(total)
        cy_label = bar_y + 44
        cy_val = cy_label - 2

        def _vtop(text, font, cy):
            try:
                _, a, _, b = font.getbbox(text)
            except Exception:
                a, b = 0, self._text_size(draw, text, font)[1]
            return int(cy - (a + b) / 2)

        self._draw_text(draw, (cx0, _vtop(label, fonts["total"], cy_label)), label, fonts["total"], tint.ground(COL_MUTED))
        lw, _ = self._text_size(draw, label, fonts["total"])
        self._draw_text(draw, (cx0 + lw + 10, _vtop(val, fonts["ps_val"], cy_val)), val, fonts["ps_val"], COL_WHITE)

        div_y = bar_y + 62
        draw.line([(cx0, div_y), (cx1, div_y)], fill=tint.ground(COL_DIVIDER), width=1)
        self._pf_section_title(draw, cx0, div_y + 14, S["top_plays"], fonts)

        scores = (data.get("top_scores", []) or [])[:5]
        post_y = div_y + 50
        post_h = PANEL_Y1 - 24 - post_y
        gap = 11
        pw = int((width - 4 * gap) / 5)
        for i in range(5):
            px = cx0 + i * (pw + gap)
            sc = scores[i] if i < len(scores) else None
            bg = top_bg_images[i] if top_bg_images and i < len(top_bg_images) else None
            self._pf_poster(img, px, post_y, pw, post_h, sc, bg, fonts)
            draw = ImageDraw.Draw(img)

    def _pf_poster(self, img, x, y, w, h, sc, cover, fonts):
        if cover:
            try:
                crop = cover_center_crop(cover, w, h)
            except Exception:
                crop = Image.new("RGBA", (w, h), (46, 36, 38, 255))
        else:
            crop = Image.new("RGBA", (w, h), (44, 34, 36, 255))

        grad = Image.new("L", (w, h), 0)
        gd = ImageDraw.Draw(grad)
        for gy in range(h):
            t = (gy / h - 0.38) / 0.62
            gd.line([(0, gy), (w, gy)], fill=int(max(0.0, min(1.0, t)) * 235))
        crop = Image.composite(Image.new("RGBA", (w, h), (12, 7, 9, 255)), crop, grad)
        mask = self._rounded_mask((w, h), 12)
        img.paste(crop.convert("RGB"), (x, y), mask)
        self._aa_rounded_outline(img, (x, y, x + w, y + h), radius=12, outline=tint.ground(COL_PANEL_BORDER), width=1)
        draw = ImageDraw.Draw(img)

        if not sc:
            return
        rank = sc.get("rank", "S") or "S"
        grade = _grade_letter(rank)
        pp = sc.get("pp") or 0
        acc = sc.get("accuracy", 0) or 0

        gcol = _grade_color(rank)
        label = "SS" if grade == "X" else grade
        gfont = fonts["poster_grade_ss"] if len(label) > 1 else fonts["poster_grade"]
        g_top, g_bot = draw.textbbox((0, 0), "H", font=gfont)[1::2]
        g_cy = y + h - 12 - (g_bot - g_top) / 2
        g_right = self._text_mid(draw, x + 10, g_cy, label, gfont, gcol)

        pp_txt = f"{round_pp(pp)}pp"
        acc_txt = f"{acc:.2f}%"
        right = x + w - 10
        room = right - g_right - 8
        pp_font = fonts["poster_pp"]
        if self._text_size(draw, pp_txt, pp_font)[0] > room:
            pp_font = fonts["poster_pp_sm"]
        if grade == "X":
            self._text_mid(draw, right, g_cy, pp_txt, pp_font, COL_WHITE, align="right")
        else:
            self._text_mid(draw, right, g_cy - 9, pp_txt, pp_font, COL_WHITE, align="right")
            self._text_mid(draw, right, g_cy + 10, acc_txt, fonts["poster_acc"], (205, 203, 214),
                           align="right")

    def _pf_right_panel(self, img, data, fonts):
        S = _pf_lang(data)
        self._pf_panel(img, (RIGHT_X0, MID_Y0, RIGHT_X1, PANEL_Y1), radius=16)
        draw = ImageDraw.Draw(img)
        cx0 = RIGHT_X0 + 28
        cx1 = RIGHT_X1 - 28
        self._pf_section_title(draw, cx0, MID_Y0 + 20, S["player_stats"], fonts)

        play_count = data.get("play_count", 0) or 0
        total_hits = data.get("total_hits", 0) or 0
        avg_hits = round(total_hits / play_count) if play_count else 0
        rows = [
            ("hiticon", S["total_hits"], _sp(total_hits)),
            ("hpp", S["avg_hits"], _sp(avg_hits) if play_count else "—"),
            ("combo", S["max_combo"], f"{_sp(data.get('maximum_combo', 0) or 0)}x"),
            ("replayicon", S["replays_watched"], _sp(data.get("replays_watched", 0) or 0)),
            ("star", S["total_score"], _sp(data.get("total_score", 0) or 0)),
            ("timer", S["hours_played"], str(data.get("play_time", "—"))),
        ]
        ry = MID_Y0 + 56
        step = 28
        icon_sz = 22
        for icon_name, label, value in rows:
            icon = load_icon(icon_name, icon_sz)
            tx = cx0
            if icon:
                img.paste(icon, (cx0, ry + 2), icon)
                draw = ImageDraw.Draw(img)
                tx = cx0 + 32

            top, bottom = draw.textbbox((0, 0), "H", font=fonts["ps_lbl"])[1::2]
            ty = int(round(ry + 2 + icon_sz / 2 - (top + bottom) / 2))
            self._draw_text(draw, (tx, ty), label, fonts["ps_lbl"], (208, 206, 222))
            self._text_right(draw, cx1, ty + bottom - draw.textbbox((0, 0), "0", font=fonts["ps_val"])[3], value,
                             fonts["ps_val"], COL_WHITE)
            ry += step

        div_y = MID_Y0 + 56 + len(rows) * step + 6
        draw.line([(cx0, div_y), (cx1, div_y)], fill=tint.ground(COL_DIVIDER), width=1)
        self._text_center(draw, (cx0 + cx1) // 2, div_y + 14, S["rank_history"], fonts["title"], COL_WHITE)

        rank_history = [r for r in (data.get("rank_history") or []) if r]
        gx0 = cx0 + 42
        gx1 = cx1
        gy0 = div_y + 46
        gy1 = PANEL_Y1 - 48

        label_w = (gx0 - 10) - (RIGHT_X0 + 6)
        if len(rank_history) >= 2:
            self._pf_graph(img, list(rank_history), gx0, gy0, gx1 - gx0, gy1 - gy0,
                           fonts, is_rank=True, label_w=label_w, S=S)
        else:
            draw = ImageDraw.Draw(img)
            self._text_center(draw, (gx0 + gx1) // 2, (gy0 + gy1) // 2 - 10,
                              S["not_enough_data"], fonts["ps_lbl"], tint.ground(COL_MUTED))

    def _pf_graph(self, img, vals, x, y, w, h, fonts, *, is_rank, label_w=None, S=None):
        S = S or _PF_STRINGS["en"]
        draw = ImageDraw.Draw(img)
        lo, hi = min(vals), max(vals)
        rng = (hi - lo) or 1.0
        pad = rng * 0.12
        lo -= pad
        hi += pad
        rng = hi - lo

        def _y(v):
            ratio = (v - lo) / rng
            return y + (int(ratio * h) if is_rank else int(h - ratio * h))

        def _fmt(v):
            if is_rank:
                return f"#{_sp(int(v))}"
            g = v / 1000.0
            return (f"{g:.1f}".rstrip("0").rstrip(".") + "k") if v >= 1000 else str(int(v))

        axis_vals = [(lo + rng * gi / 3) if is_rank else (hi - rng * gi / 3) for gi in range(4)]
        axis_labels = [_fmt(v) for v in axis_vals]
        axis_font = fonts["axis"]
        if label_w:
            widest = max(self._text_size(draw, s, axis_font)[0] for s in axis_labels)
            if widest > label_w:
                path = _find_font(SANS_REG)
                size = 14
                while size > 9 and widest > label_w and path:
                    size -= 1
                    axis_font = ImageFont.truetype(path, size)
                    widest = max(self._text_size(draw, s, axis_font)[0] for s in axis_labels)

        for gi in range(4):
            gy = y + int(h * gi / 3)
            draw.line([(x, gy), (x + w, gy)], fill=(46, 38, 40), width=1)
            self._text_right(draw, x - 10, gy - 8, axis_labels[gi], axis_font, tint.ground(COL_MUTED))

        step = w / (len(vals) - 1)
        coords = [(int(x + i * step), _y(v)) for i, v in enumerate(vals)]

        smooth = self._smooth_points(coords)
        self._aa_graph_curve(img, x, y, w, h, smooth,
                             line_color=tint.tone((236, 92, 92)), line_width=3, fill_color=tint.tone((228, 72, 72, 55)))
        draw = ImageDraw.Draw(img)
        ex, ey = coords[-1]
        draw.ellipse((ex - 5, ey - 5, ex + 5, ey + 5), fill=tint.tone((245, 120, 120)))

        labels = [S["axis_90d"], S["axis_60d"], S["axis_30d"], S["axis_now"]]
        for i, lbl in enumerate(labels):
            lx = x + int(w * i / 3)
            if i == 0:
                self._draw_text(draw, (lx, y + h + 8), lbl, fonts["axis"], tint.ground(COL_MUTED))
            elif i == 3:
                self._text_right(draw, x + w, y + h + 8, lbl, fonts["axis"], tint.ground(COL_MUTED))
            else:
                self._text_center(draw, lx, y + h + 8, lbl, fonts["axis"], tint.ground(COL_MUTED))

    def _pf_hgrad(self, img, x, y, w, h, c0, c1, *, radius=0):
        if w <= 0:
            return
        strip = Image.new("RGB", (w, h), c0)
        sd = ImageDraw.Draw(strip)
        for px in range(w):
            t = px / max(1, w - 1)
            c = tuple(int(c0[k] + (c1[k] - c0[k]) * t) for k in range(3))
            sd.line([(px, 0), (px, h)], fill=c)
        mask = self._rounded_mask((w, h), radius) if radius else None
        img.paste(strip, (x, y), mask)

    def _pf_grade_bar(self, img, x, y, w, h, segments):
        mask = self._rounded_mask((w, h), h // 2)
        strip = Image.new("RGB", (w, h), COL_TRACK)
        nz = [(c, col) for c, col in segments if c > 0]
        if nz:
            gap, least = 3, h
            room = w - gap * (len(nz) - 1)
            total = sum(c for c, _ in nz)
            widths = [room * c / total for c, _ in nz]
            small = [i for i, sw in enumerate(widths) if sw < least]
            if small and len(small) < len(nz):
                big_total = sum(c for i, (c, _) in enumerate(nz) if i not in small)
                rest = room - least * len(small)
                widths = [least if i in small else rest * c / big_total for i, (c, _) in enumerate(nz)]
            sd = ImageDraw.Draw(strip)
            cur = 0.0
            for (c, col), sw in zip(nz, widths):
                x0, x1 = int(round(cur)), int(round(cur + sw))
                sd.rectangle((x0, 0, x1 - 1, h), fill=col)
                cur += sw + gap
        img.paste(strip, (x, y), mask)
