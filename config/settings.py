import os
import logging
from dotenv import load_dotenv

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "YOUR_BOT_TOKEN_HERE_DEFAULT")

TELEGRAM_BOT_API_URL = os.getenv("TELEGRAM_BOT_API_URL", "")
OSU_CLIENT_ID = os.getenv("OSU_CLIENT_ID")
OSU_CLIENT_SECRET = os.getenv("OSU_CLIENT_SECRET")
ASSAY_URL = os.getenv("ASSAY_URL", "").rstrip("/")
ASSAY_TOKEN = os.getenv("ASSAY_TOKEN", "")
BANCHO_USERNAME = os.getenv("BANCHO_USERNAME", "")
BANCHO_IRC_PASSWORD = os.getenv("BANCHO_IRC_PASSWORD", "")
BANCHO_HOST = os.getenv("BANCHO_HOST", "irc.ppy.sh")
BANCHO_PORT = int(os.getenv("BANCHO_PORT", "6667"))
DUEL_CREATED_ROOM_LIMIT = int(os.getenv("DUEL_CREATED_ROOM_LIMIT", "4"))
DUEL_OSU_FOLDER = os.getenv("DUEL_OSU_FOLDER", "data/duels/osu")
DUEL_HUNT_HOURS = float(os.getenv("DUEL_HUNT_HOURS", "6"))
DUEL_HUNT_MODE = os.getenv("DUEL_HUNT_MODE", "mixed")
DUEL_HUNT_MOST = int(os.getenv("DUEL_HUNT_MOST", "10"))
DUEL_WEEKLY_RATING_RESET = os.getenv("DUEL_WEEKLY_RATING_RESET", "1").strip().lower() in ("1", "true", "yes", "on")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

_default_db = os.path.join(PROJECT_ROOT, "botdata.db")
_legacy_db = os.path.join(PROJECT_ROOT, "bounties.db")
if not os.path.exists(_default_db) and os.path.exists(_legacy_db):
    _default_db = _legacy_db
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite+aiosqlite:///{_default_db}")
DB_POOL_SIZE = max(1, int(os.getenv("DB_POOL_SIZE", "10")))
DB_POOL_OVERFLOW = max(0, int(os.getenv("DB_POOL_OVERFLOW", "20")))
TIMEZONE = os.getenv("TIMEZONE", "Europe/Moscow")

_raw_admin_ids = os.getenv("ADMIN_IDS", "")
ADMIN_IDS: list[int] = [int(x.strip()) for x in _raw_admin_ids.split(",") if x.strip().isdigit()]

_raw_contributor_ids = os.getenv("CONTRIBUTOR_IDS", "")
CONTRIBUTOR_IDS: list[int] = [int(x.strip()) for x in _raw_contributor_ids.split(",") if x.strip().isdigit()]

_raw_render_ids = os.getenv("RENDER_TESTER_IDS", "")
RENDER_OPEN_TO_ALL: bool = _raw_render_ids.strip() == "*"
RENDER_TESTER_IDS: list[int] = [int(x.strip()) for x in _raw_render_ids.split(",") if x.strip().isdigit()]

RENDER_WORKER_TOKEN = os.getenv("RENDER_WORKER_TOKEN", "")

RENDER_SKINS_DIR = os.getenv("RENDER_SKINS_DIR", os.path.join(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")), "data", "skins"))
RENDER_SKIN_MOST = int(os.getenv("RENDER_SKIN_MOST", str(64 * 1024 * 1024)))
RENDER_SKIN_STORAGE_MOST = int(os.getenv("RENDER_SKIN_STORAGE_MOST", str(512 * 1024 * 1024)))
RENDER_GIVE_UP = float(os.getenv("RENDER_GIVE_UP", "900"))
RENDER_REPLAY_MOST = int(os.getenv("RENDER_REPLAY_MOST", str(8 * 1024 * 1024)))
DONATED_REPLAYS_DIR = os.getenv("DONATED_REPLAYS_DIR", os.path.join(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")), "data", "donated-replays"))
DONATED_REPLAYS_STORAGE_MOST = int(os.getenv("DONATED_REPLAYS_STORAGE_MOST", str(2 * 1024 * 1024 * 1024)))
SHARED_REPLAYS_DIR = os.getenv("SHARED_REPLAYS_DIR", os.path.join(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")), "data", "shared-replays"))
SHARED_REPLAYS_STORAGE_MOST = int(os.getenv("SHARED_REPLAYS_STORAGE_MOST", str(1024 * 1024 * 1024)))
APP_VIDEOS_DIR = os.getenv("APP_VIDEOS_DIR", os.path.join(PROJECT_ROOT, "data", "app-videos"))
RENDER_ORDERS_DIR = os.getenv("RENDER_ORDERS_DIR", os.path.join(PROJECT_ROOT, "data", "render-orders"))
RENDER_SPOOL_DIR = os.getenv("RENDER_SPOOL_DIR", os.path.join(PROJECT_ROOT, "data", "render-spool"))
TELEGRAM_FETCH_DIR = os.getenv("TELEGRAM_FETCH_DIR", os.path.join(PROJECT_ROOT, "data", "telegram-fetch"))
BOT_ALONE = os.getenv("BOT_ALONE", "").strip().lower() in ("1", "true", "yes", "on")
OSU_REQUEST_GAP = max(0.05, float(os.getenv("OSU_REQUEST_GAP", "0.2")))
TELEGRAM_THROUGH_ROWS = os.getenv("TELEGRAM_THROUGH_ROWS", "").strip().lower() in ("1", "true", "yes", "on")
APP_VIDEO_MOST = int(os.getenv("APP_VIDEO_MOST", str(2 * 1024 * 1024 * 1024)))
APP_VIDEO_STORAGE_MOST = int(os.getenv("APP_VIDEO_STORAGE_MOST", str(20 * 1024 * 1024 * 1024)))
APP_VIDEO_USER_STORAGE_MOST = int(os.getenv("APP_VIDEO_USER_STORAGE_MOST", str(4 * 1024 * 1024 * 1024)))
APP_VIDEO_TTL_HOURS = 72
PLAYER_REPLAYS_DIR = os.getenv("PLAYER_REPLAYS_DIR", os.path.join(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")), "data", "player-replays"))
PLAYER_REPLAYS_STORAGE_MOST = int(os.getenv("PLAYER_REPLAYS_STORAGE_MOST", str(4 * 1024 * 1024 * 1024)))
PLAYER_REPLAYS_EACH = int(os.getenv("PLAYER_REPLAYS_EACH", "300"))
RENDER_ORDERS_EACH = int(os.getenv("RENDER_ORDERS_EACH", "2"))

_raw_proxy_hops = os.getenv("TRUSTED_PROXY_HOPS", "1").strip()
TRUSTED_PROXY_HOPS: int = max(1, int(_raw_proxy_hops)) if _raw_proxy_hops.isdigit() else 1

OSU_OAUTH_REDIRECT_URI = os.getenv("OSU_OAUTH_REDIRECT_URI", "https://onenineeightfour.ignorelist.com/oauth/callback")
OSU_OAUTH_SCOPES = "public identify friends.read"
OAUTH_SERVER_PORT = int(os.getenv("OAUTH_SERVER_PORT", "8080"))
OAUTH_ENCRYPTION_KEY = os.getenv("OAUTH_ENCRYPTION_KEY", "")


_raw_group_id = os.getenv("GROUP_CHAT_ID", "")
GROUP_CHAT_ID: int | None = int(_raw_group_id) if _raw_group_id.lstrip("-").isdigit() else None

def validate_settings(telegram: bool = True) -> None:
    missing = []
    if telegram and (not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN_HERE_DEFAULT"):
        missing.append("TELEGRAM_BOT_TOKEN")
    if not OSU_CLIENT_ID:
        missing.append("OSU_CLIENT_ID")
    if not OSU_CLIENT_SECRET:
        missing.append("OSU_CLIENT_SECRET")
    if not OAUTH_ENCRYPTION_KEY:
        missing.append("OAUTH_ENCRYPTION_KEY")
    if missing:
        raise RuntimeError(
            f"Missing required environment variables: {', '.join(missing)}. "
            f"Please set them in .env file or environment."
        )
    if not ADMIN_IDS:
        logging.warning("ADMIN_IDS is empty. No users will have admin access.")
