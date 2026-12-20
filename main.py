import asyncio
import hashlib
import io
import os
import random
import re
import time
import traceback
from typing import Dict, List, Optional, Tuple

import asyncpg
import discord
from discord.ext import commands, tasks
from PIL import Image, ImageDraw, ImageFont, ImageOps

PREFIX = "&"
DEFAULT_BATTLE_DURATION = 300
VOICE_REWARD_INTERVAL = 3600
VOICE_REWARD_COINS = 10

DEFAULT_GIFTS = [
    ("rose", "🌹", "وردة", 10),
    ("heart", "❤️", "قلب", 25),
    ("choco", "🍫", "شوكولاتة", 50),
    ("star", "⭐", "نجمة", 75),
    ("diamond", "💎", "ألماسة", 100),
    ("teddy", "🧸", "دبدوب", 150),
    ("cake", "🎂", "كعكة", 250),
    ("crown", "👑", "تاج", 500),
    ("trophy", "🏆", "كأس", 750),
    ("rocket", "🚀", "صاروخ", 1000),
    ("ring", "💍", "خاتم ملكي", 2500),
    ("legend", "🔱", "أسطورة", 5000),
    ("galaxy", "🌌", "مجرة", 10000),
]

ASSET_BASES = [
    "battle_panel",
    "battle_match",
    "battle_duo",
    "battle_winner",
    "battle_duo_winner",
    "leaderboard_panel",
    "shop_panel",
]

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True
intents.voice_states = True


def parse_int_loose(raw: str) -> int:
    cleaned = re.sub(r"[^\d\-]", "", raw.strip())
    if not cleaned or cleaned == "-":
        raise ValueError("Invalid number")
    return int(cleaned)


def parse_user_id_loose(raw: str) -> int:
    cleaned = re.sub(r"[^\d]", "", raw.strip())
    if not cleaned:
        raise ValueError("Invalid user id")
    return int(cleaned)


def sanitize_display_name(name: str, max_len: int = 20) -> str:
    cleaned = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069]", "", name or "").strip()
    if not cleaned:
        return "Member"
    return cleaned[:max_len]


async def safe_defer(interaction: discord.Interaction, ephemeral: bool = True) -> bool:
    if interaction.response.is_done():
        return True
    try:
        await interaction.response.defer(ephemeral=ephemeral)
        return True
    except (discord.NotFound, discord.HTTPException):
        return False


async def safe_reply(interaction: discord.Interaction, *, ephemeral: bool = True, **kwargs) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(ephemeral=ephemeral, **kwargs)
        else:
            await interaction.response.send_message(ephemeral=ephemeral, **kwargs)
    except (discord.NotFound, discord.HTTPException):
        pass


class SudanshipBot(commands.Bot):
    def __init__(self) -> None:
        super().__init__(
            command_prefix=PREFIX,
            intents=intents,
            help_command=None,
            allowed_mentions=discord.AllowedMentions(users=True, roles=True, everyone=False),
        )
        self.db: Optional[asyncpg.Pool] = None
        self.active_battles: Dict[int, dict] = {}
        self.busy_players: Dict[int, int] = {}
        self.random_queue: List[Tuple[int, int, int]] = []
        self.voice_join_times: Dict[Tuple[int, int], float] = {}
        self.asset_paths: Dict[str, str] = {}
        self.views_registered = False
        self._battle_locks: Dict[int, asyncio.Lock] = {}

    def get_battle_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._battle_locks.get(int(guild_id))
        if lock is None:
            lock = asyncio.Lock()
            self._battle_locks[int(guild_id)] = lock
        return lock

    async def setup_hook(self) -> None:
        dsn = os.getenv("DATABASE_URL", "").strip()
        if not dsn:
            raise RuntimeError("DATABASE_URL environment variable is missing.")

        self.db = await asyncpg.create_pool(
            dsn=dsn,
            min_size=1,
            max_size=10,
            statement_cache_size=0,
        )
        await init_db(self.db)
        self.asset_paths = discover_assets()
        print(f"[SUDANSHIP] Discovered assets: {self.asset_paths}")

        if not self.views_registered:
            self.add_view(BattlePanelView())
            self.add_view(ActiveBattleView())
            self.add_view(BattleInviteView())
            self.add_view(ShopPanelView())
            self.add_view(AdminPanelView())
            self.views_registered = True

        await restore_active_battles(self)
        if not battle_tick.is_running():
            battle_tick.start()
        if not voice_reward_tick.is_running():
            voice_reward_tick.start()

    async def close(self) -> None:
        if battle_tick.is_running():
            battle_tick.cancel()
        if voice_reward_tick.is_running():
            voice_reward_tick.cancel()
        if self.db is not None:
            try:
                await asyncio.wait_for(self.db.close(), timeout=5)
            except Exception:
                pass
            self.db = None
        await super().close()


bot = SudanshipBot()


# ==============================================================================
# Assets & Graphics
# ==============================================================================

def discover_assets() -> Dict[str, str]:
    resolved: Dict[str, str] = {}
    exts = [".png", ".jpg", ".jpeg", ".webp", ".png.jpg", ".jpg.jpg"]
    all_files: List[str] = []
    for folder in [".", "assets", "/assets"]:
        if os.path.isdir(folder):
            for root, _, files in os.walk(folder):
                for f in files:
                    all_files.append(os.path.join(root, f))
    for base in ASSET_BASES:
        found = None
        for folder in ["assets", "."]:
            for ext in exts:
                p = os.path.join(folder, f"{base}{ext}")
                if os.path.isfile(p):
                    found = p
                    break
            if found:
                break
        if not found:
            for path in all_files:
                if os.path.basename(path).lower().startswith(base.lower()):
                    found = path
                    break
        if found:
            resolved[base] = found
    return resolved


def load_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for folder in [".", "assets", "fonts"]:
        if os.path.isdir(folder):
            for root, _, files in os.walk(folder):
                for f in files:
                    fl = f.lower()
                    if fl.endswith((".ttf", ".otf")) and ("arabic" in fl or "noto" in fl or "dejavu" in fl or "sans" in fl):
                        candidates.insert(0, os.path.join(root, f))
    for p in candidates:
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


def open_template(key: str, fallback_size: Tuple[int, int] = (1024, 1024)) -> Image.Image:
    p = bot.asset_paths.get(key) or discover_assets().get(key)
    if p and os.path.isfile(p):
        try:
            return Image.open(p).convert("RGBA")
        except Exception as e:
            print(f"[SUDANSHIP] open_template error ({key}): {e}")
    return Image.new("RGBA", fallback_size, (26, 12, 10, 255))


def make_circle_avatar(img_bytes: bytes, size: int) -> Image.Image:
    avatar = Image.open(io.BytesIO(img_bytes)).convert("RGBA")
    fitted = ImageOps.fit(avatar, (size, size), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(fitted, (0, 0), mask)
    border_draw = ImageDraw.Draw(out)
    border_draw.ellipse((1, 1, size - 2, size - 2), outline=(255, 220, 140, 230), width=max(2, size // 36))
    return out


async def resolve_member(guild: discord.Guild, user_id: int) -> Optional[discord.abc.User]:
    m = guild.get_member(user_id)
    if m:
        return m
    try:
        return await guild.fetch_member(user_id)
    except Exception:
        pass
    try:
        return await bot.fetch_user(user_id)
    except Exception:
        return None


async def fetch_avatar_bytes(user: Optional[discord.abc.User]) -> Optional[bytes]:
    if not user:
        return None
    for fmt in ("png", "jpg", "webp"):
        try:
            return await user.display_avatar.replace(size=256, format=fmt).read()
        except Exception:
            continue
    return None


def draw_red_name_bar(img: Image.Image, text: str, cx: int, top_y: int, font: ImageFont.ImageFont, max_width: int = 240) -> None:
    draw = ImageDraw.Draw(img)
    label = sanitize_display_name(text, 22)
    bbox = draw.textbbox((0, 0), label, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    font_size = getattr(font, "size", 24)
    pad_x = max(14, int(font_size * 0.45))
    pad_y = max(6, int(font_size * 0.22))
    box_w = min(max_width, max(tw + pad_x * 2, 90))
    box_h = th + pad_y * 2
    x0 = int(cx - box_w / 2)
    y0 = int(top_y)
    x1 = x0 + box_w
    y1 = y0 + box_h

    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    radius = max(8, box_h // 3)
    odraw.rounded_rectangle((x0, y0, x1, y1), radius=radius, fill=(185, 24, 38, 235), outline=(255, 195, 195, 210), width=2)
    img.alpha_composite(overlay)

    draw.text(
        (int(cx - tw / 2), int(y0 + (box_h - th) / 2 - bbox[1])),
        label,
        font=font,
        fill=(255, 255, 255, 255),
        stroke_width=2,
        stroke_fill=(60, 5, 10, 255),
    )


def draw_centered_text(draw: ImageDraw.ImageDraw, text: str, cx: int, ty: int, font: ImageFont.ImageFont) -> None:
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    draw.text((int(cx - w / 2), ty), text, font=font, fill=(255, 240, 200, 255), stroke_width=3, stroke_fill=(20, 8, 5, 255))


def image_to_file(img: Image.Image, filename: str) -> discord.File:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=92)
    buf.seek(0)
    return discord.File(buf, filename=filename)


async def render_battle_card(guild: discord.Guild, battle: dict) -> discord.File:
    is_duo = battle["mode"] == "duo"
    img = open_template("battle_duo" if is_duo else "battle_match", (1024, 1024))
    w, h = img.size
    draw = ImageDraw.Draw(img)
    font_name = load_font(max(20, int(w * 0.028)), bold=True)
    font_score = load_font(max(34, int(w * 0.055)), bold=True)

    a, b = battle["team_a"], battle["team_b"]
    slots = (
        [(a[0], int(w * 0.23), int(h * 0.44), int(w * 0.17)), (b[0], int(w * 0.77), int(h * 0.44), int(w * 0.17))]
        if not is_duo
        else [
            (a[0], int(w * 0.13), int(h * 0.45), int(w * 0.12)),
            (a[1] if len(a) > 1 else a[0], int(w * 0.30), int(h * 0.45), int(w * 0.12)),
            (b[0], int(w * 0.70), int(h * 0.45), int(w * 0.12)),
            (b[1] if len(b) > 1 else b[0], int(w * 0.87), int(h * 0.45), int(w * 0.12)),
        ]
    )
    for uid, cx, cy, diam in slots:
        user = await resolve_member(guild, int(uid))
        raw = await fetch_avatar_bytes(user)
        if raw:
            circle = make_circle_avatar(raw, diam)
            img.paste(circle, (cx - diam // 2, cy - diam // 2), circle)
        name = user.display_name if user else str(uid)
        draw_red_name_bar(img, name, cx, cy + diam // 2 + 10, font_name, max_width=int(diam * 1.45))

    rem = max(0, int(battle["ends_at"] - time.time()))
    mins, secs = divmod(rem, 60)
    draw_centered_text(draw, f"{battle['score_a']:,}  |  {mins:02d}:{secs:02d}  |  {battle['score_b']:,}", w // 2, int(h * 0.80), font_score)
    return image_to_file(img, "battle_live.jpg")


async def render_result_card(guild: discord.Guild, battle: dict, outcome: str, support_value: int) -> discord.File:
    is_duo = battle["mode"] == "duo"
    img = open_template("battle_duo_winner" if is_duo else "battle_winner", (900, 1600))
    w, h = img.size
    draw = ImageDraw.Draw(img)
    font_name = load_font(max(26, int(w * 0.036)), bold=True)
    font_total = load_font(max(46, int(w * 0.062)), bold=True)

    if outcome == "DRAW":
        draw_centered_text(draw, "تعادل", w // 2, int(h * 0.25), font_total)
        coords = [(int(w * 0.35), int(h * 0.40)), (int(w * 0.65), int(h * 0.40))]
        diam = int(w * 0.21)
        participants = (battle["team_a"] + battle["team_b"])[:2]
        for idx, (cx, cy) in enumerate(coords):
            uid = int(participants[idx] if idx < len(participants) else participants[0])
            user = await resolve_member(guild, uid)
            raw = await fetch_avatar_bytes(user)
            if raw:
                circle = make_circle_avatar(raw, diam)
                img.paste(circle, (cx - diam // 2, cy - diam // 2), circle)
            name = user.display_name if user else str(uid)
            draw_red_name_bar(img, name, cx, cy + diam // 2 + 12, font_name, max_width=int(w * 0.34))
    else:
        winners = battle["team_a"] if outcome == "A" else battle["team_b"]
        if not is_duo:
            uid = int(winners[0])
            user = await resolve_member(guild, uid)
            raw = await fetch_avatar_bytes(user)
            diam = int(w * 0.25)
            cx, cy = w // 2, int(h * 0.40)
            if raw:
                circle = make_circle_avatar(raw, diam)
                img.paste(circle, (cx - diam // 2, cy - diam // 2), circle)
            name = user.display_name if user else str(uid)
            draw_red_name_bar(img, name, cx, cy + diam // 2 + 14, font_name, max_width=int(w * 0.56))
        else:
            coords = [(int(w * 0.35), int(h * 0.40)), (int(w * 0.65), int(h * 0.40))]
            diam = int(w * 0.21)
            for idx, (cx, cy) in enumerate(coords):
                uid = int(winners[idx] if idx < len(winners) else winners[0])
                user = await resolve_member(guild, uid)
                raw = await fetch_avatar_bytes(user)
                if raw:
                    circle = make_circle_avatar(raw, diam)
                    img.paste(circle, (cx - diam // 2, cy - diam // 2), circle)
                name = user.display_name if user else str(uid)
                draw_red_name_bar(img, name, cx, cy + diam // 2 + 12, font_name, max_width=int(w * 0.34))

    draw_centered_text(draw, f"{support_value:,}", w // 2, int(h * 0.76), font_total)
    return image_to_file(img, "battle_result.jpg")


async def render_leaderboard_card(guild: discord.Guild) -> discord.File:
    assert bot.db is not None
    img = open_template("leaderboard_panel", (900, 1800))
    w, h = img.size

    specs = [
        ("wins", "فوز"),
        ("gifts_received", "هدية"),
        ("gifts_sent", "إرسال"),
        ("total_rewards", "عملة"),
        ("weekly_score", "أسبوعي"),
        ("battles_played", "مواجهة"),
    ]
    rows: List[Optional[asyncpg.Record]] = []
    async with bot.db.acquire() as conn:
        existing_cols = {
            str(r["column_name"]).lower()
            for r in await conn.fetch(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'users'
                """
            )
        }
        for col, _ in specs:
            if col in existing_cols:
                rows.append(await conn.fetchrow(f"SELECT user_id, {col} AS v FROM users ORDER BY {col} DESC LIMIT 1"))
            else:
                rows.append(None)

    font_val = load_font(max(22, int(w * 0.030)), bold=True)
    diam = int(w * 0.115)
    cx = int(w * 0.84)
    start_y, step_y = int(h * 0.365), int(h * 0.105)

    for idx, r in enumerate(rows):
        if not r:
            continue
        cy = start_y + idx * step_y
        uid = int(r["user_id"])
        user = await resolve_member(guild, uid)
        raw = await fetch_avatar_bytes(user)
        if raw:
            circle = make_circle_avatar(raw, diam)
            img.paste(circle, (cx - diam // 2, cy - diam // 2), circle)
        name = user.display_name if user else str(uid)
        draw_red_name_bar(img, f"{name} • {int(r['v']):,} {specs[idx][1]}", int(w * 0.50), cy - diam // 4, font_val, max_width=int(w * 0.52))

    return image_to_file(img, "leaderboard.jpg")


# ==============================================================================
# Database
# ==============================================================================

async def _column_type(conn: asyncpg.Connection, table: str, column: str) -> Optional[str]:
    row = await conn.fetchrow(
        """
        SELECT data_type FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = $1 AND column_name = $2
        """,
        table,
        column,
    )
    return str(row["data_type"]).lower() if row else None


async def _migrate_text_id_to_bigint(conn: asyncpg.Connection, table: str, column: str) -> None:
    col_type = await _column_type(conn, table, column)
    if col_type in {"text", "character varying"}:
        try:
            await conn.execute(
                f"ALTER TABLE {table} ALTER COLUMN {column} TYPE BIGINT USING NULLIF(regexp_replace({column}, '[^0-9]', '', 'g'), '')::BIGINT"
            )
            print(f"[SUDANSHIP] Migrated {table}.{column} from {col_type} to BIGINT")
        except Exception as e:
            print(f"[SUDANSHIP] Migration warning on {table}.{column}: {e}")


async def _ensure_users_schema(conn: asyncpg.Connection) -> None:
    await _migrate_text_id_to_bigint(conn, "users", "user_id")
    for col_sql in [
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS balance BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS wins BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS draws BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS battles_played BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS gifts_received BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS gifts_sent BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_rewards BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS weekly_score BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
    ]:
        await conn.execute(col_sql)


async def _ensure_inventory_schema(conn: asyncpg.Connection) -> None:
    cols = {
        str(r["column_name"]).lower()
        for r in await conn.fetch(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'user_inventory'
            """
        )
    }
    if not cols:
        await conn.execute(
            """
            CREATE TABLE user_inventory (
                user_id BIGINT NOT NULL,
                item_key TEXT NOT NULL,
                qty BIGINT NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, item_key)
            );
            """
        )
        return

    if "item_key" not in cols:
        legacy_col = next((c for c in ("gift_key", "item_id", "gift_id", "key", "code") if c in cols), None)
        await conn.execute("ALTER TABLE user_inventory ADD COLUMN IF NOT EXISTS item_key TEXT")
        if legacy_col:
            await conn.execute(f"UPDATE user_inventory SET item_key = {legacy_col}::TEXT WHERE item_key IS NULL")
        await conn.execute("UPDATE user_inventory SET item_key = 'unknown' WHERE item_key IS NULL")

    if "qty" not in cols:
        legacy_qty = next((c for c in ("quantity", "count", "amount") if c in cols), None)
        await conn.execute("ALTER TABLE user_inventory ADD COLUMN IF NOT EXISTS qty BIGINT NOT NULL DEFAULT 0")
        if legacy_qty:
            await conn.execute(f"UPDATE user_inventory SET qty = COALESCE({legacy_qty}::BIGINT, 0)")

    await _migrate_text_id_to_bigint(conn, "user_inventory", "user_id")


async def init_db(pool: asyncpg.Pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                balance BIGINT NOT NULL DEFAULT 0,
                wins BIGINT NOT NULL DEFAULT 0,
                draws BIGINT NOT NULL DEFAULT 0,
                battles_played BIGINT NOT NULL DEFAULT 0,
                gifts_received BIGINT NOT NULL DEFAULT 0,
                gifts_sent BIGINT NOT NULL DEFAULT 0,
                total_rewards BIGINT NOT NULL DEFAULT 0,
                weekly_score BIGINT NOT NULL DEFAULT 0,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS user_inventory (
                user_id BIGINT NOT NULL,
                item_key TEXT NOT NULL,
                qty BIGINT NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, item_key)
            );
            CREATE TABLE IF NOT EXISTS guild_config (
                guild_id BIGINT PRIMARY KEY,
                battle_announce_channel_id BIGINT,
                tx_log_channel_id BIGINT,
                shop_log_channel_id BIGINT,
                history_log_channel_id BIGINT,
                leaderboard_channel_id BIGINT,
                leaderboard_message_id BIGINT,
                shop_channel_id BIGINT,
                shop_message_id BIGINT,
                battle_duration_sec INT NOT NULL DEFAULT 300,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )

        for col_sql in [
            "ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS battle_announce_channel_id BIGINT",
            "ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS tx_log_channel_id BIGINT",
            "ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS shop_log_channel_id BIGINT",
            "ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS history_log_channel_id BIGINT",
            "ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS leaderboard_channel_id BIGINT",
            "ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS leaderboard_message_id BIGINT",
            "ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS shop_channel_id BIGINT",
            "ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS shop_message_id BIGINT",
            "ALTER TABLE guild_config ADD COLUMN IF NOT EXISTS battle_duration_sec INT NOT NULL DEFAULT 300",
        ]:
            await conn.execute(col_sql)

        await _ensure_users_schema(conn)
        await _migrate_text_id_to_bigint(conn, "guild_config", "guild_id")
        await _ensure_inventory_schema(conn)

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ledger (
                id SERIAL PRIMARY KEY,
                guild_id BIGINT,
                actor_id BIGINT,
                target_id BIGINT,
                entry_type TEXT NOT NULL,
                amount BIGINT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS battles (
                battle_id TEXT PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                channel_id BIGINT NOT NULL,
                message_id BIGINT,
                mode TEXT NOT NULL,
                team_a BIGINT[] NOT NULL,
                team_b BIGINT[] NOT NULL,
                score_a BIGINT NOT NULL DEFAULT 0,
                score_b BIGINT NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                reward_claimed BOOLEAN NOT NULL DEFAULT FALSE,
                ends_at DOUBLE PRECISION NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS battle_invites (
                invite_id TEXT PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                origin_channel_id BIGINT NOT NULL,
                challenger_id BIGINT NOT NULL,
                mode TEXT NOT NULL,
                team_a BIGINT[] NOT NULL,
                team_b BIGINT[] NOT NULL,
                accepted_ids BIGINT[] NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS battle_history (
                id SERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                battle_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                team_a BIGINT[] NOT NULL,
                team_b BIGINT[] NOT NULL,
                score_a BIGINT NOT NULL,
                score_b BIGINT NOT NULL,
                outcome TEXT NOT NULL,
                reward_amount BIGINT NOT NULL DEFAULT 0,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.tables
                    WHERE table_schema = 'public' AND table_name = 'shop_items'
                ) AND NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'shop_items' AND column_name = 'item_key'
                ) THEN
                    DROP TABLE shop_items CASCADE;
                END IF;
            END $$;
            CREATE TABLE IF NOT EXISTS shop_items (
                item_key TEXT PRIMARY KEY,
                emoji TEXT NOT NULL,
                name TEXT NOT NULL,
                price BIGINT NOT NULL,
                active BOOLEAN NOT NULL DEFAULT TRUE,
                sort_order INT NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_users_wins ON users (wins DESC);
            CREATE INDEX IF NOT EXISTS idx_users_weekly ON users (weekly_score DESC);
            CREATE INDEX IF NOT EXISTS idx_users_rewards ON users (total_rewards DESC);
            CREATE INDEX IF NOT EXISTS idx_battle_invites_guild_status ON battle_invites (guild_id, status, created_at DESC);
            """
        )

        await _migrate_text_id_to_bigint(conn, "ledger", "guild_id")
        await _migrate_text_id_to_bigint(conn, "ledger", "actor_id")
        await _migrate_text_id_to_bigint(conn, "ledger", "target_id")
        await _migrate_text_id_to_bigint(conn, "battle_invites", "guild_id")
        await _migrate_text_id_to_bigint(conn, "battle_invites", "challenger_id")

        for idx, (key, emoji, name, price) in enumerate(DEFAULT_GIFTS):
            await conn.execute(
                """
                INSERT INTO shop_items (item_key, emoji, name, price, active, sort_order)
                VALUES ($1, $2, $3, $4, TRUE, $5)
                ON CONFLICT (item_key) DO NOTHING
                """,
                str(key),
                str(emoji),
                str(name),
                int(price),
                int(idx),
            )


async def ensure_user(conn: asyncpg.Connection, user_id: int) -> None:
    await conn.execute("INSERT INTO users (user_id) VALUES ($1) ON CONFLICT (user_id) DO NOTHING", int(user_id))


async def get_guild_config(guild_id: int) -> dict:
    assert bot.db is not None
    gid = int(guild_id)
    async with bot.db.acquire() as conn:
        await conn.execute(
            "INSERT INTO guild_config (guild_id, battle_duration_sec) VALUES ($1, $2) ON CONFLICT (guild_id) DO NOTHING",
            gid,
            int(DEFAULT_BATTLE_DURATION),
        )
        row = await conn.fetchrow("SELECT * FROM guild_config WHERE guild_id = $1", gid)
        return dict(row)


async def set_guild_field(guild_id: int, field: str, value) -> None:
    assert bot.db is not None
    allowed = {
        "battle_announce_channel_id",
        "tx_log_channel_id",
        "shop_log_channel_id",
        "history_log_channel_id",
        "leaderboard_channel_id",
        "leaderboard_message_id",
        "shop_channel_id",
        "shop_message_id",
        "battle_duration_sec",
    }
    if field not in allowed:
        return
    gid = int(guild_id)
    val = None if value is None else int(value)
    async with bot.db.acquire() as conn:
        await conn.execute(
            f"INSERT INTO guild_config (guild_id, {field}) VALUES ($1, $2) ON CONFLICT (guild_id) DO UPDATE SET {field} = EXCLUDED.{field}, updated_at = NOW()",
            gid,
            val,
        )


async def send_unified_log(guild_id: int, title: str, description: str, shop: bool = False) -> None:
    cfg = await get_guild_config(int(guild_id))
    ch_id = cfg.get("tx_log_channel_id") or cfg.get("shop_log_channel_id")
    if not ch_id:
        return
    ch = bot.get_channel(int(ch_id))
    if isinstance(ch, discord.TextChannel):
        embed = discord.Embed(title=title, description=description, color=discord.Color.gold() if shop else discord.Color.dark_theme())
        try:
            await ch.send(embed=embed)
        except Exception:
            pass


async def add_coins(
    target_id: int,
    amount: int,
    entry_type: str,
    guild_id: Optional[int] = None,
    actor_id: Optional[int] = None,
    details: str = "",
    count_as_reward: bool = False,
) -> int:
    assert bot.db is not None
    tid = int(target_id)
    amt = int(amount)
    async with bot.db.acquire() as conn:
        async with conn.transaction():
            await ensure_user(conn, tid)
            reward_inc = max(0, amt) if count_as_reward else 0
            row = await conn.fetchrow(
                "UPDATE users SET balance = GREATEST(0, balance + $2), total_rewards = total_rewards + $3, weekly_score = weekly_score + $3, updated_at = NOW() WHERE user_id = $1 RETURNING balance",
                tid,
                amt,
                reward_inc,
            )
            await conn.execute(
                "INSERT INTO ledger (guild_id, actor_id, target_id, entry_type, amount, details) VALUES ($1, $2, $3, $4, $5, $6)",
                int(guild_id) if guild_id is not None else None,
                int(actor_id) if actor_id is not None else None,
                tid,
                str(entry_type),
                amt,
                str(details),
            )
            new_bal = int(row["balance"])
    if guild_id:
        await send_unified_log(
            int(guild_id),
            "💳 سجل المعاملات",
            f"**النوع:** `{entry_type}`\n**العضو:** <@{tid}>\n**المبلغ:** `{amt:+,}`\n**الرصيد:** `{new_bal:,}`\n**التفاصيل:** {details}",
            shop=False,
        )
    return new_bal


async def reset_user_wallet(target_id: int, guild_id: Optional[int] = None, actor_id: Optional[int] = None) -> None:
    assert bot.db is not None
    tid = int(target_id)
    async with bot.db.acquire() as conn:
        async with conn.transaction():
            await ensure_user(conn, tid)
            await conn.execute(
                "UPDATE users SET balance = 0, total_rewards = 0, weekly_score = 0, updated_at = NOW() WHERE user_id = $1",
                tid,
            )
            await conn.execute("DELETE FROM user_inventory WHERE user_id = $1", tid)
            await conn.execute(
                "INSERT INTO ledger (guild_id, actor_id, target_id, entry_type, amount, details) VALUES ($1, $2, $3, 'ADMIN_RESET', 0, 'تصفير عملات ومخزون المحفظة')",
                int(guild_id) if guild_id is not None else None,
                int(actor_id) if actor_id is not None else None,
                tid,
            )
    if guild_id:
        await send_unified_log(
            int(guild_id),
            "🧹 تصفير محفظة",
            f"تم تصفير عملات ومخزون <@{tid}> بواسطة <@{actor_id}>." if actor_id else f"تم تصفير عملات ومخزون <@{tid}>.",
        )


async def refresh_leaderboard_channel(guild: discord.Guild, target_channel: Optional[discord.TextChannel] = None) -> None:
    cfg = await get_guild_config(guild.id)
    ch = target_channel
    if not ch and cfg.get("leaderboard_channel_id"):
        fetched = bot.get_channel(int(cfg["leaderboard_channel_id"]))
        if isinstance(fetched, discord.TextChannel):
            ch = fetched
    if not ch:
        return
    old_msg_id = cfg.get("leaderboard_message_id")
    if old_msg_id:
        try:
            old_msg = await ch.fetch_message(int(old_msg_id))
            await old_msg.delete()
        except Exception:
            pass
    try:
        card = await render_leaderboard_card(guild)
        msg = await ch.send(file=card)
        await set_guild_field(guild.id, "leaderboard_channel_id", ch.id)
        await set_guild_field(guild.id, "leaderboard_message_id", msg.id)
    except Exception as e:
        print(f"[SUDANSHIP] refresh_leaderboard_channel error: {e}")


async def refresh_shop_message(guild: discord.Guild) -> None:
    cfg = await get_guild_config(guild.id)
    ch_id = cfg.get("shop_channel_id")
    msg_id = cfg.get("shop_message_id")
    if not ch_id or not msg_id:
        return
    ch = bot.get_channel(int(ch_id))
    if not isinstance(ch, discord.TextChannel):
        return
    try:
        msg = await ch.fetch_message(int(msg_id))
        await msg.edit(view=ShopPanelView())
    except Exception:
        pass


# ==============================================================================
# Battle Engine
# ==============================================================================

def find_battle_role_mention(guild: discord.Guild) -> str:
    role = discord.utils.find(lambda r: r.name.strip().upper() == "BATTLE", guild.roles)
    return role.mention if role else "@BATTLE"


def resolve_announce_channel(guild: discord.Guild, cfg: dict, fallback: Optional[discord.abc.Messageable]) -> Optional[discord.abc.Messageable]:
    ch_id = cfg.get("battle_announce_channel_id")
    if ch_id:
        ch = bot.get_channel(int(ch_id)) or guild.get_channel(int(ch_id))
        if isinstance(ch, discord.TextChannel):
            return ch
    vs_ch = discord.utils.find(
        lambda c: isinstance(c, discord.TextChannel) and c.name.strip().lower() in {"vs", "battles", "battle"},
        guild.channels,
    )
    return vs_ch or fallback


async def start_battle_now(guild: discord.Guild, fallback_channel: Optional[discord.abc.Messageable], mode: str, team_a: List[int], team_b: List[int]) -> Optional[dict]:
    assert bot.db is not None
    lock = bot.get_battle_lock(guild.id)
    async with lock:
        cfg = await get_guild_config(guild.id)
        duration = int(cfg.get("battle_duration_sec") or DEFAULT_BATTLE_DURATION)
        ends_at = time.time() + duration
        battle_id = f"BTL-{int(time.time())}-{random.randint(100, 999)}"
        channel = resolve_announce_channel(guild, cfg, fallback_channel)

        team_a = [int(u) for u in team_a]
        team_b = [int(u) for u in team_b]

        battle = {
            "battle_id": battle_id,
            "guild_id": int(guild.id),
            "channel_id": int(getattr(channel, "id", 0)),
            "message_id": None,
            "mode": str(mode),
            "team_a": team_a,
            "team_b": team_b,
            "score_a": 0,
            "score_b": 0,
            "reward_claimed": False,
            "ends_at": ends_at,
        }
        try:
            async with bot.db.acquire() as conn:
                await conn.execute(
                    "INSERT INTO battles (battle_id, guild_id, channel_id, mode, team_a, team_b, ends_at) VALUES ($1, $2, $3, $4, $5, $6, $7)",
                    battle_id,
                    int(guild.id),
                    int(battle["channel_id"]),
                    str(mode),
                    team_a,
                    team_b,
                    float(ends_at),
                )
                for uid in set(team_a + team_b):
                    await ensure_user(conn, uid)
                    await conn.execute("UPDATE users SET battles_played = battles_played + 1 WHERE user_id = $1", uid)
        except Exception as e:
            print(f"[SUDANSHIP] start_battle_now db error: {e}")
            traceback.print_exc()
            return None

        bot.active_battles[guild.id] = battle
        for uid in set(team_a + team_b):
            bot.busy_players[uid] = guild.id

        a_txt = " ".join(f"<@{u}>" for u in team_a)
        b_txt = " ".join(f"<@{u}>" for u in team_b)
        role_mention = find_battle_role_mention(guild)
        header = (
            f"مواجهة ثنائية {a_txt} VS {b_txt} الآن 🔥\n{role_mention}"
            if mode == "duo"
            else f"مواجهة بين {a_txt} VS {b_txt} نشوف منو الفائز 🔥\n{role_mention}"
        )

        if channel:
            try:
                card = await render_battle_card(guild, battle)
                msg = await channel.send(content=header, file=card, view=ActiveBattleView())
            except Exception as e:
                print(f"[SUDANSHIP] battle card send error, falling back to text: {e}")
                msg = await channel.send(content=header, view=ActiveBattleView())
            battle["message_id"] = int(msg.id)
            try:
                async with bot.db.acquire() as conn:
                    await conn.execute("UPDATE battles SET message_id = $1 WHERE battle_id = $2", int(msg.id), battle_id)
            except Exception as e:
                print(f"[SUDANSHIP] battle message_id update error: {e}")
        else:
            print(f"[SUDANSHIP] No announce channel found for guild {guild.id}")
        return battle


async def finish_battle(guild_id: int, forced: bool = False) -> Optional[str]:
    assert bot.db is not None
    gid = int(guild_id)
    lock = bot.get_battle_lock(gid)
    async with lock:
        battle = bot.active_battles.pop(gid, None)
        if not battle:
            return None
        for uid in set(battle["team_a"] + battle["team_b"]):
            bot.busy_players.pop(int(uid), None)

        battle_id = str(battle["battle_id"])
        sa, sb = int(battle["score_a"]), int(battle["score_b"])
        if sa == sb:
            outcome = "DRAW"
            reward = 0
        elif sa > sb:
            outcome = "A"
            reward = sa
        else:
            outcome = "B"
            reward = sb

        async with bot.db.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("SELECT reward_claimed FROM battles WHERE battle_id = $1", battle_id)
                already_claimed = bool(row["reward_claimed"]) if row else False
                claim_now = (outcome != "DRAW") and (not already_claimed) and (reward > 0)

                await conn.execute(
                    "UPDATE battles SET status = 'finished', score_a = $2, score_b = $3, reward_claimed = $4 WHERE battle_id = $1",
                    battle_id,
                    sa,
                    sb,
                    bool(already_claimed or claim_now),
                )
                if outcome == "DRAW":
                    for uid in set(battle["team_a"] + battle["team_b"]):
                        await ensure_user(conn, int(uid))
                        await conn.execute("UPDATE users SET draws = draws + 1 WHERE user_id = $1", int(uid))
                else:
                    winners = [int(u) for u in (battle["team_a"] if outcome == "A" else battle["team_b"])]
                    for uid in winners:
                        await ensure_user(conn, uid)
                        await conn.execute("UPDATE users SET wins = wins + 1 WHERE user_id = $1", uid)
                    if claim_now:
                        per_winner = max(1, reward // len(winners))
                        for uid in winners:
                            await conn.execute(
                                "UPDATE users SET balance = balance + $2, total_rewards = total_rewards + $2, weekly_score = weekly_score + $2 WHERE user_id = $1",
                                uid,
                                per_winner,
                            )
                            await conn.execute(
                                "INSERT INTO ledger (guild_id, actor_id, target_id, entry_type, amount, details) VALUES ($1, NULL, $2, 'BATTLE_REWARD', $3, $4)",
                                gid,
                                uid,
                                per_winner,
                                f"مكافأة دعم الفوز في {battle_id}",
                            )

                await conn.execute(
                    "INSERT INTO battle_history (guild_id, battle_id, mode, team_a, team_b, score_a, score_b, outcome, reward_amount) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
                    gid,
                    battle_id,
                    str(battle["mode"]),
                    [int(u) for u in battle["team_a"]],
                    [int(u) for u in battle["team_b"]],
                    sa,
                    sb,
                    outcome,
                    int(reward if claim_now else 0),
                )

        guild = bot.get_guild(gid)
        if guild:
            cfg = await get_guild_config(gid)
            ch = resolve_announce_channel(guild, cfg, bot.get_channel(int(battle.get("channel_id") or 0)))
            if isinstance(ch, discord.TextChannel):
                if outcome == "DRAW":
                    p_txt = " ".join(f"<@{u}>" for u in set(battle["team_a"] + battle["team_b"]))
                    msg_txt = f"تعادل {p_txt} — لا توجد مكافأة فائز."
                else:
                    winners = battle["team_a"] if outcome == "A" else battle["team_b"]
                    w_txt = " ".join(f"(<@{u}>)🏆" for u in winners)
                    tag = " (إنهاء إداري)" if forced else ""
                    msg_txt = f"الفائز {w_txt}{tag} | الدعم: `{reward:,}`"
                try:
                    card = await render_result_card(guild, battle, outcome, reward)
                    await ch.send(content=msg_txt, file=card)
                except Exception as e:
                    print(f"[SUDANSHIP] result card send error, falling back to text: {e}")
                    await ch.send(content=msg_txt)

            hist_ch_id = cfg.get("history_log_channel_id")
            if hist_ch_id:
                hch = bot.get_channel(int(hist_ch_id))
                if isinstance(hch, discord.TextChannel):
                    a_txt = " ".join(f"<@{u}>" for u in battle["team_a"])
                    b_txt = " ".join(f"<@{u}>" for u in battle["team_b"])
                    outcome_ar = "تعادل" if outcome == "DRAW" else f"فوز الفريق {outcome}"
                    emb = discord.Embed(title=f"📜 نتيجة مواجهة `{battle_id}`", color=discord.Color.gold())
                    emb.add_field(name="النتيجة", value=outcome_ar, inline=True)
                    emb.add_field(name="الدعم", value=f"`{reward:,}`", inline=True)
                    emb.add_field(name="الأطراف", value=f"{a_txt} (`{sa:,}`) VS {b_txt} (`{sb:,}`)", inline=False)
                    try:
                        await hch.send(embed=emb)
                    except Exception:
                        pass

            await refresh_leaderboard_channel(guild)
        return outcome


async def restore_active_battles(client: SudanshipBot) -> None:
    assert client.db is not None
    async with client.db.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM battles WHERE status = 'active'")
    now = time.time()
    for r in rows:
        gid = int(r["guild_id"])
        b = {
            "battle_id": str(r["battle_id"]),
            "guild_id": gid,
            "channel_id": int(r["channel_id"]),
            "message_id": int(r["message_id"]) if r["message_id"] is not None else None,
            "mode": str(r["mode"]),
            "team_a": [int(u) for u in r["team_a"]],
            "team_b": [int(u) for u in r["team_b"]],
            "score_a": int(r["score_a"]),
            "score_b": int(r["score_b"]),
            "reward_claimed": bool(r["reward_claimed"]),
            "ends_at": float(r["ends_at"]),
        }
        if b["ends_at"] > now:
            client.active_battles[gid] = b
            for uid in set(b["team_a"] + b["team_b"]):
                client.busy_players[int(uid)] = gid
        else:
            client.active_battles[gid] = b
            try:
                await finish_battle(gid, forced=False)
            except Exception as e:
                print(f"[SUDANSHIP] restore finish error ({gid}): {e}")


# ==============================================================================
# Wallet Embed Helper
# ==============================================================================

async def send_wallet_embed(interaction: discord.Interaction) -> None:
    assert bot.db is not None
    if not await safe_defer(interaction, ephemeral=True):
        return
    uid = int(interaction.user.id)
    bal = 0
    inv_rows = []
    try:
        async with bot.db.acquire() as conn:
            await ensure_user(conn, uid)
            u = await conn.fetchrow("SELECT balance FROM users WHERE user_id = $1", uid)
            bal = int(u["balance"]) if u else 0

            inv_cols = {
                str(r["column_name"]).lower()
                for r in await conn.fetch(
                    """
                    SELECT column_name FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'user_inventory'
                    """
                )
            }
            key_col = "item_key" if "item_key" in inv_cols else next(
                (c for c in ("gift_key", "item_id", "gift_id", "key", "code") if c in inv_cols),
                None,
            )
            qty_col = "qty" if "qty" in inv_cols else next(
                (c for c in ("quantity", "count", "amount") if c in inv_cols),
                None,
            )
            if key_col and qty_col:
                inv_rows = await conn.fetch(
                    f"""
                    SELECT
                        inv.{key_col}::TEXT AS item_key,
                        COALESCE(s.emoji, '🎁') AS emoji,
                        COALESCE(s.name, inv.{key_col}::TEXT) AS name,
                        COALESCE(s.price, 0) AS price,
                        inv.{qty_col} AS qty
                    FROM user_inventory inv
                    LEFT JOIN shop_items s ON s.item_key = inv.{key_col}::TEXT
                    WHERE inv.user_id = $1 AND inv.{qty_col} > 0
                    ORDER BY COALESCE(s.price, 0) ASC, name ASC
                    """,
                    uid,
                )
    except Exception as e:
        print(f"[SUDANSHIP] wallet db error: {e}")
        await safe_reply(interaction, content="يا زول المحفظة فيها مشكلة في قاعدة البيانات حالياً، جرب بعد شوية.", ephemeral=True)
        return

    if inv_rows:
        gifts_txt = "\n".join(
            f"{r['emoji']} **{r['name']}** | `{int(r['price']):,}` عملة (x{int(r['qty'])})"
            for r in inv_rows
        )
    else:
        gifts_txt = "ما عندك هدايا حالياً."

    embed = discord.Embed(title=sanitize_display_name(interaction.user.display_name, 40), color=discord.Color.gold())
    embed.set_thumbnail(url=interaction.user.display_avatar.url)
    embed.add_field(name="عملاتك", value=f"{bal:,} عملات", inline=False)
    embed.add_field(name="الهدايا", value=gifts_txt, inline=False)
    await safe_reply(interaction, embed=embed, ephemeral=True)


# ==============================================================================
# Views & Modals
# ==============================================================================

class BattleInviteView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="تأكيد", style=discord.ButtonStyle.secondary, custom_id="sdn_inv_accept")
    async def accept_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        assert bot.db is not None
        if not await safe_defer(interaction, ephemeral=True):
            return
        uid = int(interaction.user.id)
        async with bot.db.acquire() as conn:
            inv = await conn.fetchrow(
                "SELECT * FROM battle_invites WHERE status = 'pending' AND $1 = ANY(team_b) ORDER BY created_at DESC LIMIT 1",
                uid,
            )
            if not inv:
                inv = await conn.fetchrow("SELECT * FROM battle_invites WHERE status = 'pending' ORDER BY created_at DESC LIMIT 1")
            if not inv:
                await safe_reply(interaction, content="ما في دعوة معلقة.", ephemeral=True)
                return
            guild = bot.get_guild(int(inv["guild_id"]))
            if not guild:
                return
            if guild.id in bot.active_battles:
                await safe_reply(interaction, content="في جولة شغالة هسه، انتظر شوية.", ephemeral=True)
                return
            accepted = [int(u) for u in inv["accepted_ids"]]
            if uid not in accepted:
                accepted.append(uid)
            if not set(int(u) for u in inv["team_b"]).issubset(set(accepted)):
                await conn.execute("UPDATE battle_invites SET accepted_ids = $2 WHERE invite_id = $1", str(inv["invite_id"]), accepted)
                await safe_reply(interaction, content="تمام، سجلنا تأكيدك ومستنيين الباقي.", ephemeral=True)
                return
            await conn.execute("UPDATE battle_invites SET status = 'accepted', accepted_ids = $2 WHERE invite_id = $1", str(inv["invite_id"]), accepted)

        await safe_reply(interaction, content="يلا بينا! المواجهة بدأت 🔥", ephemeral=True)
        ch = bot.get_channel(int(inv["origin_channel_id"]))
        await start_battle_now(guild, ch, str(inv["mode"]), [int(u) for u in inv["team_a"]], [int(u) for u in inv["team_b"]])

    @discord.ui.button(label="رفض", style=discord.ButtonStyle.secondary, custom_id="sdn_inv_decline")
    async def decline_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        assert bot.db is not None
        if not await safe_defer(interaction, ephemeral=True):
            return
        uid = int(interaction.user.id)
        async with bot.db.acquire() as conn:
            inv = await conn.fetchrow(
                "SELECT * FROM battle_invites WHERE status = 'pending' AND $1 = ANY(team_b) ORDER BY created_at DESC LIMIT 1",
                uid,
            )
            if not inv:
                inv = await conn.fetchrow("SELECT * FROM battle_invites WHERE status = 'pending' ORDER BY created_at DESC LIMIT 1")
            if not inv:
                await safe_reply(interaction, content="ما في دعوة معلقة.", ephemeral=True)
                return
            await conn.execute("UPDATE battle_invites SET status = 'declined' WHERE invite_id = $1", str(inv["invite_id"]))
        try:
            challenger = await bot.fetch_user(int(inv["challenger_id"]))
            await challenger.send(f"العضو {interaction.user.mention} رفض مواجهتك.")
        except Exception:
            ch = bot.get_channel(int(inv["origin_channel_id"]))
            if isinstance(ch, discord.TextChannel):
                await ch.send(f"<@{int(inv['challenger_id'])}> العضو {interaction.user.mention} رفض مواجهتك.")
        await safe_reply(interaction, content="تم رفض المواجهة.", ephemeral=True)


class DuoOpponentsSelectView(discord.ui.View):
    def __init__(self, challenger_id: int, partner_id: int, origin_channel_id: int) -> None:
        super().__init__(timeout=120)
        self.challenger_id = int(challenger_id)
        self.partner_id = int(partner_id)
        self.origin_channel_id = int(origin_channel_id)

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="اختر العضوين المنافسين (2)", min_values=2, max_values=2)
    async def pick_opps(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        assert interaction.guild is not None and bot.db is not None
        team_a = [self.challenger_id, self.partner_id]
        team_b = [int(u.id) for u in select.values]
        if set(team_a) & set(team_b):
            await safe_reply(interaction, content="ما ينفع نفس العضو يكون في الفريقين.", ephemeral=True)
            return
        inv_id = f"INV-{int(time.time())}-{random.randint(100, 999)}"
        async with bot.db.acquire() as conn:
            await conn.execute(
                "INSERT INTO battle_invites (invite_id, guild_id, origin_channel_id, challenger_id, mode, team_a, team_b) VALUES ($1, $2, $3, $4, 'duo', $5, $6)",
                inv_id,
                int(interaction.guild.id),
                self.origin_channel_id,
                self.challenger_id,
                team_a,
                team_b,
            )
        await send_invite_notifications(interaction, team_a, team_b, "مواجهة ثنائية (2v2)")


class DuoPartnerSelectView(discord.ui.View):
    def __init__(self, challenger_id: int, origin_channel_id: int) -> None:
        super().__init__(timeout=120)
        self.challenger_id = int(challenger_id)
        self.origin_channel_id = int(origin_channel_id)

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="اختر زميلك في الفريق (1)", min_values=1, max_values=1)
    async def pick_partner(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        partner = select.values[0]
        if int(partner.id) == self.challenger_id or partner.bot:
            await safe_reply(interaction, content="اختار زميل صح.", ephemeral=True)
            return
        embed = discord.Embed(title="الخطوة 2: اختر الخصمين", description="حدد العضوين اللي حتواجهونهم.", color=discord.Color.dark_theme())
        await safe_reply(
            interaction,
            embed=embed,
            view=DuoOpponentsSelectView(self.challenger_id, int(partner.id), self.origin_channel_id),
            ephemeral=True,
        )


class SoloOpponentSelectView(discord.ui.View):
    def __init__(self, challenger_id: int, origin_channel_id: int) -> None:
        super().__init__(timeout=120)
        self.challenger_id = int(challenger_id)
        self.origin_channel_id = int(origin_channel_id)

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="اختر المنافس من السيرفر", min_values=1, max_values=1)
    async def pick_opp(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        assert interaction.guild is not None and bot.db is not None
        opp = select.values[0]
        if int(opp.id) == self.challenger_id or opp.bot:
            await safe_reply(interaction, content="اختار منافس صح.", ephemeral=True)
            return
        team_a = [self.challenger_id]
        team_b = [int(opp.id)]
        inv_id = f"INV-{int(time.time())}-{random.randint(100, 999)}"
        async with bot.db.acquire() as conn:
            await conn.execute(
                "INSERT INTO battle_invites (invite_id, guild_id, origin_channel_id, challenger_id, mode, team_a, team_b) VALUES ($1, $2, $3, $4, 'solo', $5, $6)",
                inv_id,
                int(interaction.guild.id),
                self.origin_channel_id,
                self.challenger_id,
                team_a,
                team_b,
            )
        await send_invite_notifications(interaction, team_a, team_b, "مواجهة فردية (1v1)")


async def send_invite_notifications(interaction: discord.Interaction, team_a: List[int], team_b: List[int], label: str) -> None:
    assert interaction.guild is not None
    challenger = interaction.user
    embed = discord.Embed(
        title="⚔️ دعوة مواجهة BATTLE",
        description=f"**{sanitize_display_name(challenger.display_name, 30)}** مناديك لمواجهة BATTLE هسه!",
        color=discord.Color.dark_theme(),
    )
    embed.set_thumbnail(url=challenger.display_avatar.url)
    failed_dm: List[int] = []
    for uid in team_b:
        member = interaction.guild.get_member(int(uid))
        if not member:
            failed_dm.append(int(uid))
            continue
        try:
            await member.send(embed=embed, view=BattleInviteView())
        except Exception:
            failed_dm.append(int(uid))
    if failed_dm:
        mentions = " ".join(f"<@{u}>" for u in set(team_a + failed_dm))
        await safe_reply(interaction, content=f"{mentions} — أكّد أو ارفض {label} هنا:", embed=embed, view=BattleInviteView(), ephemeral=False)
    else:
        await safe_reply(interaction, content="رسلنا الدعوة في الخاص ✅", ephemeral=True)


class BattlePanelView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="بدء مواجهة", style=discord.ButtonStyle.secondary, custom_id="sdn_btn_start", row=0)
    async def start_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        if interaction.guild.id in bot.active_battles:
            await safe_reply(interaction, content="في جولة شغالة هسه، انتظر شوية.", ephemeral=True)
            return
        if int(interaction.user.id) in bot.busy_players:
            await safe_reply(interaction, content="أنت أصلاً لاعب في جولة هسه.", ephemeral=True)
            return
        embed = discord.Embed(title="اختر المنافس", description="حدد العضو اللي حتواجهو.", color=discord.Color.dark_theme())
        await safe_reply(interaction, embed=embed, view=SoloOpponentSelectView(int(interaction.user.id), int(interaction.channel_id or 0)), ephemeral=True)

    @discord.ui.button(label="مواجهة ثنائية", style=discord.ButtonStyle.secondary, custom_id="sdn_btn_duo", row=0)
    async def duo_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        if interaction.guild.id in bot.active_battles:
            await safe_reply(interaction, content="في جولة شغالة هسه، انتظر شوية.", ephemeral=True)
            return
        if int(interaction.user.id) in bot.busy_players:
            await safe_reply(interaction, content="أنت أصلاً لاعب في جولة هسه.", ephemeral=True)
            return
        embed = discord.Embed(title="الخطوة 1: اختر زميلك", description="حدد زميلك في الفريق الثنائي.", color=discord.Color.dark_theme())
        await safe_reply(interaction, embed=embed, view=DuoPartnerSelectView(int(interaction.user.id), int(interaction.channel_id or 0)), ephemeral=True)

    @discord.ui.button(label="مواجهة عشوائية", style=discord.ButtonStyle.secondary, custom_id="sdn_btn_random", row=0)
    async def random_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        if interaction.guild.id in bot.active_battles:
            await safe_reply(interaction, content="في جولة شغالة هسه، انتظر شوية.", ephemeral=True)
            return
        if int(interaction.user.id) in bot.busy_players:
            await safe_reply(interaction, content="أنت أصلاً لاعب في جولة هسه.", ephemeral=True)
            return
        uid = int(interaction.user.id)
        for idx, (q_uid, q_gid, _) in enumerate(bot.random_queue):
            if int(q_gid) == int(interaction.guild.id) and int(q_uid) != uid:
                bot.random_queue.pop(idx)
                await safe_reply(interaction, content="لقينا ليك منافس 🎲 يلا نبدأ!", ephemeral=True)
                await start_battle_now(interaction.guild, interaction.channel, "solo", [int(q_uid)], [uid])
                return
        if not any(int(q_uid) == uid for q_uid, _, _ in bot.random_queue):
            bot.random_queue.append((uid, int(interaction.guild.id), int(interaction.channel_id or 0)))
        await safe_reply(interaction, content="انتظر عضو وبنعلن طوالي.", ephemeral=True)

    @discord.ui.button(label="محفظة", style=discord.ButtonStyle.secondary, custom_id="sdn_btn_wallet", row=1)
    async def wallet_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await send_wallet_embed(interaction)

    @discord.ui.button(label="عملات", style=discord.ButtonStyle.secondary, custom_id="sdn_btn_coins", row=1)
    async def coins_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = discord.Embed(
            title="🪙 جمع العملات — SUDANSHIP",
            description="يا هلا بيك في sudanship:\nكل ساعة في الفويس بتاخد 10 عملات، ولو عايز شحن افتح تكت.",
            color=discord.Color.gold(),
        )
        await safe_reply(interaction, embed=embed, ephemeral=True)


class ActiveBattleView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="إرسال هدية", style=discord.ButtonStyle.secondary, custom_id="sdn_btn_send_gift")
    async def send_gift_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        assert bot.db is not None
        if not interaction.guild or interaction.guild.id not in bot.active_battles:
            await safe_reply(interaction, content="الجولة خلصت، قفلنا الهدايا.", ephemeral=True)
            return
        if not await safe_defer(interaction, ephemeral=True):
            return
        battle = bot.active_battles[interaction.guild.id]
        async with bot.db.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT inv.item_key, inv.qty, COALESCE(s.emoji, '🎁') AS emoji, COALESCE(s.name, inv.item_key) AS name, COALESCE(s.price, 0) AS price
                FROM user_inventory inv
                LEFT JOIN shop_items s ON s.item_key = inv.item_key
                WHERE inv.user_id = $1 AND inv.qty > 0 AND COALESCE(s.active, TRUE) = TRUE
                ORDER BY COALESCE(s.price, 0) ASC
                """,
                int(interaction.user.id),
            )
        if not rows:
            await safe_reply(interaction, content="ما عندك هدايا في محفظتك هسه.", ephemeral=True)
            return
        gift_options = [discord.SelectOption(label=f"{r['emoji']} {r['name']} | {int(r['price']):,} (x{int(r['qty'])})"[:100], value=str(r["item_key"])) for r in rows[:25]]
        players = [int(uid) for uid in set(battle["team_a"] + battle["team_b"]) if int(uid) != int(interaction.user.id)]
        player_options = []
        for uid in players[:25]:
            member = interaction.guild.get_member(uid)
            label = sanitize_display_name(member.display_name, 80) if member else str(uid)
            player_options.append(discord.SelectOption(label=label[:100], value=str(uid)))
        await safe_reply(
            interaction,
            content="اختار الهدية واللاعب اللي عايز تدعمو:",
            view=InventoryGiftSelectView(gift_options, player_options),
            ephemeral=True,
        )


class InventoryGiftSelectView(discord.ui.View):
    def __init__(self, gift_options: List[discord.SelectOption], player_options: List[discord.SelectOption]) -> None:
        super().__init__(timeout=90)
        self.selected_item_key: Optional[str] = None
        self.selected_recipient_id: Optional[int] = None

        gift_sel = discord.ui.Select(placeholder="اختار هدية من مخزونك...", options=gift_options, row=0)
        gift_sel.callback = self.on_gift
        self.add_item(gift_sel)

        if player_options:
            player_sel = discord.ui.Select(placeholder="اختار اللاعب المستهدف...", options=player_options, row=1)
            player_sel.callback = self.on_player
            self.add_item(player_sel)

    async def on_gift(self, interaction: discord.Interaction) -> None:
        self.selected_item_key = str(interaction.data["values"][0])
        await self._try_send(interaction)

    async def on_player(self, interaction: discord.Interaction) -> None:
        self.selected_recipient_id = int(interaction.data["values"][0])
        await self._try_send(interaction)

    async def _try_send(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None and bot.db is not None
        if not await safe_defer(interaction, ephemeral=True):
            return
        battle = bot.active_battles.get(interaction.guild.id)
        if not battle:
            await safe_reply(interaction, content="الجولة خلصت، قفلنا الهدايا.", ephemeral=True)
            return
        if not self.selected_item_key:
            await safe_reply(interaction, content="اختار الهدية أول.", ephemeral=True)
            return
        uid = int(interaction.user.id)
        team_a, team_b = [int(u) for u in battle["team_a"]], [int(u) for u in battle["team_b"]]
        recipient = self.selected_recipient_id
        if recipient is None:
            fallback_team = "B" if uid in team_a else "A"
            recipient = (team_a if fallback_team == "A" else team_b)[0]
        if recipient == uid:
            await safe_reply(interaction, content="ما ينفع تدعم نفسك يا زول.", ephemeral=True)
            return

        target_team = "A" if recipient in team_a else "B"

        async with bot.db.acquire() as conn:
            async with conn.transaction():
                inv = await conn.fetchrow("SELECT qty FROM user_inventory WHERE user_id = $1 AND item_key = $2", uid, self.selected_item_key)
                if not inv or int(inv["qty"]) <= 0:
                    await safe_reply(interaction, content="ما عندك هدايا في محفظتك.", ephemeral=True)
                    return
                item = await conn.fetchrow("SELECT emoji, name, price FROM shop_items WHERE item_key = $1", self.selected_item_key)
                price = int(item["price"]) if item else 0
                emoji = str(item["emoji"]) if item else "🎁"
                name = str(item["name"]) if item else self.selected_item_key
                await conn.execute("UPDATE user_inventory SET qty = qty - 1 WHERE user_id = $1 AND item_key = $2", uid, self.selected_item_key)
                if target_team == "A":
                    battle["score_a"] += price
                else:
                    battle["score_b"] += price
                await conn.execute("UPDATE battles SET score_a = $2, score_b = $3 WHERE battle_id = $1", str(battle["battle_id"]), int(battle["score_a"]), int(battle["score_b"]))
                await conn.execute("UPDATE users SET gifts_sent = gifts_sent + 1 WHERE user_id = $1", uid)
                await conn.execute("UPDATE users SET gifts_received = gifts_received + 1 WHERE user_id = $1", recipient)
                await conn.execute(
                    "INSERT INTO ledger (guild_id, actor_id, target_id, entry_type, amount, details) VALUES ($1, $2, $3, 'BATTLE_GIFT', $4, $5)",
                    int(interaction.guild.id),
                    uid,
                    recipient,
                    price,
                    f"{emoji} {name} في {battle['battle_id']}",
                )
        await send_unified_log(interaction.guild.id, "🎁 دعم مواجهة", f"<@{uid}> أرسل {emoji} **{name}** إلى <@{recipient}> (`{price:,}` عملة).", shop=True)
        await safe_reply(interaction, content=f"وصلت الهدية لـ <@{recipient}> ✅ وزدنا `{price:,}` دعم للفريق **{target_team}**.", ephemeral=True)


class ShopPanelView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        wallet_btn = discord.ui.Button(label="محفظة", style=discord.ButtonStyle.secondary, custom_id="sdn_shop_wallet", row=0)
        wallet_btn.callback = self.on_wallet
        self.add_item(wallet_btn)

        for idx, (key, emoji, _name, _price) in enumerate(DEFAULT_GIFTS[:13]):
            row = 1 + (idx // 5)
            btn = discord.ui.Button(emoji=emoji, style=discord.ButtonStyle.secondary, custom_id=f"sdn_buy_{key}", row=row)
            btn.callback = self._make_buy_callback(key, emoji)
            self.add_item(btn)

    async def on_wallet(self, interaction: discord.Interaction) -> None:
        await send_wallet_embed(interaction)

    def _make_buy_callback(self, key: str, emoji: str):
        async def callback(interaction: discord.Interaction) -> None:
            assert bot.db is not None
            if not await safe_defer(interaction, ephemeral=True):
                return
            uid = int(interaction.user.id)
            async with bot.db.acquire() as conn:
                async with conn.transaction():
                    await ensure_user(conn, uid)
                    item = await conn.fetchrow("SELECT name, price, active FROM shop_items WHERE item_key = $1", str(key))
                    if not item or not item["active"]:
                        await safe_reply(interaction, content="الهدية دي ما متاحة هسه.", ephemeral=True)
                        return
                    price = int(item["price"])
                    u = await conn.fetchrow("SELECT balance FROM users WHERE user_id = $1", uid)
                    bal = int(u["balance"]) if u else 0
                    if bal < price:
                        await safe_reply(interaction, content=f"عملاتك ما كافية (رصيدك: {bal:,} | سعر الهدية: {price:,}).", ephemeral=True)
                        return
                    new_bal = bal - price
                    await conn.execute("UPDATE users SET balance = $2, updated_at = NOW() WHERE user_id = $1", uid, new_bal)
                    await conn.execute(
                        "INSERT INTO user_inventory (user_id, item_key, qty) VALUES ($1, $2, 1) ON CONFLICT (user_id, item_key) DO UPDATE SET qty = user_inventory.qty + 1",
                        uid,
                        str(key),
                    )
                    await conn.execute(
                        "INSERT INTO ledger (guild_id, actor_id, target_id, entry_type, amount, details) VALUES ($1, $2, $2, 'SHOP_BUY', $3, $4)",
                        int(interaction.guild.id) if interaction.guild else None,
                        uid,
                        -price,
                        f"شراء {emoji} {item['name']}",
                    )
            if interaction.guild:
                await send_unified_log(interaction.guild.id, "🛒 شراء هدية", f"<@{uid}> اشترى {emoji} **{item['name']}** بسعر `{price:,}` عملة.", shop=True)
            await safe_reply(interaction, content=f"تم الشراء ✅ ({emoji} {item['name']} | {price:,} عملة) — الباقي: {new_bal:,}", ephemeral=True)
        return callback


class AdminChargeModal(discord.ui.Modal, title="شحن أو خصم رصيد المحفظة"):
    user_id = discord.ui.TextInput(label="العضو (ID أو منشن)", required=True)
    amount = discord.ui.TextInput(label="المبلغ (مثال: 50000 أو -1000)", required=True)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        if not await safe_defer(interaction, ephemeral=True):
            return
        try:
            uid = parse_user_id_loose(self.user_id.value)
            amt = parse_int_loose(self.amount.value)
        except ValueError:
            await safe_reply(interaction, content="اكتب ID صح ورقم صح.", ephemeral=True)
            return
        new_bal = await add_coins(uid, amt, "ADMIN_CHARGE", guild_id=interaction.guild.id, actor_id=interaction.user.id, details="شحن إداري للمحفظة", count_as_reward=amt > 0)
        await safe_reply(interaction, content=f"تم شحن محفظة <@{uid}> ✅ رصيدو هسه: `{new_bal:,}` عملة.", ephemeral=True)


class AdminResetModal(discord.ui.Modal, title="تصفير رصيد ومخزون عضو"):
    user_id = discord.ui.TextInput(label="العضو (ID أو منشن)", required=True)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        if not await safe_defer(interaction, ephemeral=True):
            return
        try:
            uid = parse_user_id_loose(self.user_id.value)
        except ValueError:
            await safe_reply(interaction, content="اكتب ID صح.", ephemeral=True)
            return
        await reset_user_wallet(uid, guild_id=interaction.guild.id, actor_id=interaction.user.id)
        await safe_reply(interaction, content=f"صفّرنا <@{uid}> ✅", ephemeral=True)


class AdminDurationModal(discord.ui.Modal, title="تحديد مدة الجولات (بالدقائق)"):
    minutes = discord.ui.TextInput(label="مدة الجولة بالدقائق", default="5", required=True)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        if not await safe_defer(interaction, ephemeral=True):
            return
        try:
            mins = parse_int_loose(self.minutes.value)
            if mins < 1 or mins > 120:
                raise ValueError
        except ValueError:
            await safe_reply(interaction, content="اكتب رقم بين 1 و 120.", ephemeral=True)
            return
        await set_guild_field(interaction.guild.id, "battle_duration_sec", mins * 60)
        await safe_reply(interaction, content=f"ضبطنا مدة الجولة {mins} دقيقة ✅", ephemeral=True)


class AdminAddGiftModal(discord.ui.Modal, title="إضافة أو تحديث هدية"):
    emoji = discord.ui.TextInput(label="الإيموجي (مثال: ⚽)", required=True)
    name = discord.ui.TextInput(label="الاسم", required=True)
    price = discord.ui.TextInput(label="السعر", required=True)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        assert bot.db is not None
        if not await safe_defer(interaction, ephemeral=True):
            return
        try:
            price_val = parse_int_loose(self.price.value)
        except ValueError:
            await safe_reply(interaction, content="السعر لازم يكون رقم.", ephemeral=True)
            return
        emoji_clean = self.emoji.value.strip()
        name_clean = self.name.value.strip()
        digest = hashlib.sha256(emoji_clean.encode("utf-8")).hexdigest()[:8]
        key = f"custom_{digest}"
        async with bot.db.acquire() as conn:
            await conn.execute(
                "INSERT INTO shop_items (item_key, emoji, name, price, active, sort_order) VALUES ($1, $2, $3, $4, TRUE, 99) ON CONFLICT (item_key) DO UPDATE SET name = EXCLUDED.name, price = EXCLUDED.price, active = TRUE",
                key,
                emoji_clean,
                name_clean,
                price_val,
            )
        if interaction.guild:
            await refresh_shop_message(interaction.guild)
            await send_unified_log(interaction.guild.id, "✨ تحديث المتجر", f"أضفنا/حدثنا الهدية {emoji_clean} **{name_clean}** بسعر `{price_val:,}`.", shop=True)
        await safe_reply(interaction, content=f"حفظنا الهدية {emoji_clean} | {price_val:,} عملة وحدثنا المتجر ✅", ephemeral=True)


class AdminPanelView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _check_admin(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.administrator:
            await safe_reply(interaction, content="ده للأدمن بس يا زول.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="شحن", style=discord.ButtonStyle.secondary, custom_id="sdn_adm_charge")
    async def charge_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await self._check_admin(interaction):
            await interaction.response.send_modal(AdminChargeModal())

    @discord.ui.button(label="تصفير", style=discord.ButtonStyle.secondary, custom_id="sdn_adm_reset")
    async def reset_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await self._check_admin(interaction):
            await interaction.response.send_modal(AdminResetModal())

    @discord.ui.button(label="تحديد مدة", style=discord.ButtonStyle.secondary, custom_id="sdn_adm_dur")
    async def dur_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await self._check_admin(interaction):
            await interaction.response.send_modal(AdminDurationModal())

    @discord.ui.button(label="هدية جديدة", style=discord.ButtonStyle.secondary, custom_id="sdn_adm_add_gift")
    async def add_gift_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await self._check_admin(interaction):
            await interaction.response.send_modal(AdminAddGiftModal())

    @discord.ui.button(label="إنهاء الجولة", style=discord.ButtonStyle.secondary, custom_id="sdn_adm_stop_battle")
    async def stop_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._check_admin(interaction) or not interaction.guild:
            return
        if not await safe_defer(interaction, ephemeral=True):
            return
        res = await finish_battle(interaction.guild.id, forced=True)
        await safe_reply(interaction, content="نهينا الجولة ✅" if res else "ما في جولة شغالة.", ephemeral=True)


# ==============================================================================
# Loops & Commands
# ==============================================================================

@tasks.loop(seconds=5)
async def battle_tick() -> None:
    now = time.time()
    expired = [gid for gid, b in list(bot.active_battles.items()) if now >= float(b["ends_at"])]
    for gid in expired:
        try:
            await finish_battle(gid, forced=False)
        except Exception as e:
            print(f"[SUDANSHIP] battle_tick error ({gid}): {e}")
            traceback.print_exc()


@tasks.loop(minutes=1)
async def voice_reward_tick() -> None:
    now = time.time()
    for guild in bot.guilds:
        for vc in guild.voice_channels:
            for member in vc.members:
                if member.bot:
                    continue
                key = (int(guild.id), int(member.id))
                joined = bot.voice_join_times.setdefault(key, now)
                if now - joined >= VOICE_REWARD_INTERVAL:
                    bot.voice_join_times[key] = now
                    await add_coins(member.id, VOICE_REWARD_COINS, "VOICE_REWARD", guild_id=guild.id, details="مكافأة ساعة في الروم الصوتي", count_as_reward=True)


@bot.event
async def on_ready() -> None:
    print(f"[SUDANSHIP] Ready as {bot.user}")
    for g in bot.guilds:
        try:
            if not g.chunked:
                await g.chunk(cache=True)
        except Exception:
            pass


@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
    if member.bot:
        return
    key = (int(member.guild.id), int(member.id))
    if before.channel is None and after.channel is not None:
        bot.voice_join_times[key] = time.time()
    elif before.channel is not None and after.channel is None:
        bot.voice_join_times.pop(key, None)


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError) -> None:
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("ده للأدمن بس يا زول.", delete_after=10)
        return
    if isinstance(error, commands.CommandNotFound):
        return
    print(f"[SUDANSHIP] Command error: {error}")
    traceback.print_exc()


@bot.command(name="لوحه", aliases=["لوحة"])
@commands.has_permissions(administrator=True)
async def panel_cmd(ctx: commands.Context, *, kind: str = "مواجهة") -> None:
    if "تحكم" in kind or "اداره" in kind or "إدارة" in kind:
        await ctx.send(content="🛡️ **لوحة تحكم الإدارة — SUDANSHIP**", view=AdminPanelView())
        return
    file = image_to_file(open_template("battle_panel", (1400, 320)), "battle_panel.jpg")
    await ctx.send(file=file, view=BattlePanelView())


@bot.command(name="متجر")
async def shop_cmd(ctx: commands.Context) -> None:
    assert ctx.guild is not None
    file = image_to_file(open_template("shop_panel", (1400, 320)), "shop_panel.jpg")
    msg = await ctx.send(file=file, view=ShopPanelView())
    await set_guild_field(ctx.guild.id, "shop_channel_id", ctx.channel.id)
    await set_guild_field(ctx.guild.id, "shop_message_id", msg.id)


@bot.command(name="ليدبورد", aliases=["ليد", "ليدربورد"])
async def leaderboard_cmd(ctx: commands.Context) -> None:
    assert ctx.guild is not None
    await refresh_leaderboard_channel(ctx.guild, ctx.channel)
    await ctx.send("تم", delete_after=5)


@bot.command(name="اعلن")
@commands.has_permissions(administrator=True)
async def announce_cmd(ctx: commands.Context, *, kind: str = "مواجهة") -> None:
    assert ctx.guild is not None
    await set_guild_field(ctx.guild.id, "battle_announce_channel_id", ctx.channel.id)
    await ctx.send(f"اعتمدنا الروم ده لإعلانات ({kind}) ✅")


@bot.command(name="لوق")
@commands.has_permissions(administrator=True)
async def log_cmd(ctx: commands.Context, *, kind: str = "معاملات") -> None:
    assert ctx.guild is not None
    await set_guild_field(ctx.guild.id, "tx_log_channel_id", ctx.channel.id)
    await set_guild_field(ctx.guild.id, "shop_log_channel_id", ctx.channel.id)
    await ctx.send("اعتمدنا الروم ده للوق المعاملات والمشتريات ✅")


@bot.command(name="سجل")
async def history_cmd(ctx: commands.Context, limit: int = 8) -> None:
    assert ctx.guild is not None and bot.db is not None
    await set_guild_field(ctx.guild.id, "history_log_channel_id", ctx.channel.id)
    limit = max(1, min(limit, 15))
    async with bot.db.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM battle_history WHERE guild_id = $1 ORDER BY id DESC LIMIT $2", int(ctx.guild.id), limit)
    if not rows:
        await ctx.send("📜 اعتمدنا الروم ده لسجل المواجهات (لسه ما في مواجهات مسجلة).")
        return
    embed = discord.Embed(title="📜 سجل المواجهات — SUDANSHIP", color=discord.Color.gold())
    for r in rows:
        a_txt = " ".join(f"<@{u}>" for u in r["team_a"])
        b_txt = " ".join(f"<@{u}>" for u in r["team_b"])
        outcome_ar = "تعادل" if r["outcome"] == "DRAW" else f"فوز الفريق {r['outcome']}"
        embed.add_field(
            name=f"`{r['battle_id']}` • {outcome_ar}",
            value=f"{a_txt} (`{int(r['score_a']):,}`) **VS** {b_txt} (`{int(r['score_b']):,}`)\nمكافأة الفائز: `{int(r['reward_amount']):,}`",
            inline=False,
        )
    await ctx.send(embed=embed)


@bot.command(name="تعديل_سجل")
@commands.has_permissions(administrator=True)
async def edit_history_cmd(ctx: commands.Context, battle_id: str, outcome: str, score_a: str, score_b: str) -> None:
    assert ctx.guild is not None and bot.db is not None
    norm = outcome.strip().upper()
    if norm not in {"A", "B", "DRAW"}:
        await ctx.send("النتيجة لازم تكون `A` أو `B` أو `DRAW`.")
        return
    try:
        sa = parse_int_loose(score_a)
        sb = parse_int_loose(score_b)
    except ValueError:
        await ctx.send("نقاط A و B لازم تكون أرقام.")
        return
    async with bot.db.acquire() as conn:
        row = await conn.fetchrow("SELECT id FROM battle_history WHERE guild_id = $1 AND battle_id = $2", int(ctx.guild.id), str(battle_id))
        if not row:
            await ctx.send("ما لقينا المواجهة دي في السجل.")
            return
        reward = 0 if norm == "DRAW" else (sa if norm == "A" else sb)
        await conn.execute(
            "UPDATE battle_history SET outcome = $1, score_a = $2, score_b = $3, reward_amount = $4 WHERE id = $5",
            norm,
            sa,
            sb,
            reward,
            int(row["id"]),
        )
    await ctx.send(f"عدلنا سجل `{battle_id}` لـ `{norm}` (`{sa:,}` - `{sb:,}`) ✅")


@bot.command(name="اداره", aliases=["إدارة"])
@commands.has_permissions(administrator=True)
async def admin_cmd(ctx: commands.Context) -> None:
    await ctx.send(content="🛡️ **لوحة تحكم الإدارة — SUDANSHIP**", view=AdminPanelView())


@bot.command(name="تصفير")
@commands.has_permissions(administrator=True)
async def reset_cmd(ctx: commands.Context, target_or_kind: str, member: Optional[str] = None) -> None:
    assert ctx.guild is not None
    raw_target = member if target_or_kind.strip() in {"عملات", "رصيد", "محفظة", "كوينز", "coins"} else target_or_kind
    if not raw_target:
        await ctx.send("الاستخدام الصحيح: `&تصفير @العضو` أو `&تصفير عملات @العضو`")
        return
    try:
        uid = parse_user_id_loose(raw_target)
    except ValueError:
        await ctx.send("تأكد من منشن العضو أو الـ ID.")
        return
    await reset_user_wallet(uid, guild_id=ctx.guild.id, actor_id=ctx.author.id)
    await ctx.send(f"تم تصفير عملات ومخزون <@{uid}> في المحفظة ✅")


@bot.command(name="شحن")
@commands.has_permissions(administrator=True)
async def charge_cmd(
    ctx: commands.Context,
    member_or_kind: str,
    member_or_amount: Optional[str] = None,
    amount_or_reason: Optional[str] = None,
    *,
    reason: str = "شحن إداري",
) -> None:
    assert ctx.guild is not None

    if member_or_kind.strip() in {"عملات", "رصيد", "محفظة", "كوينز", "coins"}:
        if not member_or_amount or not amount_or_reason:
            await ctx.send("الاستخدام الصحيح: `&شحن عملات @العضو العدد [السبب]`")
            return
        try:
            uid = parse_user_id_loose(member_or_amount)
            amt = parse_int_loose(amount_or_reason)
        except ValueError:
            await ctx.send("تأكد من المنشن/الـ ID وعدد العملات.")
            return
        target_mention = f"<@{uid}>"
        final_reason = reason or "شحن عملات إداري"
    else:
        if not member_or_amount:
            await ctx.send("الاستخدام الصحيح: `&شحن عملات @العضو العدد` أو `&شحن @العضو العدد`")
            return
        try:
            uid = parse_user_id_loose(member_or_kind)
            amt = parse_int_loose(member_or_amount)
        except ValueError:
            await ctx.send("تأكد من المنشن/الـ ID وعدد العملات.")
            return
        target_mention = f"<@{uid}>"
        extra = f" {amount_or_reason}".strip() if amount_or_reason else ""
        final_reason = f"{extra} {reason}".strip() if extra else reason

    new_bal = await add_coins(
        uid,
        amt,
        "ADMIN_CHARGE",
        guild_id=ctx.guild.id,
        actor_id=ctx.author.id,
        details=final_reason,
        count_as_reward=amt > 0,
    )
    await ctx.send(
        f"تم شحن محفظة {target_mention} `{amt:+,}` عملة ✅ — رصيدو الحالي (مواجهة/متجر): `{new_bal:,}`"
    )


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("DISCORD_TOKEN environment variable is missing.")
    bot.run(token)
