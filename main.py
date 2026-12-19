import asyncio
import io
import json
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import asyncpg
import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont

load_dotenv()

IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def require_env(name: str) -> str:
    val = (os.getenv(name) or "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return val


def resolve_database_url() -> str:
    for key in ("DATABASE_URL", "DATABASE_PUBLIC_URL", "POSTGRES_URL"):
        val = (os.getenv(key) or "").strip()
        if val:
            return (
                val.replace("&channel_binding=require", "")
                .replace("?channel_binding=require&", "?")
                .replace("?channel_binding=require", "")
            )
    raise RuntimeError("Missing DATABASE_URL")


def safe_ident(name: str, label: str) -> str:
    if not IDENT_RE.match(name):
        raise RuntimeError(f"Unsafe SQL identifier for {label}: {name}")
    return name


DISCORD_TOKEN = require_env("DISCORD_TOKEN")
DATABASE_URL = resolve_database_url()
COMMAND_PREFIX = (os.getenv("COMMAND_PREFIX") or "&").strip() or "&"

# رابط صورة اللوحة من GitHub (اختياري - مثال: https://raw.githubusercontent.com/kuro99hh-boop/SDNSHIP-BATTLE/main/assets/panel.png)
PANEL_IMAGE_URL = (os.getenv("PANEL_IMAGE_URL") or "").strip()

WALLET_TABLE = safe_ident((os.getenv("WALLET_TABLE") or "users").strip(), "WALLET_TABLE")
WALLET_ID_COL = safe_ident((os.getenv("WALLET_ID_COLUMN") or "user_id").strip(), "WALLET_ID_COLUMN")
WALLET_BAL_COL = safe_ident((os.getenv("WALLET_BALANCE_COLUMN") or "balance").strip(), "WALLET_BALANCE_COLUMN")

DEFAULT_DURATION_SEC = max(30, int(os.getenv("BATTLE_DEFAULT_DURATION_SEC") or "300"))  # 5 دقائق افتراضياً
WINNER_SHARE = min(1.0, max(0.0, float(os.getenv("BATTLE_WINNER_SHARE") or "0.50")))
DRAW_POLICY_ENV = (os.getenv("BATTLE_DRAW_POLICY") or "NO_REWARD").strip().upper()
if DRAW_POLICY_ENV not in {"NO_REWARD", "REFUND_GIFTS", "SPLIT_POOL"}:
    DRAW_POLICY_ENV = "NO_REWARD"

THEME = {
    "brand": "SUDANSHIP",
    "dark": 0x111214,
    "crimson": 0x5A1E2A,
    "gold": 0xC9A24D,
    "draw": 0x6E5B4F,
}

SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS {WALLET_TABLE} (
    {WALLET_ID_COL} VARCHAR(32) PRIMARY KEY,
    {WALLET_BAL_COL} BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS user_inventory (
    user_id VARCHAR(32) NOT NULL,
    gift_id INT NOT NULL,
    quantity INT NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, gift_id)
);

CREATE TABLE IF NOT EXISTS battles (
    id BIGSERIAL PRIMARY KEY,
    mode VARCHAR(20) NOT NULL DEFAULT 'SOLO',
    challenger_ids JSONB NOT NULL,
    opponent_ids JSONB NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
    duration_sec INT NOT NULL DEFAULT 300,
    started_at TIMESTAMPTZ,
    ends_at TIMESTAMPTZ,
    winner_side VARCHAR(16),
    challenger_total BIGINT NOT NULL DEFAULT 0,
    opponent_total BIGINT NOT NULL DEFAULT 0,
    reward_distributed BOOLEAN NOT NULL DEFAULT FALSE,
    channel_id VARCHAR(32),
    message_id VARCHAR(32),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS gifts (
    id SERIAL PRIMARY KEY,
    name VARCHAR(64) NOT NULL,
    emoji VARCHAR(64) NOT NULL,
    price BIGINT NOT NULL,
    tier VARCHAR(24) NOT NULL DEFAULT 'STANDARD',
    is_active BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS gift_transactions (
    id BIGSERIAL PRIMARY KEY,
    idempotency_key VARCHAR(128) UNIQUE NOT NULL,
    battle_id BIGINT REFERENCES battles(id) ON DELETE SET NULL,
    sender_id VARCHAR(32) NOT NULL,
    recipient_id VARCHAR(32) NOT NULL,
    gift_id INT REFERENCES gifts(id) ON DELETE SET NULL,
    quantity INT NOT NULL DEFAULT 1,
    unit_price BIGINT NOT NULL,
    total_amount BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id BIGSERIAL PRIMARY KEY,
    idempotency_key VARCHAR(128) UNIQUE NOT NULL,
    user_id VARCHAR(32) NOT NULL,
    entry_type VARCHAR(32) NOT NULL,
    amount BIGINT NOT NULL,
    ref_type VARCHAR(32),
    ref_id VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS guild_channels (
    guild_id VARCHAR(32) PRIMARY KEY,
    announce_channel_id VARCHAR(32),
    tx_log_channel_id VARCHAR(32),
    shop_log_channel_id VARCHAR(32)
);

CREATE TABLE IF NOT EXISTS bot_settings (
    key VARCHAR(64) PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS queue_entries (
    user_id VARCHAR(32) PRIMARY KEY,
    guild_id VARCHAR(32) NOT NULL,
    channel_id VARCHAR(32) NOT NULL,
    joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO gifts (name, emoji, price, tier, is_active)
SELECT v.name, v.emoji, v.price, v.tier, TRUE
FROM (
    VALUES
        ('وردة', '🌹', 10, 'STANDARD'),
        ('قلب', '❤️', 25, 'STANDARD'),
        ('شوكولاتة', '🍫', 50, 'STANDARD'),
        ('نجمة', '⭐', 75, 'STANDARD'),
        ('ألماسة', '💎', 100, 'STANDARD'),
        ('دبدوب', '🧸', 150, 'RARE'),
        ('كعكة', '🎂', 250, 'RARE'),
        ('تاج', '👑', 500, 'RARE'),
        ('كأس', '🏆', 750, 'RARE'),
        ('صاروخ', '🚀', 1000, 'EXCLUSIVE'),
        ('خاتم ملكي', '💍', 2500, 'EXCLUSIVE'),
        ('أسطورة', '🔱', 5000, 'EXCLUSIVE'),
        ('مجرة', '🌌', 10000, 'EXCLUSIVE')
) AS v(name, emoji, price, tier)
WHERE NOT EXISTS (SELECT 1 FROM gifts);
"""

pool: Optional[asyncpg.Pool] = None
battle_tasks: Dict[int, asyncio.Task] = {}
queue_lock = asyncio.Lock()
last_edit: Dict[int, float] = {}
voice_seconds_tracker: Dict[Tuple[int, int], float] = {}


def is_admin_member(user: Any) -> bool:
    return isinstance(user, discord.Member) and user.guild_permissions.administrator


async def get_setting(key: str, default: str) -> str:
    assert pool is not None
    row = await pool.fetchrow("SELECT value FROM bot_settings WHERE key = $1", key)
    return row["value"] if row else default


async def set_setting(key: str, value: str) -> None:
    assert pool is not None
    await pool.execute(
        """
        INSERT INTO bot_settings (key, value, updated_at)
        VALUES ($1, $2, NOW())
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
        """,
        key,
        str(value),
    )


async def get_guild_channels(guild_id: int) -> Dict[str, Optional[int]]:
    assert pool is not None
    row = await pool.fetchrow("SELECT * FROM guild_channels WHERE guild_id = $1", str(guild_id))
    if not row:
        return {"announce": None, "tx_log": None, "shop_log": None}
    return {
        "announce": int(row["announce_channel_id"]) if row["announce_channel_id"] else None,
        "tx_log": int(row["tx_log_channel_id"]) if row["tx_log_channel_id"] else None,
        "shop_log": int(row["shop_log_channel_id"]) if row["shop_log_channel_id"] else None,
    }


async def send_log_embed(bot_client: "SudanshipBot", guild_id: int, kind: str, embed: discord.Embed) -> None:
    cfg = await get_guild_channels(guild_id)
    ch_id = cfg.get(kind)
    if not ch_id:
        return
    ch = bot_client.get_channel(ch_id)
    if isinstance(ch, discord.TextChannel):
        try:
            await ch.send(embed=embed)
        except Exception:
            pass


async def ensure_wallet(conn: asyncpg.Connection, user_id: str) -> int:
    await conn.execute(
        f"INSERT INTO {WALLET_TABLE} ({WALLET_ID_COL}, {WALLET_BAL_COL}) VALUES ($1, 0) ON CONFLICT DO NOTHING",
        user_id,
    )
    bal = await conn.fetchval(f"SELECT {WALLET_BAL_COL} FROM {WALLET_TABLE} WHERE {WALLET_ID_COL} = $1", user_id)
    return int(bal or 0)


async def adjust_wallet(
    conn: asyncpg.Connection,
    key: str,
    user_id: str,
    delta: int,
    entry_type: str,
    ref_type: str,
    ref_id: str,
) -> Tuple[bool, int]:
    ins = await conn.fetchrow(
        """
        INSERT INTO ledger_entries (idempotency_key, user_id, entry_type, amount, ref_type, ref_id)
        VALUES ($1, $2, $3, $4, $5, $6)
        ON CONFLICT (idempotency_key) DO NOTHING
        RETURNING id
        """,
        key,
        user_id,
        entry_type,
        delta,
        ref_type,
        ref_id,
    )
    if not ins:
        return False, await ensure_wallet(conn, user_id)

    await ensure_wallet(conn, user_id)
    if delta < 0:
        need = abs(delta)
        upd = await conn.fetchrow(
            f"""
            UPDATE {WALLET_TABLE}
            SET {WALLET_BAL_COL} = {WALLET_BAL_COL} - $1
            WHERE {WALLET_ID_COL} = $2 AND {WALLET_BAL_COL} >= $1
            RETURNING {WALLET_BAL_COL} AS bal
            """,
            need,
            user_id,
        )
        if not upd:
            raise ValueError("INSUFFICIENT_BALANCE")
        return True, int(upd["bal"])
    else:
        upd = await conn.fetchrow(
            f"""
            UPDATE {WALLET_TABLE}
            SET {WALLET_BAL_COL} = {WALLET_BAL_COL} + $1
            WHERE {WALLET_ID_COL} = $2
            RETURNING {WALLET_BAL_COL} AS bal
            """,
            delta,
            user_id,
        )
        return True, int(upd["bal"])


async def fetch_avatar_bytes(session: aiohttp.ClientSession, url: str) -> Optional[bytes]:
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
            if resp.status == 200:
                return await resp.read()
    except Exception:
        return None
    return None


def make_circle_avatar(raw: Optional[bytes], size: int = 150) -> Image.Image:
    if raw:
        try:
            img = Image.open(io.BytesIO(raw)).convert("RGBA").resize((size, size))
        except Exception:
            img = Image.new("RGBA", (size, size), (45, 45, 50, 255))
    else:
        img = Image.new("RGBA", (size, size), (45, 45, 50, 255))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out


async def render_battle_card(
    session: aiohttp.ClientSession,
    title: str,
    left_users: List[discord.User],
    right_users: List[discord.User],
    footer_text: str,
    accent: Tuple[int, int, int] = (201, 162, 77),
) -> discord.File:
    w, h = 1000, 380
    img = Image.new("RGBA", (w, h), (18, 17, 19, 255))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((16, 16, w - 16, h - 16), radius=24, outline=accent, width=3, fill=(28, 22, 24, 255))

    font = ImageFont.load_default()
    draw.text((40, 34), title, fill=(243, 236, 224, 255), font=font)
    draw.text((w // 2 - 18, h // 2 - 12), "VS", fill=accent, font=font)

    async def paste_side(users: List[discord.User], start_x: int) -> None:
        x = start_x
        for u in users[:2]:
            raw = await fetch_avatar_bytes(session, u.display_avatar.replace(size=256).url)
            av = make_circle_avatar(raw, 130)
            img.paste(av, (x, 115), av)
            draw.text((x, 255), u.display_name[:16], fill=(243, 236, 224, 255), font=font)
            x += 150

    await paste_side(left_users, 70)
    await paste_side(right_users, 570)
    draw.text((40, h - 48), footer_text, fill=(210, 200, 185, 255), font=font)

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    buf.seek(0)
    return discord.File(buf, filename="battle.png")


async def safe_dm_or_ephemeral(interaction: discord.Interaction, user: discord.User, embed: discord.Embed, view: Optional[discord.ui.View] = None, fallback_text: str = "") -> None:
    try:
        await user.send(embed=embed, view=view)
        if not interaction.response.is_done():
            await interaction.response.send_message("✅ تم الإرسال في الخاص.", ephemeral=True)
    except discord.Forbidden:
        msg = fallback_text or "تعذر إرسال رسالة خاصة لأن الخاص مقفول."
        if not interaction.response.is_done():
            await interaction.response.send_message(msg, embed=embed, view=view, ephemeral=True)
        else:
            await interaction.followup.send(msg, embed=embed, view=view, ephemeral=True)


async def is_user_in_active_battle(user_id: int) -> bool:
    assert pool is not None
    row = await pool.fetchrow(
        """
        SELECT id FROM battles
        WHERE status IN ('PENDING', 'ACTIVE')
          AND (challenger_ids::text LIKE $1 OR opponent_ids::text LIKE $1)
        LIMIT 1
        """,
        f'%"{user_id}"%',
    )
    return row is not None


async def has_any_active_battle() -> bool:
    assert pool is not None
    row = await pool.fetchrow("SELECT id FROM battles WHERE status = 'ACTIVE' LIMIT 1")
    return row is not None


class SudanshipBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.voice_states = True
        super().__init__(command_prefix=COMMAND_PREFIX, intents=intents, help_command=None)
        self.http_session: Optional[aiohttp.ClientSession] = None

    async def setup_hook(self) -> None:
        global pool
        self.http_session = aiohttp.ClientSession()
        pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=10)
        async with pool.acquire() as conn:
            await conn.execute(SCHEMA_SQL)
        self.voice_reward_loop.start()

    async def close(self) -> None:
        self.voice_reward_loop.cancel()
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        await super().close()

    async def on_ready(self) -> None:
        assert pool is not None
        active = await pool.fetch("SELECT * FROM battles WHERE status = 'ACTIVE' ORDER BY id ASC")
        for b in active:
            self.schedule_battle(dict(b))
        print(f"[{THEME['brand']}] Ready as {self.user} | Restored {len(active)} active battle(s).")

    @tasks.loop(seconds=60)
    async def voice_reward_loop(self) -> None:
        assert pool is not None
        now = time.monotonic()
        active_keys = set()
        for guild in self.guilds:
            for vc in guild.voice_channels:
                for member in vc.members:
                    if member.bot:
                        continue
                    key = (guild.id, member.id)
                    active_keys.add(key)
                    if key not in voice_seconds_tracker:
                        voice_seconds_tracker[key] = now
                    elif now - voice_seconds_tracker[key] >= 3600:
                        voice_seconds_tracker[key] = now
                        async with pool.acquire() as conn:
                            async with conn.transaction():
                                applied, bal = await adjust_wallet(
                                    conn,
                                    f"vc:{guild.id}:{member.id}:{int(time.time()//3600)}",
                                    str(member.id),
                                    10,
                                    "VOICE_REWARD",
                                    "VOICE",
                                    str(vc.id),
                                )
                        if applied:
                            emb = discord.Embed(
                                title="🎙️ مكافأة الفويس",
                                description=f"تم إعطاء {member.mention} **10 عملات** لإتمامه ساعة في الفويس (الرصيد: **{bal:,}**).",
                                color=THEME["gold"],
                            )
                            await send_log_embed(self, guild.id, "tx_log", emb)
        for k in list(voice_seconds_tracker.keys()):
            if k not in active_keys:
                voice_seconds_tracker.pop(k, None)

    def schedule_battle(self, battle: Dict[str, Any]) -> None:
        bid = int(battle["id"])
        old = battle_tasks.get(bid)
        if old and not old.done():
            old.cancel()
        ends_at = battle.get("ends_at")
        delay = 0.0 if not ends_at else max(0.0, (ends_at - datetime.now(timezone.utc)).total_seconds())

        async def _runner() -> None:
            try:
                await asyncio.sleep(delay)
                await self.finish_battle(bid)
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                print(f"[Battle #{bid} Error] {exc}")

        battle_tasks[bid] = asyncio.create_task(_runner())

    async def finish_battle(self, battle_id: int) -> Optional[Dict[str, Any]]:
        assert pool is not None
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("SELECT * FROM battles WHERE id = $1 FOR UPDATE", battle_id)
                if not row:
                    return None
                if row["status"] in {"FINISHED", "DRAW", "CANCELLED"}:
                    return dict(row)

                c_ids: List[str] = json.loads(row["challenger_ids"])
                o_ids: List[str] = json.loads(row["opponent_ids"])
                c_total = int(row["challenger_total"] or 0)
                o_total = int(row["opponent_total"] or 0)
                share = min(1.0, max(0.0, float(await get_setting("winner_share", str(WINNER_SHARE)))))
                policy = await get_setting("draw_policy", DRAW_POLICY_ENV)

                top_supporter = await conn.fetchrow(
                    """
                    SELECT sender_id, SUM(total_amount) AS total
                    FROM gift_transactions WHERE battle_id = $1
                    GROUP BY sender_id ORDER BY total DESC LIMIT 1
                    """,
                    battle_id,
                )

                if c_total == o_total:
                    if policy == "REFUND_GIFTS":
                        txs = await conn.fetch(
                            "SELECT id, sender_id, total_amount FROM gift_transactions WHERE battle_id = $1",
                            battle_id,
                        )
                        for tx in txs:
                            await adjust_wallet(
                                conn,
                                f"draw_refund:{battle_id}:{tx['id']}",
                                tx["sender_id"],
                                int(tx["total_amount"]),
                                "REFUND",
                                "BATTLE",
                                str(battle_id),
                            )
                    elif policy == "SPLIT_POOL" and c_total > 0:
                        each = int((c_total * share) / max(1, len(c_ids) + len(o_ids)))
                        for uid in c_ids + o_ids:
                            await adjust_wallet(conn, f"draw_split:{battle_id}:{uid}", uid, each, "BATTLE_REWARD", "BATTLE", str(battle_id))

                    await conn.execute(
                        "UPDATE battles SET status = 'DRAW', winner_side = 'DRAW', reward_distributed = TRUE WHERE id = $1",
                        battle_id,
                    )
                    result_msg = f"🤝 تعادل ({' '.join(f'<@{u}>' for u in c_ids + o_ids)})"
                else:
                    win_side = "CHALLENGERS" if c_total > o_total else "OPPONENTS"
                    winners = c_ids if win_side == "CHALLENGERS" else o_ids
                    win_total = max(c_total, o_total)
                    reward = int(win_total * share)
                    if reward > 0 and not row["reward_distributed"]:
                        per_winner = max(1, reward // len(winners))
                        for uid in winners:
                            applied, bal = await adjust_wallet(
                                conn, f"reward:{battle_id}:{uid}", uid, per_winner, "BATTLE_REWARD", "BATTLE", str(battle_id)
                            )
                            if applied and row["channel_id"]:
                                ch = self.get_channel(int(row["channel_id"]))
                                if isinstance(ch, discord.TextChannel):
                                    await send_log_embed(
                                        self,
                                        ch.guild.id,
                                        "tx_log",
                                        discord.Embed(
                                            title="🏆 مكافأة مواجهة",
                                            description=f"تم صرف **{per_winner:,}** لـ <@{uid}> من المواجهة #{battle_id} (الرصيد: **{bal:,}**).",
                                            color=THEME["gold"],
                                        ),
                                    )
                    await conn.execute(
                        "UPDATE battles SET status = 'FINISHED', winner_side = $2, reward_distributed = TRUE WHERE id = $1",
                        battle_id,
                        win_side,
                    )
                    mentions = " ".join(f"<@{u}>" for u in winners)
                    result_msg = f"🏆 الفائز ({mentions})🏆"

                fresh = dict(await conn.fetchrow("SELECT * FROM battles WHERE id = $1", battle_id))

        task = battle_tasks.pop(battle_id, None)
        if task and not task.done():
            task.cancel()

        if row["channel_id"] and self.http_session:
            ch = self.get_channel(int(row["channel_id"]))
            if isinstance(ch, discord.TextChannel):
                left_users = [await self.fetch_user(int(u)) for u in c_ids]
                right_users = [await self.fetch_user(int(u)) for u in o_ids]
                top_txt = (
                    f"أعلى داعم: { (await self.fetch_user(int(top_supporter['sender_id']))).display_name } | الدعم {int(top_supporter['total']):,}"
                    if top_supporter
                    else "لا يوجد دعم"
                )
                card = await render_battle_card(
                    self.http_session,
                    f"نتيجة المواجهة #{battle_id}",
                    left_users,
                    right_users,
                    top_txt,
                )
                emb = discord.Embed(
                    title=f"🏁 نهاية المواجهة #{battle_id}",
                    description=f"{result_msg}\nالدعم: **{c_total:,}** مقابل **{o_total:,}**",
                    color=THEME["gold"] if fresh["status"] == "FINISHED" else THEME["draw"],
                )
                await ch.send(content=result_msg, embed=emb, file=card)
                if row["message_id"]:
                    try:
                        old_msg = await ch.fetch_message(int(row["message_id"]))
                        await old_msg.edit(view=BattleEndedView())
                    except Exception:
                        pass
        return fresh


class BattleEndedView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        btn = discord.ui.Button(label="انتهت الجولة", style=discord.ButtonStyle.secondary, disabled=True)
        self.add_item(btn)


class ConfirmBattleDMView(discord.ui.View):
    def __init__(self, bot_client: SudanshipBot, battle_id: int, guild_id: int, announce_ch_id: Optional[int]) -> None:
        super().__init__(timeout=None)
        self.bot_client = bot_client
        self.battle_id = battle_id
        self.guild_id = guild_id
        self.announce_ch_id = announce_ch_id

    @discord.ui.button(label="تأكيد", style=discord.ButtonStyle.secondary)
    async def confirm_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("SELECT * FROM battles WHERE id = $1 FOR UPDATE", self.battle_id)
                if not row or row["status"] != "PENDING":
                    await interaction.response.send_message("هذه المواجهة غير متاحة.", ephemeral=True)
                    return
                opp_ids: List[str] = json.loads(row["opponent_ids"])
                if str(interaction.user.id) not in opp_ids:
                    await interaction.response.send_message("لست من الطرف المدعو.", ephemeral=True)
                    return
                dur = int(await get_setting("battle_duration_sec", str(DEFAULT_DURATION_SEC)))
                now = datetime.now(timezone.utc)
                ends_at = now + timedelta(seconds=dur)

                guild = self.bot_client.get_guild(self.guild_id)
                cfg = await get_guild_channels(self.guild_id)
                ch_id = self.announce_ch_id or cfg.get("announce") or interaction.channel_id
                ch = self.bot_client.get_channel(int(ch_id)) if ch_id else None
                if not isinstance(ch, discord.TextChannel):
                    await interaction.response.send_message("لم يتم تحديد شات &اعلن مواجهة.", ephemeral=True)
                    return

                c_ids: List[str] = json.loads(row["challenger_ids"])
                role_mention = ""
                if guild:
                    r = discord.utils.get(guild.roles, name="BATTLE")
                    if r:
                        role_mention = r.mention

                c_mentions = " ".join(f"<@{u}>" for u in c_ids)
                o_mentions = " ".join(f"<@{u}>" for u in opp_ids)
                if row["mode"] == "DUO":
                    header = f"مواجهة ثنائي {c_mentions} VS {o_mentions} الان 🔥"
                else:
                    header = f"مواجهة بين {c_mentions} VS {o_mentions} نشوف منو الفائز 🔥"

                left_users = [await self.bot_client.fetch_user(int(u)) for u in c_ids]
                right_users = [await self.bot_client.fetch_user(int(u)) for u in opp_ids]
                card = None
                if self.bot_client.http_session:
                    card = await render_battle_card(
                        self.bot_client.http_session,
                        f"SUDANSHIP | مواجهة #{self.battle_id}",
                        left_users,
                        right_users,
                        f"المدة: {dur // 60} دقيقة",
                    )

                msg = await ch.send(
                    content=f"{header}\n{role_mention}".strip(),
                    file=card,
                    view=GiftBattleView(self.bot_client, self.battle_id),
                )
                await conn.execute(
                    """
                    UPDATE battles
                    SET status = 'ACTIVE', duration_sec = $2, started_at = $3, ends_at = $4, channel_id = $5, message_id = $6
                    WHERE id = $1
                    """,
                    self.battle_id, dur, now, ends_at, str(ch.id), str(msg.id),
                )
                updated = dict(await conn.fetchrow("SELECT * FROM battles WHERE id = $1", self.battle_id))

        self.bot_client.schedule_battle(updated)
        await interaction.response.edit_message(content="✅ تم تأكيد المواجهة وبدأت الجولة!", view=None)

    @discord.ui.button(label="رفض", style=discord.ButtonStyle.secondary)
    async def decline_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        row = await pool.fetchrow(
            "UPDATE battles SET status = 'CANCELLED' WHERE id = $1 AND status = 'PENDING' RETURNING *",
            self.battle_id,
        )
        if not row:
            await interaction.response.send_message("تم التعامل مع المواجهة مسبقاً.", ephemeral=True)
            return
        c_ids: List[str] = json.loads(row["challenger_ids"])
        for uid in c_ids:
            try:
                u = await self.bot_client.fetch_user(int(uid))
                await u.send(f"العضو {interaction.user.mention} رفض مواجهتك.")
            except Exception:
                pass
        await interaction.response.edit_message(content="تم رفض المواجهة.", view=None)


class GiftBattleView(discord.ui.View):
    def __init__(self, bot_client: SudanshipBot, battle_id: int) -> None:
        super().__init__(timeout=None)
        self.bot_client = bot_client
        self.battle_id = battle_id

    @discord.ui.button(label="إرسال هدية", emoji="🎁", style=discord.ButtonStyle.secondary)
    async def send_gift(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        battle = await pool.fetchrow("SELECT * FROM battles WHERE id = $1", self.battle_id)
        if not battle or battle["status"] != "ACTIVE":
            await interaction.response.send_message("انتهت الجولة ولا يمكن إرسال هدايا.", ephemeral=True)
            return
        participants = set(json.loads(battle["challenger_ids"]) + json.loads(battle["opponent_ids"]))
        if str(interaction.user.id) in participants:
            await interaction.response.send_message("ممنوع على اللاعبين إرسال هدايا لأنفسهم أو داخل مواجهتهم.", ephemeral=True)
            return

        inv = await pool.fetch(
            """
            SELECT g.id, g.name, g.emoji, g.price, inv.quantity
            FROM user_inventory inv
            JOIN gifts g ON g.id = inv.gift_id
            WHERE inv.user_id = $1 AND inv.quantity > 0 AND g.is_active = TRUE
            ORDER BY g.price ASC LIMIT 25
            """,
            str(interaction.user.id),
        )
        if not inv:
            await interaction.response.send_message("عذراً ليس لديك هدايا", ephemeral=True)
            return

        opts = [
            discord.SelectOption(label=f"{r['name']} ({r['quantity']}x)", emoji=r["emoji"], value=str(r["id"]))
            for r in inv
        ]
        sel_gift = discord.ui.Select(placeholder="اختر هدية من حقيبتك", options=opts)
        targets = [discord.SelectOption(label=f"دعم {uid}", value=uid) for uid in participants]
        sel_target = discord.ui.Select(placeholder="اختر المتنافس", options=targets[:25])

        state: Dict[str, Any] = {}

        async def _gift_cb(inter: discord.Interaction) -> None:
            state["gift_id"] = int(sel_gift.values[0])
            await inter.response.defer()

        async def _target_cb(inter: discord.Interaction) -> None:
            state["recipient_id"] = sel_target.values[0]
            if "gift_id" not in state:
                await inter.response.send_message("اختر الهدية أولاً.", ephemeral=True)
                return
            async with pool.acquire() as conn:
                async with conn.transaction():
                    b = await conn.fetchrow("SELECT * FROM battles WHERE id = $1 FOR UPDATE", self.battle_id)
                    if not b or b["status"] != "ACTIVE":
                        await inter.response.send_message("انتهت الجولة.", ephemeral=True)
                        return
                    dec = await conn.fetchrow(
                        """
                        UPDATE user_inventory SET quantity = quantity - 1
                        WHERE user_id = $1 AND gift_id = $2 AND quantity > 0
                        RETURNING quantity
                        """,
                        str(inter.user.id),
                        state["gift_id"],
                    )
                    if not dec:
                        await inter.response.send_message("عذراً ليس لديك هدايا", ephemeral=True)
                        return
                    g = await conn.fetchrow("SELECT * FROM gifts WHERE id = $1", state["gift_id"])
                    price = int(g["price"])
                    key = f"bgift:{self.battle_id}:{uuid.uuid4()}"
                    await conn.execute(
                        """
                        INSERT INTO gift_transactions (idempotency_key, battle_id, sender_id, recipient_id, gift_id, quantity, unit_price, total_amount)
                        VALUES ($1,$2,$3,$4,$5,1,$6,$7)
                        """,
                        key, self.battle_id, str(inter.user.id), state["recipient_id"], g["id"], price, price,
                    )
                    is_c = state["recipient_id"] in json.loads(b["challenger_ids"])
                    await conn.execute(
                        """
                        UPDATE battles
                        SET challenger_total = challenger_total + $2, opponent_total = opponent_total + $3
                        WHERE id = $1
                        """,
                        self.battle_id, price if is_c else 0, 0 if is_c else price,
                    )
            await inter.response.send_message(f"✅ تم إرسال {g['emoji']} **{g['name']}**!", ephemeral=True)

        sel_gift.callback = _gift_cb
        sel_target.callback = _target_cb
        v = discord.ui.View(timeout=120)
        v.add_item(sel_gift)
        v.add_item(sel_target)
        await interaction.response.send_message("اختر الهدية ثم المتنافس:", view=v, ephemeral=True)


class BattlePanelView(discord.ui.View):
    def __init__(self, bot_client: SudanshipBot) -> None:
        super().__init__(timeout=None)
        self.bot_client = bot_client

    @discord.ui.button(label="محفظة", style=discord.ButtonStyle.secondary, row=0)
    async def wallet_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        uid = str(interaction.user.id)
        async with pool.acquire() as conn:
            bal = await ensure_wallet(conn, uid)
            inv = await conn.fetch(
                """
                SELECT g.emoji, g.price, inv.quantity
                FROM user_inventory inv JOIN gifts g ON g.id = inv.gift_id
                WHERE inv.user_id = $1 AND inv.quantity > 0 ORDER BY g.price ASC
                """,
                uid,
            )
        gifts_txt = "\n".join(f"{r['emoji']} | {int(r['price']):,} عملة (x{r['quantity']})" for r in inv) or "لا توجد هدايا."
        emb = discord.Embed(title=interaction.user.display_name, color=THEME["dark"])
        emb.set_thumbnail(url=interaction.user.display_avatar.url)
        emb.add_field(name="عملاتك", value=f"**{bal:,} عملات**", inline=False)
        emb.add_field(name="الهدايا", value=gifts_txt, inline=False)
        await safe_dm_or_ephemeral(interaction, interaction.user, emb, fallback_text="تعذر إرسال الخاص، هذا عرض خاص لك:")

    @discord.ui.button(label="بدء مواجهة", style=discord.ButtonStyle.secondary, row=0)
    async def start_battle_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        if await has_any_active_battle():
            await interaction.response.send_message("عذراً هناك جولة الان انتظر 5 دقائق", ephemeral=True)
            return
        if await is_user_in_active_battle(interaction.user.id):
            await interaction.response.send_message("عذرا انت تلعب جوله", ephemeral=True)
            return
        sel = discord.ui.UserSelect(placeholder="اختر العضو لمواجهته", min_values=1, max_values=1)

        async def _on_pick(inter: discord.Interaction) -> None:
            target = sel.values[0]
            if target.bot or target.id == inter.user.id:
                await inter.response.send_message("اختيار غير صالح.", ephemeral=True)
                return
            if await is_user_in_active_battle(target.id):
                await inter.response.send_message("هذا العضو في جولة حالياً.", ephemeral=True)
                return
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    INSERT INTO battles (mode, challenger_ids, opponent_ids, status, duration_sec)
                    VALUES ('SOLO', $1::jsonb, $2::jsonb, 'PENDING', $3) RETURNING *
                    """,
                    json.dumps([str(inter.user.id)]),
                    json.dumps([str(target.id)]),
                    int(await get_setting("battle_duration_sec", str(DEFAULT_DURATION_SEC))),
                )
            cfg = await get_guild_channels(inter.guild_id)
            emb = discord.Embed(
                title="دعوة مواجهة BATTLE",
                description=f"**{inter.user.display_name}** يدعوك لمواجهة BATTLE الان!",
                color=THEME["crimson"],
            )
            emb.set_thumbnail(url=inter.user.display_avatar.url)
            view = ConfirmBattleDMView(self.bot_client, int(row["id"]), inter.guild_id, cfg.get("announce"))
            try:
                await target.send(embed=emb, view=view)
                await inter.response.send_message("✅ تم إرسال الدعوة للعضو في الخاص.", ephemeral=True)
            except discord.Forbidden:
                await inter.response.send_message(f"{target.mention} {inter.user.mention}", embed=emb, view=view, ephemeral=True)

        sel.callback = _on_pick
        v = discord.ui.View(timeout=60)
        v.add_item(sel)
        await interaction.response.send_message("حدد العضو:", view=v, ephemeral=True)

    @discord.ui.button(label="مواجهة عشوائي", style=discord.ButtonStyle.secondary, row=0)
    async def random_battle_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        if await has_any_active_battle():
            await interaction.response.send_message("عذراً هناك جولة الان انتظر 5 دقائق", ephemeral=True)
            return
        if await is_user_in_active_battle(interaction.user.id):
            await interaction.response.send_message("عذرا انت تلعب جوله", ephemeral=True)
            return
        async with queue_lock:
            async with pool.acquire() as conn:
                waiting = await conn.fetchrow(
                    "SELECT * FROM queue_entries WHERE guild_id = $1 AND user_id != $2 ORDER BY joined_at ASC LIMIT 1",
                    str(interaction.guild_id),
                    str(interaction.user.id),
                )
                if not waiting:
                    await conn.execute(
                        """
                        INSERT INTO queue_entries (user_id, guild_id, channel_id)
                        VALUES ($1,$2,$3) ON CONFLICT (user_id) DO UPDATE SET joined_at = NOW()
                        """,
                        str(interaction.user.id), str(interaction.guild_id), str(interaction.channel_id),
                    )
                    await interaction.response.send_message("انتظر عضو وسوف نعلن", ephemeral=True)
                    return
                await conn.execute("DELETE FROM queue_entries WHERE user_id = $1", waiting["user_id"])
                dur = int(await get_setting("battle_duration_sec", str(DEFAULT_DURATION_SEC)))
                now = datetime.now(timezone.utc)
                ends_at = now + timedelta(seconds=dur)
                cfg = await get_guild_channels(interaction.guild_id)
                ch_id = cfg.get("announce") or interaction.channel_id
                ch = self.bot_client.get_channel(int(ch_id))
                if not isinstance(ch, discord.TextChannel):
                    await interaction.response.send_message("لم يتم تحديد &اعلن مواجهة.", ephemeral=True)
                    return
                u1 = await self.bot_client.fetch_user(int(waiting["user_id"]))
                u2 = interaction.user
                card = None
                if self.bot_client.http_session:
                    card = await render_battle_card(self.bot_client.http_session, "مواجهة عشوائية", [u1], [u2], f"المدة: {dur//60} دقيقة")
                msg = await ch.send(
                    content=f"مواجهة بين {u1.mention} VS {u2.mention} نشوف منو الفائز 🔥",
                    file=card,
                )
                row = await conn.fetchrow(
                    """
                    INSERT INTO battles (mode, challenger_ids, opponent_ids, status, duration_sec, started_at, ends_at, channel_id, message_id)
                    VALUES ('RANDOM', $1::jsonb, $2::jsonb, 'ACTIVE', $3, $4, $5, $6, $7) RETURNING *
                    """,
                    json.dumps([str(u1.id)]), json.dumps([str(u2.id)]), dur, now, ends_at, str(ch.id), str(msg.id),
                )
                await msg.edit(view=GiftBattleView(self.bot_client, int(row["id"])))
                self.bot_client.schedule_battle(dict(row))
        await interaction.response.send_message("✅ تم إعلان المواجهة العشوائية!", ephemeral=True)

    @discord.ui.button(label="مواجهة ثنائي", style=discord.ButtonStyle.secondary, row=1)
    async def duo_battle_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if await has_any_active_battle():
            await interaction.response.send_message("عذراً هناك جولة الان انتظر 5 دقائق", ephemeral=True)
            return
        sel = discord.ui.UserSelect(placeholder="اختر زميلك ثم خصمين (3 أعضاء)", min_values=3, max_values=3)

        async def _on_duo(inter: discord.Interaction) -> None:
            picked = [u for u in sel.values if not u.bot and u.id != inter.user.id]
            if len(picked) < 2:
                await inter.response.send_message("اختر زميلك وخصمين بشكل صحيح.", ephemeral=True)
                return
            mate = picked[0]
            opps = picked[1:3]
            cfg = await get_guild_channels(inter.guild_id)
            ch_id = cfg.get("announce") or inter.channel_id
            ch = self.bot_client.get_channel(int(ch_id))
            if not isinstance(ch, discord.TextChannel):
                await inter.response.send_message("لم يتم تحديد &اعلن مواجهة.", ephemeral=True)
                return
            role = discord.utils.get(inter.guild.roles, name="BATTLE") if inter.guild else None
            dur = int(await get_setting("battle_duration_sec", str(DEFAULT_DURATION_SEC)))
            now = datetime.now(timezone.utc)
            ends_at = now + timedelta(seconds=dur)
            card = None
            if self.bot_client.http_session:
                card = await render_battle_card(self.bot_client.http_session, "مواجهة ثنائي", [inter.user, mate], opps, f"المدة: {dur//60} دقيقة")
            msg = await ch.send(
                content=f"مواجهة ثنائي {inter.user.mention} {mate.mention} VS {opps[0].mention} {opps[1].mention} الان 🔥\n{role.mention if role else ''}".strip(),
                file=card,
            )
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    INSERT INTO battles (mode, challenger_ids, opponent_ids, status, duration_sec, started_at, ends_at, channel_id, message_id)
                    VALUES ('DUO', $1::jsonb, $2::jsonb, 'ACTIVE', $3, $4, $5, $6, $7) RETURNING *
                    """,
                    json.dumps([str(inter.user.id), str(mate.id)]),
                    json.dumps([str(o.id) for o in opps]),
                    dur, now, ends_at, str(ch.id), str(msg.id),
                )
            await msg.edit(view=GiftBattleView(self.bot_client, int(row["id"])))
            self.bot_client.schedule_battle(dict(row))
            await inter.response.send_message("✅ تم بدء المواجهة الثنائية!", ephemeral=True)

        sel.callback = _on_duo
        v = discord.ui.View(timeout=60)
        v.add_item(sel)
        await interaction.response.send_message("اختر زميلك والخصوم:", view=v, ephemeral=True)

    @discord.ui.button(label="عملات", style=discord.ButtonStyle.secondary, row=1)
    async def coins_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        emb = discord.Embed(
            title="عملات SUDANSHIP",
            description="مرحبا بك يا عضو sudanship عشان تجمع عملات:\nكل ساعه في voic عندك 10عملات وعندنا شحن لكن ليها شروط تاني اذا حابب افتح ticket وشكرا",
            color=THEME["gold"],
        )
        await interaction.response.send_message(embed=emb, ephemeral=True)


class ShopEmojiView(discord.ui.View):
    def __init__(self, bot_client: SudanshipBot, gifts: List[asyncpg.Record]) -> None:
        super().__init__(timeout=None)
        self.bot_client = bot_client
        w_btn = discord.ui.Button(label="محفظة", style=discord.ButtonStyle.secondary, row=0)
        w_btn.callback = self.on_wallet
        self.add_item(w_btn)

        row_idx = 0
        col_idx = 1
        for g in gifts[:24]:
            btn = discord.ui.Button(emoji=g["emoji"], style=discord.ButtonStyle.secondary, row=row_idx)
            gid = int(g["id"])

            async def _buy(inter: discord.Interaction, gift_id: int = gid) -> None:
                assert pool is not None
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        gift = await conn.fetchrow("SELECT * FROM gifts WHERE id = $1 AND is_active = TRUE", gift_id)
                        if not gift:
                            await inter.response.send_message("الهدية غير متاحة.", ephemeral=True)
                            return
                        price = int(gift["price"])
                        bal = await ensure_wallet(conn, str(inter.user.id))
                        if bal < price:
                            await inter.response.send_message(f"عذرا ليس لديك عملات (عملاتك: {bal:,})", ephemeral=True)
                            return
                        key = f"shop:{inter.user.id}:{uuid.uuid4()}"
                        ok, new_bal = await adjust_wallet(conn, key, str(inter.user.id), -price, "SHOP_BUY", "SHOP", str(gift_id))
                        if not ok:
                            await inter.response.send_message("عملية مكررة.", ephemeral=True)
                            return
                        await conn.execute(
                            """
                            INSERT INTO user_inventory (user_id, gift_id, quantity) VALUES ($1,$2,1)
                            ON CONFLICT (user_id, gift_id) DO UPDATE SET quantity = user_inventory.quantity + 1
                            """,
                            str(inter.user.id), gift_id,
                        )
                await inter.response.send_message(f"تم الشراء {gift['emoji']} (عملاتك: {new_bal:,})", ephemeral=True)
                await send_log_embed(
                    self.bot_client,
                    inter.guild_id,
                    "shop_log",
                    discord.Embed(
                        title="🛒 عملية شراء",
                        description=f"{inter.user.mention} اشترى {gift['emoji']} **{gift['name']}** بـ **{price:,} عملة**.",
                        color=THEME["gold"],
                    ),
                )

            btn.callback = _buy
            self.add_item(btn)
            col_idx += 1
            if col_idx >= 5:
                col_idx = 0
                row_idx += 1
                if row_idx > 4:
                    break

    async def on_wallet(self, interaction: discord.Interaction) -> None:
        assert pool is not None
        async with pool.acquire() as conn:
            bal = await ensure_wallet(conn, str(interaction.user.id))
        await interaction.response.send_message(f"عملاتك: **{bal:,} عملات**", ephemeral=True)


class AdminControlView(discord.ui.View):
    def __init__(self, bot_client: SudanshipBot) -> None:
        super().__init__(timeout=None)
        self.bot_client = bot_client

    async def _guard(self, interaction: discord.Interaction) -> bool:
        if not is_admin_member(interaction.user):
            await interaction.response.send_message("هذا الأمر خاص بـ Administrator فقط.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="شحن", style=discord.ButtonStyle.secondary, row=0)
    async def charge_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if not await self._guard(interaction):
            return
        modal = discord.ui.Modal(title="شحن عملات")
        user_in = discord.ui.TextInput(label="User ID", required=True)
        amt_in = discord.ui.TextInput(label="السعر / المبلغ", required=True)
        modal.add_item(user_in)
        modal.add_item(amt_in)

        async def _sub(inter: discord.Interaction) -> None:
            assert pool is not None
            uid = user_in.value.strip()
            amt = int(amt_in.value.strip())
            async with pool.acquire() as conn:
                async with conn.transaction():
                    _, bal = await adjust_wallet(conn, f"admin_add:{uuid.uuid4()}", uid, amt, "ADMIN_CHARGE", "ADMIN", str(inter.user.id))
            await inter.response.send_message(f"✅ تم شحن {amt:,} لـ <@{uid}> (الرصيد: {bal:,})", ephemeral=True)
            await send_log_embed(
                self.bot_client,
                inter.guild_id,
                "tx_log",
                discord.Embed(title="💳 شحن رصيد", description=f"تم شحن **{amt:,} عملة** للعضو <@{uid}> بواسطة {inter.user.mention}.", color=THEME["gold"]),
            )

        modal.on_submit = _sub
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="تصفير", style=discord.ButtonStyle.secondary, row=0)
    async def reset_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if not await self._guard(interaction):
            return
        modal = discord.ui.Modal(title="تصفير عملات عضو")
        user_in = discord.ui.TextInput(label="User ID", required=True)
        modal.add_item(user_in)

        async def _sub(inter: discord.Interaction) -> None:
            assert pool is not None
            uid = user_in.value.strip()
            async with pool.acquire() as conn:
                await conn.execute(f"UPDATE {WALLET_TABLE} SET {WALLET_BAL_COL} = 0 WHERE {WALLET_ID_COL} = $1", uid)
            await inter.response.send_message(f"✅ تم تصفير رصيد <@{uid}>.", ephemeral=True)
            await send_log_embed(
                self.bot_client,
                inter.guild_id,
                "tx_log",
                discord.Embed(title="♻️ تصفير رصيد", description=f"تم تصفير رصيد <@{uid}> بواسطة {inter.user.mention}.", color=THEME["crimson"]),
            )

        modal.on_submit = _sub
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="تحديد مدة", style=discord.ButtonStyle.secondary, row=0)
    async def dur_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if not await self._guard(interaction):
            return
        modal = discord.ui.Modal(title="تحديد مدة الجولات (بالدقائق)")
        mins_in = discord.ui.TextInput(label="المدة بالدقائق", required=True)
        modal.add_item(mins_in)

        async def _sub(inter: discord.Interaction) -> None:
            mins = max(1, int(mins_in.value.strip()))
            await set_setting("battle_duration_sec", str(mins * 60))
            await inter.response.send_message(f"✅ تم تحديد مدة الجولات {mins} دقيقة.", ephemeral=True)

        modal.on_submit = _sub
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="هدية جديدة", style=discord.ButtonStyle.secondary, row=1)
    async def add_gift_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if not await self._guard(interaction):
            return
        modal = discord.ui.Modal(title="إضافة هدية جديدة")
        emoji_in = discord.ui.TextInput(label="الإيموجي", required=True)
        price_in = discord.ui.TextInput(label="السعر", required=True)
        name_in = discord.ui.TextInput(label="الاسم", required=False, default="هدية")
        modal.add_item(emoji_in)
        modal.add_item(price_in)
        modal.add_item(name_in)

        async def _sub(inter: discord.Interaction) -> None:
            assert pool is not None
            await pool.execute(
                "INSERT INTO gifts (name, emoji, price, tier, is_active) VALUES ($1,$2,$3,'STANDARD',TRUE)",
                name_in.value.strip() or "هدية",
                emoji_in.value.strip(),
                int(price_in.value.strip()),
            )
            await inter.response.send_message("✅ تمت إضافة الهدية وتحديث المتجر.", ephemeral=True)

        modal.on_submit = _sub
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="حذف هدية", style=discord.ButtonStyle.secondary, row=1)
    async def del_gift_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if not await self._guard(interaction):
            return
        modal = discord.ui.Modal(title="حذف هدية نهائياً")
        id_in = discord.ui.TextInput(label="رقم الهدية (ID)", required=True)
        modal.add_item(id_in)

        async def _sub(inter: discord.Interaction) -> None:
            assert pool is not None
            await pool.execute("DELETE FROM gifts WHERE id = $1", int(id_in.value.strip()))
            await inter.response.send_message("✅ تم حذف الهدية.", ephemeral=True)

        modal.on_submit = _sub
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="إيقاف هدية", style=discord.ButtonStyle.secondary, row=1)
    async def pause_gift_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if not await self._guard(interaction):
            return
        modal = discord.ui.Modal(title="إيقاف هدية مؤقتاً")
        id_in = discord.ui.TextInput(label="رقم الهدية (ID)", required=True)
        modal.add_item(id_in)

        async def _sub(inter: discord.Interaction) -> None:
            assert pool is not None
            await pool.execute("UPDATE gifts SET is_active = FALSE WHERE id = $1", int(id_in.value.strip()))
            await inter.response.send_message("✅ تم إيقاف الهدية مؤقتاً.", ephemeral=True)

        modal.on_submit = _sub
        await interaction.response.send_modal(modal)


bot = SudanshipBot()


@bot.command(name="لوحه")
async def cmd_panel(ctx: commands.Context, *, rest: str = "") -> None:
    if rest.strip() == "مواجهة":
        emb = discord.Embed(title=f"🌿 {THEME['brand']} | لوحة المواجهات", color=THEME["dark"])
        if PANEL_IMAGE_URL:
            emb.set_image(url=PANEL_IMAGE_URL)
        await ctx.send(embed=emb, view=BattlePanelView(bot))
    elif rest.strip() == "تحكم":
        if not is_admin_member(ctx.author):
            return
        emb = discord.Embed(title="⚙️ لوحة تحكم الإدارة", color=THEME["dark"])
        await ctx.send(embed=emb, view=AdminControlView(bot))


@bot.command(name="متجر")
async def cmd_shop(ctx: commands.Context) -> None:
    assert pool is not None
    gifts = await pool.fetch("SELECT * FROM gifts WHERE is_active = TRUE ORDER BY price ASC LIMIT 24")
    desc = "\n".join(f"{g['emoji']} | {int(g['price']):,} عملات" for g in gifts)
    emb = discord.Embed(title=f"🛒 متجر {THEME['brand']}", description=desc, color=THEME["dark"])
    await ctx.send(embed=emb, view=ShopEmojiView(bot, gifts))


@bot.command(name="سجل")
async def cmd_history(ctx: commands.Context) -> None:
    assert pool is not None
    rows = await pool.fetch("SELECT * FROM battles WHERE status IN ('FINISHED','DRAW') ORDER BY id DESC LIMIT 5")
    if not rows:
        await ctx.reply("لا يوجد سجل مواجهات بعد.")
        return
    emb = discord.Embed(title="📜 سجل المواجهات", color=THEME["gold"])
    for r in rows:
        c_ids = json.loads(r["challenger_ids"])
        o_ids = json.loads(r["opponent_ids"])
        win = "تعادل" if r["status"] == "DRAW" else ("الطرف الأول" if r["winner_side"] == "CHALLENGERS" else "الطرف الثاني")
        emb.add_field(
            name=f"مواجهة #{r['id']} • {win}",
            value=f"{' '.join(f'<@{u}>' for u in c_ids)} (**{int(r['challenger_total']):,}**) VS {' '.join(f'<@{u}>' for u in o_ids)} (**{int(r['opponent_total']):,}**)",
            inline=False,
        )
    await ctx.send(embed=emb)


@bot.command(name="اعلن")
async def cmd_announce(ctx: commands.Context, word: str = "") -> None:
    if not is_admin_member(ctx.author) or word != "مواجهة":
        return
    assert pool is not None
    await pool.execute(
        """
        INSERT INTO guild_channels (guild_id, announce_channel_id) VALUES ($1,$2)
        ON CONFLICT (guild_id) DO UPDATE SET announce_channel_id = EXCLUDED.announce_channel_id
        """,
        str(ctx.guild.id), str(ctx.channel.id),
    )
    await ctx.reply("✅ تم تعيين هذا الشات لإعلان المواجهات.")


@bot.command(name="لوق")
async def cmd_log(ctx: commands.Context, *, target: str = "") -> None:
    if not is_admin_member(ctx.author):
        return
    assert pool is not None
    t = target.strip()
    if t == "معاملات":
        await pool.execute(
            """
            INSERT INTO guild_channels (guild_id, tx_log_channel_id) VALUES ($1,$2)
            ON CONFLICT (guild_id) DO UPDATE SET tx_log_channel_id = EXCLUDED.tx_log_channel_id
            """,
            str(ctx.guild.id), str(ctx.channel.id),
        )
        await ctx.reply("✅ تم تعيين شات لوق المعاملات.")
    elif t == "معاملات الشراء":
        await pool.execute(
            """
            INSERT INTO guild_channels (guild_id, shop_log_channel_id) VALUES ($1,$2)
            ON CONFLICT (guild_id) DO UPDATE SET shop_log_channel_id = EXCLUDED.shop_log_channel_id
            """,
            str(ctx.guild.id), str(ctx.channel.id),
        )
        await ctx.reply("✅ تم تعيين شات لوق معاملات الشراء.")


if __name__ == "__main__":
    bot.run(DISCORD_TOKEN)
