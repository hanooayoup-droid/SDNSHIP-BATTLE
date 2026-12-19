import io
import os
import random
import time
import traceback
from typing import Dict, List, Optional, Tuple

import asyncpg
import discord
from discord.ext import commands, tasks
from PIL import Image, ImageDraw, ImageFont

# ==============================================================================
# Configuration & Constants
# ==============================================================================

PREFIX = "&"
BATTLE_DURATION_SECONDS = 300  # 5 minutes
VOICE_REWARD_INTERVAL_SECONDS = 3600  # 1 hour
VOICE_REWARD_COINS = 10

GIFTS = [
    ("وردة", "🌹", 10),
    ("قلب", "❤️", 25),
    ("شوكولاتة", "🍫", 50),
    ("نجمة", "⭐", 75),
    ("ألماسة", "💎", 100),
    ("دبدوب", "🧸", 150),
    ("كعكة", "🎂", 250),
    ("تاج", "👑", 500),
    ("كأس", "🏆", 750),
    ("صاروخ", "🚀", 1000),
    ("خاتم ملكي", "💍", 2500),
    ("أسطورة", "🔱", 5000),
    ("مجرة", "🌌", 10000),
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

# ==============================================================================
# Intents & Bot Setup
# ==============================================================================

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True
intents.voice_states = True


class SudanshipBot(commands.Bot):
    def __init__(self) -> None:
        super().__init__(
            command_prefix=PREFIX,
            intents=intents,
            help_command=None,
        )
        self.db: Optional[asyncpg.Pool] = None
        self.active_battles: Dict[int, dict] = {}
        self.matchmaking_queue_solo: List[int] = []
        self.matchmaking_queue_duo: List[int] = []
        self.voice_join_times: Dict[Tuple[int, int], float] = {}
        self.asset_paths: Dict[str, str] = {}
        self.views_registered = False

    async def setup_hook(self) -> None:
        database_url = os.getenv("DATABASE_URL", "").strip()
        if not database_url:
            raise RuntimeError("DATABASE_URL environment variable is missing.")

        self.db = await asyncpg.create_pool(dsn=database_url, min_size=1, max_size=10)
        await init_db(self.db)
        self.asset_paths = discover_assets()
        print(f"[SUDANSHIP] Assets resolved: {self.asset_paths}")

        if not self.views_registered:
            self.add_view(BattlePanelView())
            self.add_view(AdminPanelView())
            self.add_view(ShopPanelView())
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


import asyncio  # noqa: E402

bot = SudanshipBot()

# ==============================================================================
# Asset Discovery & Image Helpers
# ==============================================================================


def discover_assets() -> Dict[str, str]:
    resolved: Dict[str, str] = {}
    search_dirs = [".", "assets", "/assets"]
    exts = [".png", ".jpg", ".jpeg", ".webp", ".png.jpg", ".jpg.jpg"]

    all_files: List[str] = []
    for folder in search_dirs:
        if os.path.isdir(folder):
            for root, _, files in os.walk(folder):
                for f in files:
                    all_files.append(os.path.join(root, f))

    for base in ASSET_BASES:
        found = None
        candidates = []
        for folder in ["assets", "."]:
            for ext in exts:
                candidates.append(os.path.join(folder, f"{base}{ext}"))
        for c in candidates:
            if os.path.isfile(c):
                found = c
                break
        if not found:
            for path in all_files:
                fname = os.path.basename(path).lower()
                if fname.startswith(base.lower()):
                    found = path
                    break
        if found:
            resolved[base] = found
    return resolved


def load_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


def open_template(key: str, fallback_size: Tuple[int, int] = (1024, 1024)) -> Image.Image:
    path = bot.asset_paths.get(key)
    if path and os.path.isfile(path):
        try:
            return Image.open(path).convert("RGBA")
        except Exception as e:
            print(f"[SUDANSHIP] Failed to open asset {key} ({path}): {e}")
    return Image.new("RGBA", fallback_size, (26, 12, 10, 255))


def make_circle_avatar(img_bytes: bytes, size: int) -> Image.Image:
    avatar = Image.open(io.BytesIO(img_bytes)).convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
    mask = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse((0, 0, size, size), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(avatar, (0, 0), mask)
    return out


async def fetch_avatar_bytes(user: discord.abc.User) -> Optional[bytes]:
    try:
        asset = user.display_avatar.replace(size=256, format="png")
        return await asset.read()
    except Exception:
        return None


def draw_centered_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    center_x: int,
    top_y: int,
    font: ImageFont.ImageFont,
    fill=(255, 240, 200, 255),
    stroke=(20, 8, 5, 255),
) -> None:
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    x = int(center_x - w / 2)
    draw.text((x, top_y), text, font=font, fill=fill, stroke_width=3, stroke_fill=stroke)


def image_to_discord_file(img: Image.Image, filename: str) -> discord.File:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=92)
    buf.seek(0)
    return discord.File(buf, filename=filename)


# ==============================================================================
# Database Layer (PostgreSQL / Neon)
# ==============================================================================


async def init_db(pool: asyncpg.Pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                balance BIGINT NOT NULL DEFAULT 0,
                wins BIGINT NOT NULL DEFAULT 0,
                battles_played BIGINT NOT NULL DEFAULT 0,
                gifts_received BIGINT NOT NULL DEFAULT 0,
                gifts_sent BIGINT NOT NULL DEFAULT 0,
                total_rewards BIGINT NOT NULL DEFAULT 0,
                weekly_score BIGINT NOT NULL DEFAULT 0,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS guild_config (
                guild_id BIGINT PRIMARY KEY,
                announce_channel_id BIGINT,
                tx_log_channel_id BIGINT,
                shop_log_channel_id BIGINT,
                leaderboard_channel_id BIGINT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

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
                ends_at DOUBLE PRECISION NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )


async def ensure_user(conn: asyncpg.Connection, user_id: int) -> None:
    await conn.execute(
        "INSERT INTO users (user_id) VALUES ($1) ON CONFLICT (user_id) DO NOTHING",
        user_id,
    )


async def get_user_stats(user_id: int) -> dict:
    assert bot.db is not None
    async with bot.db.acquire() as conn:
        await ensure_user(conn, user_id)
        row = await conn.fetchrow("SELECT * FROM users WHERE user_id = $1", user_id)
        return dict(row)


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
    async with bot.db.acquire() as conn:
        async with conn.transaction():
            await ensure_user(conn, target_id)
            reward_inc = max(0, amount) if count_as_reward else 0
            weekly_inc = max(0, amount) if count_as_reward else 0
            row = await conn.fetchrow(
                """
                UPDATE users
                SET balance = GREATEST(0, balance + $2),
                    total_rewards = total_rewards + $3,
                    weekly_score = weekly_score + $4,
                    updated_at = NOW()
                WHERE user_id = $1
                RETURNING balance
                """,
                target_id,
                amount,
                reward_inc,
                weekly_inc,
            )
            await conn.execute(
                """
                INSERT INTO ledger (guild_id, actor_id, target_id, entry_type, amount, details)
                VALUES ($1, $2, $3, $4, $5, $6)
                """,
                guild_id,
                actor_id,
                target_id,
                entry_type,
                amount,
                details,
            )
            new_balance = int(row["balance"])

    if guild_id:
        await send_tx_log(
            guild_id,
            f"💳 **{entry_type}** | المستهدف: <@{target_id}> | القيمة: `{amount:+}` | الرصيد الحالي: `{new_balance}` | {details}",
        )
    return new_balance


async def get_guild_config(guild_id: int) -> dict:
    assert bot.db is not None
    async with bot.db.acquire() as conn:
        await conn.execute(
            "INSERT INTO guild_config (guild_id) VALUES ($1) ON CONFLICT (guild_id) DO NOTHING",
            guild_id,
        )
        row = await conn.fetchrow("SELECT * FROM guild_config WHERE guild_id = $1", guild_id)
        return dict(row)


async def set_guild_channel(guild_id: int, column: str, channel_id: int) -> None:
    assert bot.db is not None
    allowed = {
        "announce_channel_id",
        "tx_log_channel_id",
        "shop_log_channel_id",
        "leaderboard_channel_id",
    }
    if column not in allowed:
        return
    async with bot.db.acquire() as conn:
        await conn.execute(
            f"""
            INSERT INTO guild_config (guild_id, {column})
            VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET {column} = EXCLUDED.{column}, updated_at = NOW()
            """,
            guild_id,
            channel_id,
        )


async def send_tx_log(guild_id: int, text: str, shop: bool = False) -> None:
    cfg = await get_guild_config(guild_id)
    ch_id = cfg.get("shop_log_channel_id") if shop else cfg.get("tx_log_channel_id")
    if not ch_id:
        return
    ch = bot.get_channel(ch_id)
    if isinstance(ch, discord.TextChannel):
        try:
            await ch.send(text)
        except Exception:
            pass


# ==============================================================================
# Smart Member Resolution (Full Guild Scan)
# ==============================================================================


async def resolve_member(guild: discord.Guild, user_id: int) -> Optional[discord.abc.User]:
    member = guild.get_member(user_id)
    if member:
        return member
    try:
        return await guild.fetch_member(user_id)
    except Exception:
        pass
    try:
        return await bot.fetch_user(user_id)
    except Exception:
        return None


async def resolve_user_input(guild: discord.Guild, raw: str) -> Optional[discord.Member]:
    cleaned = raw.strip().replace("<@", "").replace("!", "").replace(">", "")
    if cleaned.isdigit():
        uid = int(cleaned)
        m = guild.get_member(uid)
        if m:
            return m
        try:
            return await guild.fetch_member(uid)
        except Exception:
            return None

    low = raw.strip().lower()
    for m in guild.members:
        if m.name.lower() == low or m.display_name.lower() == low:
            return m
    return None


# ==============================================================================
# Dynamic Image Renderers (No Embeds)
# ==============================================================================


async def render_battle_card(guild: discord.Guild, battle: dict) -> discord.File:
    is_duo = battle["mode"] == "duo"
    img = open_template("battle_duo" if is_duo else "battle_match", (1024, 1024))
    w, h = img.size
    draw = ImageDraw.Draw(img)

    font_name = load_font(max(22, int(w * 0.032)), bold=True)
    font_score = load_font(max(34, int(w * 0.055)), bold=True)

    team_a: List[int] = battle["team_a"]
    team_b: List[int] = battle["team_b"]

    if not is_duo:
        slots = [
            (team_a[0], int(w * 0.23), int(h * 0.45), int(w * 0.17)),
            (team_b[0], int(w * 0.77), int(h * 0.45), int(w * 0.17)),
        ]
    else:
        slots = [
            (team_a[0], int(w * 0.13), int(h * 0.46), int(w * 0.12)),
            (team_a[1] if len(team_a) > 1 else team_a[0], int(w * 0.30), int(h * 0.46), int(w * 0.12)),
            (team_b[0], int(w * 0.70), int(h * 0.46), int(w * 0.12)),
            (team_b[1] if len(team_b) > 1 else team_b[0], int(w * 0.87), int(h * 0.46), int(w * 0.12)),
        ]

    for uid, cx, cy, diam in slots:
        user = await resolve_member(guild, uid)
        raw_avatar = await fetch_avatar_bytes(user) if user else None
        if raw_avatar:
            circle = make_circle_avatar(raw_avatar, diam)
            img.paste(circle, (cx - diam // 2, cy - diam // 2), circle)
        name = (user.display_name if user else str(uid))[:14]
        draw_centered_text(draw, name, cx, cy + diam // 2 + 12, font_name)

    remaining = max(0, int(battle["ends_at"] - time.time()))
    mins, secs = divmod(remaining, 60)
    draw_centered_text(
        draw,
        f"{battle['score_a']}  |  {mins:02d}:{secs:02d}  |  {battle['score_b']}",
        w // 2,
        int(h * 0.79),
        font_score,
    )
    return image_to_discord_file(img, "battle_live.jpg")


async def render_winner_card(guild: discord.Guild, battle: dict, winner_team: str) -> discord.File:
    is_duo = battle["mode"] == "duo"
    img = open_template("battle_duo_winner" if is_duo else "battle_winner", (900, 1600))
    w, h = img.size
    draw = ImageDraw.Draw(img)

    winners = battle["team_a"] if winner_team == "A" else battle["team_b"]
    total_support = battle["score_a"] + battle["score_b"]

    font_name = load_font(max(30, int(w * 0.042)), bold=True)
    font_total = load_font(max(46, int(w * 0.062)), bold=True)

    if not is_duo:
        uid = winners[0]
        user = await resolve_member(guild, uid)
        raw_avatar = await fetch_avatar_bytes(user) if user else None
        diam = int(w * 0.25)
        cx, cy = w // 2, int(h * 0.41)
        if raw_avatar:
            circle = make_circle_avatar(raw_avatar, diam)
            img.paste(circle, (cx - diam // 2, cy - diam // 2), circle)
        name = (user.display_name if user else str(uid))[:18]
        draw_centered_text(draw, name, cx, int(h * 0.56), font_name)
    else:
        coords = [(int(w * 0.36), int(h * 0.41)), (int(w * 0.64), int(h * 0.41))]
        diam = int(w * 0.21)
        for idx, (cx, cy) in enumerate(coords):
            uid = winners[idx] if idx < len(winners) else winners[0]
            user = await resolve_member(guild, uid)
            raw_avatar = await fetch_avatar_bytes(user) if user else None
            if raw_avatar:
                circle = make_circle_avatar(raw_avatar, diam)
                img.paste(circle, (cx - diam // 2, cy - diam // 2), circle)
            name = (user.display_name if user else str(uid))[:14]
            draw_centered_text(draw, name, cx, int(h * 0.58), font_name)

    draw_centered_text(draw, f"{total_support:,}", w // 2, int(h * 0.75), font_total)
    return image_to_discord_file(img, "battle_winner.jpg")


async def render_leaderboard_card(guild: discord.Guild) -> discord.File:
    assert bot.db is not None
    img = open_template("leaderboard_panel", (900, 1800))
    w, h = img.size
    draw = ImageDraw.Draw(img)

    async with bot.db.acquire() as conn:
        top_wins = await conn.fetchrow("SELECT user_id, wins FROM users ORDER BY wins DESC LIMIT 1")
        top_recv = await conn.fetchrow("SELECT user_id, gifts_received FROM users ORDER BY gifts_received DESC LIMIT 1")
        top_sent = await conn.fetchrow("SELECT user_id, gifts_sent FROM users ORDER BY gifts_sent DESC LIMIT 1")
        top_rew = await conn.fetchrow("SELECT user_id, total_rewards FROM users ORDER BY total_rewards DESC LIMIT 1")
        top_week = await conn.fetchrow("SELECT user_id, weekly_score FROM users ORDER BY weekly_score DESC LIMIT 1")
        top_act = await conn.fetchrow("SELECT user_id, battles_played FROM users ORDER BY battles_played DESC LIMIT 1")

    rows_data = [
        (top_wins["user_id"] if top_wins else None, f"{top_wins['wins'] if top_wins else 0} فوز"),
        (top_recv["user_id"] if top_recv else None, f"{top_recv['gifts_received'] if top_recv else 0} هدية"),
        (top_sent["user_id"] if top_sent else None, f"{top_sent['gifts_sent'] if top_sent else 0} إرسال"),
        (top_rew["user_id"] if top_rew else None, f"{top_rew['total_rewards'] if top_rew else 0} عملة"),
        (top_week["user_id"] if top_week else None, f"{top_week['weekly_score'] if top_week else 0} أسبوعي"),
        (top_act["user_id"] if top_act else None, f"{top_act['battles_played'] if top_act else 0} مواجهة"),
    ]

    font_val = load_font(max(24, int(w * 0.032)), bold=True)
    diam = int(w * 0.11)
    cx = int(w * 0.84)
    start_y = int(h * 0.365)
    step_y = int(h * 0.105)

    for idx, (uid, label) in enumerate(rows_data):
        cy = start_y + idx * step_y
        if uid:
            user = await resolve_member(guild, uid)
            raw_avatar = await fetch_avatar_bytes(user) if user else None
            if raw_avatar:
                circle = make_circle_avatar(raw_avatar, diam)
                img.paste(circle, (cx - diam // 2, cy - diam // 2), circle)
            name = (user.display_name if user else str(uid))[:12]
            draw.text((int(w * 0.50), cy - 16), f"{name} • {label}", font=font_val, fill=(255, 240, 200, 255))

    return image_to_discord_file(img, "leaderboard.jpg")


# ==============================================================================
# Battle Engine & Persistence
# ==============================================================================


async def restore_active_battles(client: SudanshipBot) -> None:
    assert client.db is not None
    async with client.db.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM battles WHERE status = 'active'")
    now = time.time()
    restored = 0
    for r in rows:
        b = {
            "battle_id": r["battle_id"],
            "guild_id": r["guild_id"],
            "channel_id": r["channel_id"],
            "message_id": r["message_id"],
            "mode": r["mode"],
            "team_a": list(r["team_a"]),
            "team_b": list(r["team_b"]),
            "score_a": int(r["score_a"]),
            "score_b": int(r["score_b"]),
            "ends_at": float(r["ends_at"]),
        }
        if b["ends_at"] > now:
            client.active_battles[r["guild_id"]] = b
            restored += 1
        else:
            await finish_battle(r["guild_id"], forced=False)
    print(f"[SUDANSHIP] Restored {restored} active battle(s).")


async def start_battle(
    guild: discord.Guild,
    channel: discord.abc.Messageable,
    mode: str,
    team_a: List[int],
    team_b: List[int],
) -> dict:
    assert bot.db is not None
    battle_id = f"BTL-{int(time.time())}-{random.randint(100, 999)}"
    ends_at = time.time() + BATTLE_DURATION_SECONDS

    battle = {
        "battle_id": battle_id,
        "guild_id": guild.id,
        "channel_id": getattr(channel, "id", 0),
        "message_id": None,
        "mode": mode,
        "team_a": team_a,
        "team_b": team_b,
        "score_a": 0,
        "score_b": 0,
        "ends_at": ends_at,
    }

    async with bot.db.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO battles (battle_id, guild_id, channel_id, mode, team_a, team_b, ends_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
            battle_id,
            guild.id,
            battle["channel_id"],
            mode,
            team_a,
            team_b,
            ends_at,
        )
        for uid in set(team_a + team_b):
            await ensure_user(conn, uid)
            await conn.execute("UPDATE users SET battles_played = battles_played + 1 WHERE user_id = $1", uid)

    bot.active_battles[guild.id] = battle
    card = await render_battle_card(guild, battle)
    mentions_a = " ".join(f"<@{u}>" for u in team_a)
    mentions_b = " ".join(f"<@{u}>" for u in team_b)
    msg = await channel.send(
        content=f"⚔️ **بدأت المواجهة (`{battle_id}`)** | {mentions_a} **VS** {mentions_b} | المدة: 5 دقائق",
        file=card,
        view=ActiveBattleView(),
    )
    battle["message_id"] = msg.id
    async with bot.db.acquire() as conn:
        await conn.execute("UPDATE battles SET message_id = $1 WHERE battle_id = $2", msg.id, battle_id)

    cfg = await get_guild_config(guild.id)
    ann_id = cfg.get("announce_channel_id")
    if ann_id and ann_id != battle["channel_id"]:
        ann_ch = bot.get_channel(ann_id)
        if isinstance(ann_ch, discord.TextChannel):
            try:
                await ann_ch.send(f"📣 مواجهة جديدة في {guild.name}: {mentions_a} **VS** {mentions_b}")
            except Exception:
                pass
    return battle


async def finish_battle(guild_id: int, forced: bool = False) -> Optional[str]:
    assert bot.db is not None
    battle = bot.active_battles.pop(guild_id, None)
    if not battle:
        return None

    guild = bot.get_guild(guild_id)
    winner_team = "A" if battle["score_a"] >= battle["score_b"] else "B"
    winners = battle["team_a"] if winner_team == "A" else battle["team_b"]

    async with bot.db.acquire() as conn:
        await conn.execute(
            "UPDATE battles SET status = 'finished', score_a = $2, score_b = $3 WHERE battle_id = $1",
            battle["battle_id"],
            battle["score_a"],
            battle["score_b"],
        )
        for uid in winners:
            await ensure_user(conn, uid)
            await conn.execute("UPDATE users SET wins = wins + 1 WHERE user_id = $1", uid)

    if guild:
        ch = bot.get_channel(battle["channel_id"])
        if isinstance(ch, discord.TextChannel):
            card = await render_winner_card(guild, battle, winner_team)
            w_mentions = " ".join(f"<@{u}>" for u in winners)
            tag = " (إنهاء إداري)" if forced else ""
            await ch.send(
                content=f"🏆 **انتهت المواجهة{tag}!** الفائز: {w_mentions} | النتيجة: `{battle['score_a']}` - `{battle['score_b']}`",
                file=card,
            )
    return winner_team


# ==============================================================================
# Modals & Views (Buttons / Selects)
# ==============================================================================


class StartBattleModal(discord.ui.Modal, title="بدء مواجهة جديدة"):
    opponent_input = discord.ui.TextInput(
        label="المنافس (ID أو منشن أو اسم)",
        placeholder="مثال: 123456789012345678 أو @username",
        required=True,
    )
    mode_input = discord.ui.TextInput(
        label="النوع (solo أو duo)",
        placeholder="solo أو duo",
        default="solo",
        required=True,
    )
    partner_input = discord.ui.TextInput(
        label="شريكك في الثنائي (اختياري لـ duo)",
        placeholder="ID أو منشن شريكك",
        required=False,
    )
    opp_partner_input = discord.ui.TextInput(
        label="شريك المنافس في الثنائي (اختياري لـ duo)",
        placeholder="ID أو منشن شريك المنافس",
        required=False,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("❌ هذا الأمر يعمل داخل السيرفر فقط.", ephemeral=True)
            return

        if interaction.guild.id in bot.active_battles:
            await interaction.response.send_message("⚠️ توجد مواجهة نشطة حالياً في السيرفر.", ephemeral=True)
            return

        opp = await resolve_user_input(interaction.guild, self.opponent_input.value)
        if not opp or opp.bot or opp.id == interaction.user.id:
            await interaction.response.send_message("❌ لم يتم العثور على منافس صالح.", ephemeral=True)
            return

        mode = "duo" if self.mode_input.value.strip().lower() == "duo" else "solo"
        team_a = [interaction.user.id]
        team_b = [opp.id]

        if mode == "duo":
            p_a = await resolve_user_input(interaction.guild, self.partner_input.value) if self.partner_input.value else None
            p_b = await resolve_user_input(interaction.guild, self.opp_partner_input.value) if self.opp_partner_input.value else None
            if not p_a or not p_b:
                await interaction.response.send_message("❌ في مواجهة الثنائي يجب تحديد شريكك وشريك المنافس.", ephemeral=True)
                return
            team_a.append(p_a.id)
            team_b.append(p_b.id)

        await interaction.response.send_message("⏳ جاري تجهيز المواجهة...", ephemeral=True)
        await start_battle(interaction.guild, interaction.channel, mode, team_a, team_b)


class AdminChargeModal(discord.ui.Modal, title="شحن رصيد لعضو"):
    target_input = discord.ui.TextInput(label="العضو (ID أو منشن)", required=True)
    amount_input = discord.ui.TextInput(label="المبلغ (موجب للشحن، سالب للخصم)", required=True)
    reason_input = discord.ui.TextInput(label="السبب", default="شحن إداري", required=False)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        member = await resolve_user_input(interaction.guild, self.target_input.value)
        if not member:
            await interaction.response.send_message("❌ العضو غير موجود.", ephemeral=True)
            return
        try:
            amount = int(self.amount_input.value.strip())
        except ValueError:
            await interaction.response.send_message("❌ المبلغ يجب أن يكون رقماً صحيحاً.", ephemeral=True)
            return

        new_bal = await add_coins(
            target_id=member.id,
            amount=amount,
            entry_type="ADMIN_CHARGE",
            guild_id=interaction.guild.id,
            actor_id=interaction.user.id,
            details=self.reason_input.value or "شحن إداري",
            count_as_reward=amount > 0,
        )
        await interaction.response.send_message(
            f"✅ تم تنفيذ العملية لـ <@{member.id}> (`{amount:+}`). الرصيد الحالي: `{new_bal}`.",
            ephemeral=True,
        )


class AdminScoreModal(discord.ui.Modal, title="تعديل نقاط المواجهة النشطة"):
    team_input = discord.ui.TextInput(label="الفريق (A أو B)", default="A", required=True)
    points_input = discord.ui.TextInput(label="النقاط المضافة", required=True)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or interaction.guild.id not in bot.active_battles:
            await interaction.response.send_message("❌ لا توجد مواجهة نشطة حالياً.", ephemeral=True)
            return
        try:
            pts = int(self.points_input.value.strip())
        except ValueError:
            await interaction.response.send_message("❌ أدخل رقماً صحيحاً.", ephemeral=True)
            return

        battle = bot.active_battles[interaction.guild.id]
        if self.team_input.value.strip().upper() == "B":
            battle["score_b"] = max(0, battle["score_b"] + pts)
        else:
            battle["score_a"] = max(0, battle["score_a"] + pts)

        await interaction.response.send_message(
            f"✅ تم تحديث النتيجة: A=`{battle['score_a']}` | B=`{battle['score_b']}`",
            ephemeral=True,
        )


class BattlePanelView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="بدء مواجهة", style=discord.ButtonStyle.secondary, custom_id="sdn_start_battle")
    async def start_battle_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(StartBattleModal())

    @discord.ui.button(label="مواجهة عشوائية", style=discord.ButtonStyle.secondary, custom_id="sdn_random_battle")
    async def random_battle_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        if interaction.guild.id in bot.active_battles:
            await interaction.response.send_message("⚠️ توجد مواجهة نشطة حالياً في السيرفر.", ephemeral=True)
            return

        uid = interaction.user.id
        if uid in bot.matchmaking_queue_solo:
            await interaction.response.send_message("⏳ أنت بالفعل في قائمة الانتظار العشوائي.", ephemeral=True)
            return

        bot.matchmaking_queue_solo.append(uid)
        if len(bot.matchmaking_queue_solo) >= 2:
            p1 = bot.matchmaking_queue_solo.pop(0)
            p2 = bot.matchmaking_queue_solo.pop(0)
            if p1 == p2:
                bot.matchmaking_queue_solo.append(p1)
                await interaction.response.send_message("⏳ في انتظار منافس آخر...", ephemeral=True)
                return
            await interaction.response.send_message("🎲 تم إيجاد منافس! جاري بدء المواجهة...", ephemeral=True)
            await start_battle(interaction.guild, interaction.channel, "solo", [p1], [p2])
        else:
            await interaction.response.send_message("🎲 تم إدخالك في طابور المواجهة العشوائية. في انتظار منافس...", ephemeral=True)

    @discord.ui.button(label="المتجر", style=discord.ButtonStyle.secondary, custom_id="sdn_open_shop")
    async def open_shop_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        file = image_to_discord_file(open_template("shop_panel", (1400, 320)), "shop_panel.jpg")
        await interaction.response.send_message(file=file, view=ShopPanelView(), ephemeral=True)

    @discord.ui.button(label="الليدربورد", style=discord.ButtonStyle.secondary, custom_id="sdn_open_lb")
    async def open_lb_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        await interaction.response.defer(ephemeral=True)
        card = await render_leaderboard_card(interaction.guild)
        await interaction.followup.send(file=card, ephemeral=True)


class ActiveBattleView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="تحديث اللوحة", style=discord.ButtonStyle.secondary, custom_id="sdn_refresh_battle")
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild or interaction.guild.id not in bot.active_battles:
            await interaction.response.send_message("❌ لا توجد مواجهة نشطة.", ephemeral=True)
            return
        battle = bot.active_battles[interaction.guild.id]
        card = await render_battle_card(interaction.guild, battle)
        await interaction.response.edit_message(attachments=[card], view=self)

    @discord.ui.button(label="إرسال هدية", style=discord.ButtonStyle.secondary, custom_id="sdn_send_gift_btn")
    async def gift_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        file = image_to_discord_file(open_template("shop_panel", (1400, 320)), "shop_panel.jpg")
        await interaction.response.send_message(file=file, view=ShopPanelView(), ephemeral=True)


class ShopPanelView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        options = [
            discord.SelectOption(label=f"{emoji} {name} — {price} عملة", value=name)
            for name, emoji, price in GIFTS
        ]
        select = discord.ui.Select(placeholder="اختر هدية لإرسالها...", options=options, custom_id="sdn_gift_select")
        select.callback = self.on_gift_select
        self.add_item(select)

    async def on_gift_select(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            return
        selected_name = interaction.data["values"][0]
        gift = next((g for g in GIFTS if g[0] == selected_name), None)
        if not gift:
            return
        name, emoji, price = gift

        battle = bot.active_battles.get(interaction.guild.id)
        if not battle:
            await interaction.response.send_message("❌ لا توجد مواجهة نشطة لإرسال الهدية فيها.", ephemeral=True)
            return

        sender_id = interaction.user.id
        assert bot.db is not None
        async with bot.db.acquire() as conn:
            async with conn.transaction():
                await ensure_user(conn, sender_id)
                row = await conn.fetchrow("SELECT balance FROM users WHERE user_id = $1", sender_id)
                if not row or int(row["balance"]) < price:
                    await interaction.response.send_message(f"❌ رصيدك غير كافٍ ({price} عملة مطلوبة).", ephemeral=True)
                    return

                if sender_id in battle["team_a"]:
                    target_team = "B"
                    battle["score_b"] += price
                elif sender_id in battle["team_b"]:
                    target_team = "A"
                    battle["score_a"] += price
                else:
                    target_team = "A"
                    battle["score_a"] += price

                recipient_id = battle["team_a"][0] if target_team == "A" else battle["team_b"][0]
                await conn.execute("UPDATE users SET balance = balance - $2, gifts_sent = gifts_sent + 1 WHERE user_id = $1", sender_id, price)
                await conn.execute("UPDATE users SET gifts_received = gifts_received + 1 WHERE user_id = $1", recipient_id)
                await conn.execute(
                    "UPDATE battles SET score_a = $2, score_b = $3 WHERE battle_id = $1",
                    battle["battle_id"],
                    battle["score_a"],
                    battle["score_b"],
                )
                await conn.execute(
                    """
                    INSERT INTO ledger (guild_id, actor_id, target_id, entry_type, amount, details)
                    VALUES ($1, $2, $3, 'GIFT', $4, $5)
                    """,
                    interaction.guild.id,
                    sender_id,
                    recipient_id,
                    price,
                    f"{emoji} {name} في {battle['battle_id']}",
                )

        await send_tx_log(
            interaction.guild.id,
            f"🎁 <@{sender_id}> أرسل {emoji} **{name}** (`{price}`) لصالح الفريق **{target_team}** في `{battle['battle_id']}`",
            shop=True,
        )
        await interaction.response.send_message(
            f"✅ تم إرسال {emoji} **{name}** (`{price}` عملة) لصالح الفريق **{target_team}**!",
            ephemeral=True,
        )


class AdminPanelView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="شحن/خصم رصيد", style=discord.ButtonStyle.secondary, custom_id="sdn_adm_charge")
    async def charge_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ للأدمن فقط.", ephemeral=True)
            return
        await interaction.response.send_modal(AdminChargeModal())

    @discord.ui.button(label="تعديل نقاط المواجهة", style=discord.ButtonStyle.secondary, custom_id="sdn_adm_score")
    async def score_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ للأدمن فقط.", ephemeral=True)
            return
        await interaction.response.send_modal(AdminScoreModal())

    @discord.ui.button(label="إنهاء المواجهة", style=discord.ButtonStyle.secondary, custom_id="sdn_adm_end")
    async def end_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ للأدمن فقط.", ephemeral=True)
            return
        if not interaction.guild:
            return
        winner = await finish_battle(interaction.guild.id, forced=True)
        if winner:
            await interaction.response.send_message(f"✅ تم إنهاء المواجهة. الفائز: الفريق **{winner}**.", ephemeral=True)
        else:
            await interaction.response.send_message("❌ لا توجد مواجهة نشطة.", ephemeral=True)

    @discord.ui.button(label="تحديث الليدربورد", style=discord.ButtonStyle.secondary, custom_id="sdn_adm_lb")
    async def lb_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.user.guild_permissions.administrator or not interaction.guild:
            await interaction.response.send_message("❌ للأدمن فقط.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        card = await render_leaderboard_card(interaction.guild)
        await interaction.channel.send(file=card)
        await interaction.followup.send("✅ تم نشر الليدربورد.", ephemeral=True)


# ==============================================================================
# Background Loops (Battles & Voice Rewards)
# ==============================================================================


@tasks.loop(seconds=10)
async def battle_tick() -> None:
    now = time.time()
    expired = [gid for gid, b in bot.active_battles.items() if now >= b["ends_at"]]
    for gid in expired:
        try:
            await finish_battle(gid, forced=False)
        except Exception as e:
            print(f"[SUDANSHIP] Error finishing battle in guild {gid}: {e}")


@tasks.loop(minutes=1)
async def voice_reward_tick() -> None:
    now = time.time()
    for guild in bot.guilds:
        for vc in guild.voice_channels:
            for member in vc.members:
                if member.bot:
                    continue
                key = (guild.id, member.id)
                joined = bot.voice_join_times.setdefault(key, now)
                if now - joined >= VOICE_REWARD_INTERVAL_SECONDS:
                    bot.voice_join_times[key] = now
                    await add_coins(
                        target_id=member.id,
                        amount=VOICE_REWARD_COINS,
                        entry_type="VOICE_REWARD",
                        guild_id=guild.id,
                        details="مكافأة ساعة في الروم الصوتي",
                        count_as_reward=True,
                    )


# ==============================================================================
# Events & Commands (& prefix)
# ==============================================================================


@bot.event
async def on_ready() -> None:
    print(f"[SUDANSHIP] Ready as {bot.user}")
    for guild in bot.guilds:
        try:
            if not guild.chunked:
                await guild.chunk(cache=True)
        except Exception:
            pass


@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
    if member.bot:
        return
    key = (member.guild.id, member.id)
    if before.channel is None and after.channel is not None:
        bot.voice_join_times[key] = time.time()
    elif before.channel is not None and after.channel is None:
        bot.voice_join_times.pop(key, None)


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError) -> None:
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("❌ هذا الأمر مخصص للأدمن (`Administrator`) فقط.")
        return
    if isinstance(error, commands.CommandNotFound):
        return
    print(f"[SUDANSHIP] Command error: {error}")
    traceback.print_exc()


@bot.command(name="لوحه", aliases=["لوحة"])
@commands.has_permissions(administrator=True)
async def panel_cmd(ctx: commands.Context, *, kind: str = "مواجهة") -> None:
    if "تحكم" in kind:
        await ctx.send(content="🛡️ **لوحة تحكم الإدارة — SUDANSHIP**", view=AdminPanelView())
        return
    file = image_to_discord_file(open_template("battle_panel", (1400, 320)), "battle_panel.jpg")
    await ctx.send(file=file, view=BattlePanelView())


@bot.command(name="متجر")
async def shop_cmd(ctx: commands.Context) -> None:
    file = image_to_discord_file(open_template("shop_panel", (1400, 320)), "shop_panel.jpg")
    await ctx.send(file=file, view=ShopPanelView())


@bot.command(name="ليدبورد", aliases=["ليدربورد"])
async def leaderboard_cmd(ctx: commands.Context) -> None:
    assert ctx.guild is not None
    await set_guild_channel(ctx.guild.id, "leaderboard_channel_id", ctx.channel.id)
    card = await render_leaderboard_card(ctx.guild)
    await ctx.send(file=card)


@bot.command(name="محفظة", aliases=["محفظه", "رصيد"])
async def wallet_cmd(ctx: commands.Context, member: Optional[discord.Member] = None) -> None:
    target = member or ctx.author
    stats = await get_user_stats(target.id)
    await ctx.send(
        f"💼 **محفظة {target.display_name}**\n"
        f"• الرصيد: `{stats['balance']:,}` عملة\n"
        f"• الفوز: `{stats['wins']}` | المواجهات: `{stats['battles_played']}`\n"
        f"• الهدايا المستلمة: `{stats['gifts_received']}` | المرسلة: `{stats['gifts_sent']}`\n"
        f"• إجمالي المكافآت: `{stats['total_rewards']:,}`"
    )


@bot.command(name="شحن")
@commands.has_permissions(administrator=True)
async def charge_cmd(ctx: commands.Context, member: discord.Member, amount: int, *, reason: str = "شحن إداري") -> None:
    assert ctx.guild is not None
    new_bal = await add_coins(
        target_id=member.id,
        amount=amount,
        entry_type="ADMIN_CHARGE",
        guild_id=ctx.guild.id,
        actor_id=ctx.author.id,
        details=reason,
        count_as_reward=amount > 0,
    )
    await ctx.send(f"✅ تم شحن/تعديل رصيد {member.mention} بمقدار `{amount:+}`. الرصيد الحالي: `{new_bal:,}`.")


@bot.command(name="اعلن")
@commands.has_permissions(administrator=True)
async def set_announce_cmd(ctx: commands.Context, *, topic: str = "مواجهة") -> None:
    assert ctx.guild is not None
    await set_guild_channel(ctx.guild.id, "announce_channel_id", ctx.channel.id)
    await ctx.send(f"✅ تم اعتماد هذه القناة لإعلانات ({topic}).")


@bot.command(name="لوق")
@commands.has_permissions(administrator=True)
async def set_log_cmd(ctx: commands.Context, *, kind: str = "معاملات") -> None:
    assert ctx.guild is not None
    if "شراء" in kind:
        await set_guild_channel(ctx.guild.id, "shop_log_channel_id", ctx.channel.id)
        await ctx.send("✅ تم اعتماد هذه القناة للوق معاملات الشراء.")
    else:
        await set_guild_channel(ctx.guild.id, "tx_log_channel_id", ctx.channel.id)
        await ctx.send("✅ تم اعتماد هذه القناة للوق المعاملات.")


@bot.command(name="سجل")
async def ledger_cmd(ctx: commands.Context, limit: int = 10) -> None:
    assert bot.db is not None
    limit = max(1, min(limit, 20))
    async with bot.db.acquire() as conn:
        rows = await conn.fetch(
            "SELECT entry_type, amount, details, created_at FROM ledger WHERE target_id = $1 ORDER BY id DESC LIMIT $2",
            ctx.author.id,
            limit,
        )
    if not rows:
        await ctx.send("📜 لا توجد معاملات مسجلة.")
        return
    lines = [f"• `{r['entry_type']}` | `{r['amount']:+}` | {r['details']}" for r in rows]
    await ctx.send("📜 **آخر المعاملات:**\n" + "\n".join(lines))


# ==============================================================================
# Entrypoint
# ==============================================================================

if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("DISCORD_TOKEN environment variable is missing.")
    bot.run(token)
