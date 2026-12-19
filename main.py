import asyncio
import json
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import asyncpg
import discord
from discord.ext import commands
from dotenv import load_dotenv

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
    raise RuntimeError("Missing DATABASE_URL (link Neon/PostgreSQL to worker)")


def safe_ident(name: str, label: str) -> str:
    if not IDENT_RE.match(name):
        raise RuntimeError(f"Unsafe SQL identifier for {label}: {name}")
    return name


DISCORD_TOKEN = require_env("DISCORD_TOKEN")
DATABASE_URL = resolve_database_url()
COMMAND_PREFIX = (os.getenv("COMMAND_PREFIX") or "&").strip() or "&"

WALLET_TABLE = safe_ident((os.getenv("WALLET_TABLE") or "users").strip(), "WALLET_TABLE")
WALLET_ID_COL = safe_ident((os.getenv("WALLET_ID_COLUMN") or "user_id").strip(), "WALLET_ID_COLUMN")
WALLET_BAL_COL = safe_ident((os.getenv("WALLET_BALANCE_COLUMN") or "balance").strip(), "WALLET_BALANCE_COLUMN")

DEFAULT_DURATION_SEC = max(30, int(os.getenv("BATTLE_DEFAULT_DURATION_SEC") or "180"))
WINNER_SHARE = min(1.0, max(0.0, float(os.getenv("BATTLE_WINNER_SHARE") or "0.50")))
DRAW_POLICY_ENV = (os.getenv("BATTLE_DRAW_POLICY") or "NO_REWARD").strip().upper()
if DRAW_POLICY_ENV not in {"NO_REWARD", "REFUND_GIFTS", "SPLIT_POOL"}:
    DRAW_POLICY_ENV = "NO_REWARD"

ADMIN_ROLE_IDS = {
    int(s.strip()) for s in (os.getenv("ADMIN_ROLE_IDS") or "").split(",") if s.strip().isdigit()
}

THEME = {
    "brand": "SUDANSHIP",
    "crimson": 0x5A1E2A,
    "gold": 0xC9A24D,
    "brown": 0x241914,
    "ivory": 0xF3ECE0,
    "draw": 0x6E5B4F,
    "error": 0x7C1D2B,
}

SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS {WALLET_TABLE} (
    {WALLET_ID_COL} VARCHAR(32) PRIMARY KEY,
    {WALLET_BAL_COL} BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS battles (
    id BIGSERIAL PRIMARY KEY,
    challenger_id VARCHAR(32) NOT NULL,
    opponent_id VARCHAR(32) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
    duration_sec INT NOT NULL DEFAULT 180,
    started_at TIMESTAMPTZ,
    ends_at TIMESTAMPTZ,
    winner_id VARCHAR(32),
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
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    visual_effect VARCHAR(64)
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

CREATE TABLE IF NOT EXISTS shop_items (
    id SERIAL PRIMARY KEY,
    name VARCHAR(80) NOT NULL,
    category VARCHAR(32) NOT NULL,
    price BIGINT NOT NULL,
    duration_days INT,
    role_id VARCHAR(32),
    requires_approval BOOLEAN NOT NULL DEFAULT FALSE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS shop_purchases (
    id BIGSERIAL PRIMARY KEY,
    idempotency_key VARCHAR(128) UNIQUE NOT NULL,
    user_id VARCHAR(32) NOT NULL,
    item_id INT REFERENCES shop_items(id) ON DELETE SET NULL,
    price_paid BIGINT NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'COMPLETED',
    expires_at TIMESTAMPTZ,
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

CREATE TABLE IF NOT EXISTS admin_audit_logs (
    id BIGSERIAL PRIMARY KEY,
    admin_id VARCHAR(32) NOT NULL,
    action VARCHAR(64) NOT NULL,
    payload JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS bot_settings (
    key VARCHAR(64) PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO gifts (name, emoji, price, tier, visual_effect)
SELECT v.name, v.emoji, v.price, v.tier, v.visual_effect
FROM (
    VALUES
        ('وردة', '🌹', 10, 'STANDARD', 'rose_petal'),
        ('قلب', '❤️', 25, 'STANDARD', 'heart_pulse'),
        ('شوكولاتة', '🍫', 50, 'STANDARD', 'cocoa_glow'),
        ('نجمة', '⭐', 75, 'STANDARD', 'star_burst'),
        ('ألماسة', '💎', 100, 'STANDARD', 'diamond_flash'),
        ('دبدوب', '🧸', 150, 'RARE', 'plush_wave'),
        ('كعكة', '🎂', 250, 'RARE', 'cake_spark'),
        ('تاج', '👑', 500, 'RARE', 'crown_gold'),
        ('كأس', '🏆', 750, 'RARE', 'trophy_shine'),
        ('صاروخ', '🚀', 1000, 'EXCLUSIVE', 'rocket_trail'),
        ('خاتم ملكي', '💍', 2500, 'EXCLUSIVE', 'royal_ring'),
        ('أسطورة', '🔱', 5000, 'EXCLUSIVE', 'legend_storm'),
        ('مجرة', '🌌', 10000, 'EXCLUSIVE', 'galaxy_nova')
) AS v(name, emoji, price, tier, visual_effect)
WHERE NOT EXISTS (SELECT 1 FROM gifts);

INSERT INTO shop_items (name, category, price, duration_days, requires_approval, is_active)
SELECT v.name, v.category, v.price, v.duration_days, v.requires_approval, TRUE
FROM (
    VALUES
        ('لقب مميز (7 أيام)', 'EXCLUSIVE', 2000, 7, TRUE),
        ('لقب مميز (30 يوماً)', 'EXCLUSIVE', 5000, 30, TRUE),
        ('شارة VIP (7 أيام)', 'EXCLUSIVE', 3000, 7, TRUE),
        ('شارة VIP (30 يوماً)', 'EXCLUSIVE', 8000, 30, TRUE),
        ('رتبة موسمية (30 يوماً)', 'EXCLUSIVE', 10000, 30, TRUE)
) AS v(name, category, price, duration_days, requires_approval)
WHERE NOT EXISTS (SELECT 1 FROM shop_items);
"""

pool: Optional[asyncpg.Pool] = None
battle_tasks: Dict[int, asyncio.Task] = {}
last_ui_edit: Dict[int, float] = {}
gift_drafts: Dict[int, Dict[str, Any]] = {}
shop_drafts: Dict[int, int] = {}


def build_progress_bar(left_val: int, right_val: int, length: int = 14) -> str:
    total = left_val + right_val
    if total <= 0:
        return "▬" * length
    left_blocks = max(0, min(length, (left_val * length) // total))
    return ("🟥" * left_blocks) + ("🟦" * (length - left_blocks))


def format_remaining(ends_at: Optional[datetime]) -> str:
    if not ends_at:
        return "00:00"
    sec = max(0, int((ends_at - datetime.now(timezone.utc)).total_seconds()))
    return f"{sec // 60:02d}:{sec % 60:02d}"


def is_admin_ctx(ctx: commands.Context) -> bool:
    if ctx.guild is None:
        return False
    member = ctx.author if isinstance(ctx.author, discord.Member) else ctx.guild.get_member(ctx.author.id)
    if not member:
        return False
    if member.guild_permissions.administrator:
        return True
    return any(r.id in ADMIN_ROLE_IDS for r in member.roles)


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


async def audit(admin_id: int, action: str, payload: Dict[str, Any]) -> None:
    assert pool is not None
    await pool.execute(
        "INSERT INTO admin_audit_logs (admin_id, action, payload) VALUES ($1, $2, $3::jsonb)",
        str(admin_id),
        action,
        json.dumps(payload, ensure_ascii=False),
    )


async def debit_wallet(
    conn: asyncpg.Connection,
    key: str,
    user_id: str,
    amount: int,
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
        -amount,
        ref_type,
        ref_id,
    )
    if not ins:
        return False, 0
    upd = await conn.fetchrow(
        f"""
        UPDATE {WALLET_TABLE}
        SET {WALLET_BAL_COL} = {WALLET_BAL_COL} - $1
        WHERE {WALLET_ID_COL} = $2 AND {WALLET_BAL_COL} >= $1
        RETURNING {WALLET_BAL_COL} AS bal
        """,
        amount,
        user_id,
    )
    if not upd:
        raise ValueError("INSUFFICIENT_BALANCE")
    return True, int(upd["bal"])


async def credit_wallet(
    conn: asyncpg.Connection,
    key: str,
    user_id: str,
    amount: int,
    entry_type: str,
    ref_type: str,
    ref_id: str,
) -> None:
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
        amount,
        ref_type,
        ref_id,
    )
    if not ins:
        return
    upd = await conn.fetchrow(
        f"""
        UPDATE {WALLET_TABLE}
        SET {WALLET_BAL_COL} = {WALLET_BAL_COL} + $1
        WHERE {WALLET_ID_COL} = $2
        RETURNING {WALLET_BAL_COL} AS bal
        """,
        amount,
        user_id,
    )
    if not upd:
        await conn.execute(
            f"INSERT INTO {WALLET_TABLE} ({WALLET_ID_COL}, {WALLET_BAL_COL}) VALUES ($1, $2)",
            user_id,
            amount,
        )


class SudanshipBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(command_prefix=COMMAND_PREFIX, intents=intents, help_command=None)

    async def setup_hook(self) -> None:
        global pool
        pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=10)
        async with pool.acquire() as conn:
            await conn.execute(SCHEMA_SQL)

    async def on_ready(self) -> None:
        assert pool is not None
        active = await pool.fetch("SELECT * FROM battles WHERE status = 'ACTIVE' ORDER BY id ASC")
        for b in active:
            self.schedule_battle(dict(b))
        print(f"[{THEME['brand']}] Ready as {self.user} | Prefix: {COMMAND_PREFIX} | Restored {len(active)} battle(s).")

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
                print(f"[Battle End Error #{bid}] {exc}")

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

                c_total = int(row["challenger_total"] or 0)
                o_total = int(row["opponent_total"] or 0)
                share = min(1.0, max(0.0, float(await get_setting("winner_share", str(WINNER_SHARE)))))
                policy = await get_setting("draw_policy", DRAW_POLICY_ENV)
                settlement_text = ""

                if c_total == o_total:
                    if policy == "REFUND_GIFTS":
                        txs = await conn.fetch(
                            "SELECT id, sender_id, total_amount FROM gift_transactions WHERE battle_id = $1",
                            battle_id,
                        )
                        for tx in txs:
                            await credit_wallet(
                                conn,
                                f"draw_refund:{battle_id}:{tx['id']}",
                                tx["sender_id"],
                                int(tx["total_amount"]),
                                "REFUND",
                                "BATTLE",
                                str(battle_id),
                            )
                    elif policy == "SPLIT_POOL" and c_total > 0:
                        split_each = int((c_total * share) / 2)
                        if split_each > 0:
                            for uid in (row["challenger_id"], row["opponent_id"]):
                                await credit_wallet(
                                    conn,
                                    f"draw_split:{battle_id}:{uid}",
                                    uid,
                                    split_each,
                                    "BATTLE_REWARD",
                                    "BATTLE",
                                    str(battle_id),
                                )
                    await conn.execute(
                        "UPDATE battles SET status = 'DRAW', winner_id = NULL, reward_distributed = TRUE WHERE id = $1",
                        battle_id,
                    )
                    settlement_text = f"🤝 تعادل (السياسة: `{policy}`)"
                else:
                    winner_id = row["challenger_id"] if c_total > o_total else row["opponent_id"]
                    winner_total = max(c_total, o_total)
                    reward = int(winner_total * share)
                    system_cut = winner_total - reward
                    if reward > 0 and not row["reward_distributed"]:
                        await credit_wallet(
                            conn,
                            f"reward:{battle_id}:{winner_id}",
                            winner_id,
                            reward,
                            "BATTLE_REWARD",
                            "BATTLE",
                            str(battle_id),
                        )
                    await conn.execute(
                        "UPDATE battles SET status = 'FINISHED', winner_id = $2, reward_distributed = TRUE WHERE id = $1",
                        battle_id,
                        winner_id,
                    )
                    settlement_text = (
                        f"🏆 الفائز: <@{winner_id}> • المكافأة: **{reward:,}** "
                        f"(حصة النظام: **{system_cut:,}**)"
                    )

                fresh = dict(await conn.fetchrow("SELECT * FROM battles WHERE id = $1", battle_id))

        task = battle_tasks.pop(battle_id, None)
        if task and not task.done():
            task.cancel()

        await self.update_battle_message(fresh, status_override=settlement_text, disable_buttons=True)
        return fresh

    async def build_battle_embed(self, battle: Dict[str, Any], status_override: Optional[str] = None) -> discord.Embed:
        assert pool is not None
        c_total = int(battle.get("challenger_total") or 0)
        o_total = int(battle.get("opponent_total") or 0)
        bid = int(battle["id"])

        supporters = await pool.fetch(
            """
            SELECT recipient_id, sender_id, SUM(total_amount) AS total
            FROM gift_transactions WHERE battle_id = $1
            GROUP BY recipient_id, sender_id ORDER BY total DESC
            """,
            bid,
        )
        top_map: Dict[str, Tuple[str, int]] = {}
        for r in supporters:
            rec = str(r["recipient_id"])
            if rec not in top_map:
                top_map[rec] = (str(r["sender_id"]), int(r["total"]))

        gift_count = int(
            await pool.fetchval("SELECT COALESCE(SUM(quantity), 0) FROM gift_transactions WHERE battle_id = $1", bid) or 0
        )

        status = battle["status"]
        color = THEME["crimson"]
        line = f"⏳ المتبقي: **{format_remaining(battle.get('ends_at'))}**"
        if status == "PENDING":
            line = "📨 بانتظار قبول أو رفض التحدي"
            color = THEME["brown"]
        elif status == "CANCELLED":
            line = "❌ تم إلغاء التحدي"
            color = THEME["error"]
        elif status in {"FINISHED", "DRAW"}:
            color = THEME["gold"] if status == "FINISHED" else THEME["draw"]
            line = status_override or f"انتهت المواجهة ({status})"

        top1 = top_map.get(str(battle["challenger_id"]))
        top2 = top_map.get(str(battle["opponent_id"]))

        embed = discord.Embed(
            title=f"🌿 {THEME['brand']} | مواجهة #{bid} ✦",
            description=f"{line}\n{build_progress_bar(c_total, o_total)}\n🎁 الهدايا: **{gift_count:,}**",
            color=color,
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(
            name=f"🟥 <@{battle['challenger_id']}>",
            value=f"الدعم: **{c_total:,}**\nأعلى داعم: {f'<@{top1[0]}> ({top1[1]:,})' if top1 else 'لا يوجد'}",
            inline=True,
        )
        embed.add_field(
            name=f"🟦 <@{battle['opponent_id']}>",
            value=f"الدعم: **{o_total:,}**\nأعلى داعم: {f'<@{top2[0]}> ({top2[1]:,})' if top2 else 'لا يوجد'}",
            inline=True,
        )
        c_user = self.get_user(int(battle["challenger_id"]))
        if c_user:
            embed.set_thumbnail(url=c_user.display_avatar.url)
        embed.set_footer(text=f"{THEME['brand']} • نظام المواجهات والهدايا")
        return embed

    async def update_battle_message(
        self, battle: Dict[str, Any], status_override: Optional[str] = None, disable_buttons: bool = False
    ) -> None:
        ch_id = battle.get("channel_id")
        msg_id = battle.get("message_id")
        if not ch_id or not msg_id:
            return
        ch = self.get_channel(int(ch_id)) or await self.fetch_channel(int(ch_id))
        if not isinstance(ch, discord.TextChannel):
            return
        try:
            msg = await ch.fetch_message(int(msg_id))
        except Exception:
            return
        embed = await self.build_battle_embed(battle, status_override=status_override)
        await msg.edit(embed=embed, view=ActiveBattleView(self, int(battle["id"]), disabled=disable_buttons))


class PendingBattleView(discord.ui.View):
    def __init__(self, bot_client: SudanshipBot, battle_id: int) -> None:
        super().__init__(timeout=300)
        self.bot_client = bot_client
        self.battle_id = battle_id

    @discord.ui.button(label="قبول التحدي", style=discord.ButtonStyle.success)
    async def accept_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("SELECT * FROM battles WHERE id = $1 FOR UPDATE", self.battle_id)
                if not row or row["status"] != "PENDING" or row["opponent_id"] != str(interaction.user.id):
                    await interaction.response.send_message("هذا التحدي ليس لك أو لم يعد متاحاً.", ephemeral=True)
                    return
                now = datetime.now(timezone.utc)
                ends_at = now + timedelta(seconds=int(row["duration_sec"]))
                updated = dict(
                    await conn.fetchrow(
                        """
                        UPDATE battles
                        SET status = 'ACTIVE', started_at = $2, ends_at = $3, channel_id = $4, message_id = $5
                        WHERE id = $1 RETURNING *
                        """,
                        self.battle_id,
                        now,
                        ends_at,
                        str(interaction.channel_id),
                        str(interaction.message.id),
                    )
                )
        self.bot_client.schedule_battle(updated)
        embed = await self.bot_client.build_battle_embed(updated)
        await interaction.response.edit_message(
            content=f"🔥 بدأت المواجهة #{self.battle_id}!",
            embed=embed,
            view=ActiveBattleView(self.bot_client, self.battle_id),
        )

    @discord.ui.button(label="رفض التحدي", style=discord.ButtonStyle.danger)
    async def decline_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        row = await pool.fetchrow(
            "UPDATE battles SET status = 'CANCELLED' WHERE id = $1 AND status = 'PENDING' AND opponent_id = $2 RETURNING *",
            self.battle_id,
            str(interaction.user.id),
        )
        if not row:
            await interaction.response.send_message("لا يمكنك رفض هذا التحدي.", ephemeral=True)
            return
        embed = await self.bot_client.build_battle_embed(dict(row))
        await interaction.response.edit_message(content="تم رفض التحدي.", embed=embed, view=None)


class ActiveBattleView(discord.ui.View):
    def __init__(self, bot_client: SudanshipBot, battle_id: int, disabled: bool = False) -> None:
        super().__init__(timeout=None)
        self.bot_client = bot_client
        self.battle_id = battle_id
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = disabled

    @discord.ui.button(label="إرسال هدية", emoji="🎁", style=discord.ButtonStyle.primary)
    async def gift_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        battle = await pool.fetchrow("SELECT * FROM battles WHERE id = $1", self.battle_id)
        if not battle or battle["status"] != "ACTIVE":
            await interaction.response.send_message("المواجهة غير نشطة.", ephemeral=True)
            return
        gifts = await pool.fetch("SELECT * FROM gifts WHERE is_active = TRUE ORDER BY price ASC LIMIT 25")
        view = GiftSelectView(self.bot_client, self.battle_id, battle["challenger_id"], battle["opponent_id"], gifts)
        await interaction.response.send_message("اختر الهدية والمتنافس:", view=view, ephemeral=True)

    @discord.ui.button(label="تحديث", style=discord.ButtonStyle.secondary)
    async def refresh_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        battle = await pool.fetchrow("SELECT * FROM battles WHERE id = $1", self.battle_id)
        if not battle:
            await interaction.response.send_message("غير موجودة.", ephemeral=True)
            return
        embed = await self.bot_client.build_battle_embed(dict(battle))
        await interaction.response.edit_message(embed=embed)


class GiftSelectView(discord.ui.View):
    def __init__(
        self, bot_client: SudanshipBot, battle_id: int, c_id: str, o_id: str, gifts: List[asyncpg.Record]
    ) -> None:
        super().__init__(timeout=120)
        self.bot_client = bot_client
        self.battle_id = battle_id
        gift_opts = [
            discord.SelectOption(label=f"{g['name']} ({int(g['price']):,})", emoji=g["emoji"], value=str(g["id"]))
            for g in gifts
        ]
        target_opts = [
            discord.SelectOption(label="المتنافس الأول", value=c_id),
            discord.SelectOption(label="المتنافس الثاني", value=o_id),
        ]
        self.gift_select = discord.ui.Select(placeholder="اختر الهدية", options=gift_opts)
        self.target_select = discord.ui.Select(placeholder="اختر المتنافس", options=target_opts)
        self.gift_select.callback = self.on_gift
        self.target_select.callback = self.on_target
        self.add_item(self.gift_select)
        self.add_item(self.target_select)

    async def on_gift(self, interaction: discord.Interaction) -> None:
        draft = gift_drafts.setdefault(interaction.user.id, {"battle_id": self.battle_id})
        draft["gift_id"] = int(self.gift_select.values[0])
        await self._maybe_confirm(interaction)

    async def on_target(self, interaction: discord.Interaction) -> None:
        draft = gift_drafts.setdefault(interaction.user.id, {"battle_id": self.battle_id})
        draft["recipient_id"] = self.target_select.values[0]
        await self._maybe_confirm(interaction)

    async def _maybe_confirm(self, interaction: discord.Interaction) -> None:
        assert pool is not None
        draft = gift_drafts.get(interaction.user.id) or {}
        if "gift_id" not in draft or "recipient_id" not in draft:
            await interaction.response.defer()
            return
        gift = await pool.fetchrow("SELECT * FROM gifts WHERE id = $1", draft["gift_id"])
        view = ConfirmGiftView(self.bot_client)
        await interaction.response.edit_message(
            content=f"تأكيد إرسال {gift['emoji']} **{gift['name']}** ({int(gift['price']):,}) إلى <@{draft['recipient_id']}>؟",
            view=view,
        )


class ConfirmGiftView(discord.ui.View):
    def __init__(self, bot_client: SudanshipBot) -> None:
        super().__init__(timeout=60)
        self.bot_client = bot_client

    @discord.ui.button(label="تأكيد", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        draft = gift_drafts.pop(interaction.user.id, None)
        if not draft:
            await interaction.response.edit_message(content="انتهت المهلة.", view=None)
            return
        bid = int(draft["battle_id"])
        async with pool.acquire() as conn:
            async with conn.transaction():
                battle = await conn.fetchrow("SELECT * FROM battles WHERE id = $1 FOR UPDATE", bid)
                if not battle or battle["status"] != "ACTIVE":
                    await interaction.response.edit_message(content="المواجهة غير نشطة.", view=None)
                    return
                gift = await conn.fetchrow("SELECT * FROM gifts WHERE id = $1 AND is_active = TRUE", draft["gift_id"])
                if not gift:
                    await interaction.response.edit_message(content="الهدية غير متاحة.", view=None)
                    return
                price = int(gift["price"])
                key = f"gift:{bid}:{uuid.uuid4()}"
                try:
                    applied, bal = await debit_wallet(
                        conn, key, str(interaction.user.id), price, "GIFT_SEND", "BATTLE", str(bid)
                    )
                except ValueError:
                    await interaction.response.edit_message(content="رصيدك غير كافٍ.", view=None)
                    return
                if not applied:
                    await interaction.response.edit_message(content="عملية مكررة.", view=None)
                    return
                await conn.execute(
                    """
                    INSERT INTO gift_transactions
                        (idempotency_key, battle_id, sender_id, recipient_id, gift_id, quantity, unit_price, total_amount)
                    VALUES ($1, $2, $3, $4, $5, 1, $6, $7)
                    """,
                    key,
                    bid,
                    str(interaction.user.id),
                    str(draft["recipient_id"]),
                    gift["id"],
                    price,
                    price,
                )
                is_c = str(draft["recipient_id"]) == battle["challenger_id"]
                updated = dict(
                    await conn.fetchrow(
                        """
                        UPDATE battles
                        SET challenger_total = challenger_total + $2, opponent_total = opponent_total + $3
                        WHERE id = $1 RETURNING *
                        """,
                        bid,
                        price if is_c else 0,
                        0 if is_c else price,
                    )
                )

        now = time.monotonic()
        if now - last_ui_edit.get(bid, 0.0) >= 1.7:
            last_ui_edit[bid] = now
            await self.bot_client.update_battle_message(updated)

        await interaction.response.edit_message(
            content=f"✅ تم إرسال {gift['emoji']} **{gift['name']}**! رصيدك: **{bal:,}**",
            view=None,
        )

    @discord.ui.button(label="إلغاء", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        gift_drafts.pop(interaction.user.id, None)
        await interaction.response.edit_message(content="تم الإلغاء.", view=None)


class ShopView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=180)

    @discord.ui.button(label="عرض المنتجات", style=discord.ButtonStyle.secondary)
    async def list_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        items = await pool.fetch("SELECT * FROM shop_items WHERE is_active = TRUE ORDER BY price ASC LIMIT 20")
        lines = [
            f"• **#{i['id']} {i['name']}** — `{i['category']}` — **{int(i['price']):,}**"
            for i in items
        ] or ["المتجر فارغ."]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @discord.ui.button(label="الهدايا الحصرية", style=discord.ButtonStyle.secondary)
    async def exclusive_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        items = await pool.fetch(
            "SELECT * FROM shop_items WHERE is_active = TRUE AND category = 'EXCLUSIVE' ORDER BY price ASC LIMIT 20"
        )
        lines = [f"• **{i['name']}** — **{int(i['price']):,}**" for i in items] or ["لا توجد منتجات حصرية حالياً."]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @discord.ui.button(label="شراء", style=discord.ButtonStyle.success)
    async def buy_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        items = await pool.fetch("SELECT * FROM shop_items WHERE is_active = TRUE ORDER BY price ASC LIMIT 25")
        if not items:
            await interaction.response.send_message("المتجر فارغ حالياً.", ephemeral=True)
            return
        options = [discord.SelectOption(label=f"{i['name']} ({int(i['price']):,})", value=str(i["id"])) for i in items]
        select = discord.ui.Select(placeholder="اختر المنتج", options=options)

        async def _on_select(inter: discord.Interaction) -> None:
            shop_drafts[inter.user.id] = int(select.values[0])
            item = await pool.fetchrow("SELECT * FROM shop_items WHERE id = $1", int(select.values[0]))
            view = discord.ui.View(timeout=60)
            ok_btn = discord.ui.Button(label="تأكيد الشراء", style=discord.ButtonStyle.success)

            async def _confirm(c_inter: discord.Interaction) -> None:
                item_id = shop_drafts.pop(c_inter.user.id, None)
                if not item_id:
                    await c_inter.response.edit_message(content="انتهت المهلة.", view=None)
                    return
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        it = await conn.fetchrow("SELECT * FROM shop_items WHERE id = $1 AND is_active = TRUE", item_id)
                        if not it:
                            await c_inter.response.edit_message(content="غير متاح.", view=None)
                            return
                        price = int(it["price"])
                        key = f"shop:{c_inter.user.id}:{uuid.uuid4()}"
                        try:
                            applied, bal = await debit_wallet(
                                conn, key, str(c_inter.user.id), price, "SHOP_BUY", "SHOP", str(item_id)
                            )
                        except ValueError:
                            await c_inter.response.edit_message(content="رصيدك غير كافٍ.", view=None)
                            return
                        if not applied:
                            await c_inter.response.edit_message(content="مكرر.", view=None)
                            return
                        status = "PENDING_APPROVAL" if it["requires_approval"] else "COMPLETED"
                        exp = (
                            datetime.now(timezone.utc) + timedelta(days=int(it["duration_days"]))
                            if it["duration_days"]
                            else None
                        )
                        await conn.execute(
                            """
                            INSERT INTO shop_purchases (idempotency_key, user_id, item_id, price_paid, status, expires_at)
                            VALUES ($1, $2, $3, $4, $5, $6)
                            """,
                            key,
                            str(c_inter.user.id),
                            it["id"],
                            price,
                            status,
                            exp,
                        )
                        if not it["requires_approval"] and it["role_id"] and c_inter.guild:
                            member = c_inter.guild.get_member(c_inter.user.id)
                            role = c_inter.guild.get_role(int(it["role_id"])) if str(it["role_id"]).isdigit() else None
                            if member and role:
                                try:
                                    await member.add_roles(role)
                                except Exception:
                                    pass
                await c_inter.response.edit_message(
                    content=f"✅ تم شراء **{it['name']}** ({status})! رصيدك: **{bal:,}**", view=None
                )

            ok_btn.callback = _confirm
            view.add_item(ok_btn)
            await inter.response.edit_message(
                content=f"تأكيد شراء **{item['name']}** بسعر **{int(item['price']):,}**؟", view=view
            )

        select.callback = _on_select
        v = discord.ui.View(timeout=120)
        v.add_item(select)
        await interaction.response.send_message("اختر المنتج:", view=v, ephemeral=True)

    @discord.ui.button(label="محفظتي", style=discord.ButtonStyle.primary)
    async def wallet_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        uid = str(interaction.user.id)
        bal = int(
            await pool.fetchval(f"SELECT {WALLET_BAL_COL} FROM {WALLET_TABLE} WHERE {WALLET_ID_COL} = $1", uid) or 0
        )
        spent = int(
            await pool.fetchval(
                "SELECT COALESCE(SUM(-amount),0) FROM ledger_entries WHERE user_id = $1 AND amount < 0", uid
            )
            or 0
        )
        rewards = int(
            await pool.fetchval(
                "SELECT COALESCE(SUM(amount),0) FROM ledger_entries WHERE user_id = $1 AND entry_type = 'BATTLE_REWARD'",
                uid,
            )
            or 0
        )
        gifts_recv = int(
            await pool.fetchval(
                "SELECT COALESCE(SUM(total_amount),0) FROM gift_transactions WHERE recipient_id = $1", uid
            )
            or 0
        )
        await interaction.response.send_message(
            f"💼 رصيدك: **{bal:,}** | المنفق: **{spent:,}** | المكافآت: **{rewards:,}** | الهدايا المستلمة: **{gifts_recv:,}**",
            ephemeral=True,
        )

    @discord.ui.button(label="سجل مشترياتي", style=discord.ButtonStyle.secondary)
    async def history_btn(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        assert pool is not None
        rows = await pool.fetch(
            """
            SELECT p.status, p.price_paid, s.name
            FROM shop_purchases p LEFT JOIN shop_items s ON s.id = p.item_id
            WHERE p.user_id = $1 ORDER BY p.id DESC LIMIT 10
            """,
            str(interaction.user.id),
        )
        msg = (
            "\n".join(f"• **{r['name'] or 'منتج'}** — {int(r['price_paid']):,} ({r['status']})" for r in rows)
            or "لا توجد مشتريات."
        )
        await interaction.response.send_message(msg, ephemeral=True)


bot = SudanshipBot()


@bot.command(name="تحدي", aliases=["battle"])
async def cmd_battle(ctx: commands.Context, opponent: discord.Member = None) -> None:
    """بدء مواجهة: &تحدي @عضو"""
    assert pool is not None
    if (await get_setting("system_enabled", "true")) != "true":
        await ctx.reply("النظام متوقف حالياً.")
        return
    if opponent is None or opponent.bot or opponent.id == ctx.author.id:
        await ctx.reply(f"الاستخدام: `{COMMAND_PREFIX}تحدي @عضو`")
        return

    duration = int(await get_setting("battle_duration_sec", str(DEFAULT_DURATION_SEC)))
    async with pool.acquire() as conn:
        async with conn.transaction():
            busy = await conn.fetchrow(
                """
                SELECT id FROM battles
                WHERE status IN ('PENDING', 'ACTIVE')
                  AND (challenger_id = $1 OR opponent_id = $1 OR challenger_id = $2 OR opponent_id = $2)
                LIMIT 1
                """,
                str(ctx.author.id),
                str(opponent.id),
            )
            if busy:
                await ctx.reply("أحد الطرفين في مواجهة حالياً.")
                return
            row = dict(
                await conn.fetchrow(
                    "INSERT INTO battles (challenger_id, opponent_id, status, duration_sec) VALUES ($1, $2, 'PENDING', $3) RETURNING *",
                    str(ctx.author.id),
                    str(opponent.id),
                    duration,
                )
            )

    embed = await bot.build_battle_embed(row)
    await ctx.send(
        content=f"{opponent.mention} وصلك تحدٍ من {ctx.author.mention}!",
        embed=embed,
        view=PendingBattleView(bot, int(row["id"])),
    )


@bot.command(name="متجر", aliases=["shop"])
async def cmd_shop(ctx: commands.Context) -> None:
    """فتح المتجر: &متجر"""
    assert pool is not None
    items = await pool.fetch("SELECT * FROM shop_items WHERE is_active = TRUE ORDER BY price ASC LIMIT 12")
    desc = "\n".join(f"• **{i['name']}** — **{int(i['price']):,}**" for i in items) or "المتجر فارغ حالياً."
    embed = discord.Embed(title=f"🌿 {THEME['brand']} SHOP", description=desc, color=THEME["crimson"])
    await ctx.send(embed=embed, view=ShopView())


@bot.command(name="محفظة", aliases=["wallet"])
async def cmd_wallet(ctx: commands.Context) -> None:
    """تفاصيل المحفظة: &محفظة"""
    assert pool is not None
    uid = str(ctx.author.id)
    bal = int(
        await pool.fetchval(f"SELECT {WALLET_BAL_COL} FROM {WALLET_TABLE} WHERE {WALLET_ID_COL} = $1", uid) or 0
    )
    spent = int(
        await pool.fetchval(
            "SELECT COALESCE(SUM(-amount),0) FROM ledger_entries WHERE user_id = $1 AND amount < 0", uid
        )
        or 0
    )
    rewards = int(
        await pool.fetchval(
            "SELECT COALESCE(SUM(amount),0) FROM ledger_entries WHERE user_id = $1 AND entry_type = 'BATTLE_REWARD'",
            uid,
        )
        or 0
    )
    gifts_recv = int(
        await pool.fetchval(
            "SELECT COALESCE(SUM(total_amount),0) FROM gift_transactions WHERE recipient_id = $1", uid
        )
        or 0
    )
    entries = await pool.fetch(
        "SELECT entry_type, amount, created_at FROM ledger_entries WHERE user_id = $1 ORDER BY id DESC LIMIT 5",
        uid,
    )
    hist = "\n".join(f"• `{e['entry_type']}`: **{int(e['amount']):+,}**" for e in entries) or "لا توجد عمليات."
    embed = discord.Embed(title=f"💼 محفظة {ctx.author.display_name}", color=THEME["gold"])
    embed.add_field(name="الرصيد", value=f"**{bal:,}**", inline=True)
    embed.add_field(name="المنفق", value=f"**{spent:,}**", inline=True)
    embed.add_field(name="المكافآت", value=f"**{rewards:,}**", inline=True)
    embed.add_field(name="الهدايا المستلمة", value=f"**{gifts_recv:,}**", inline=True)
    embed.add_field(name="آخر العمليات", value=hist, inline=False)
    await ctx.send(embed=embed)


@bot.command(name="المتصدرين", aliases=["leaderboard", "lb", "top"])
async def cmd_leaderboard(ctx: commands.Context, board_type: str = "فوز", period: str = "الكل") -> None:
    """لوحة المتصدرين: &المتصدرين [فوز|استلام|ارسال|مكافآت|اسبوعي|نشاط] [يومي|اسبوعي|شهري|الكل]"""
    assert pool is not None
    t_map = {
        "فوز": "wins",
        "wins": "wins",
        "استلام": "gifts_received",
        "gifts_received": "gifts_received",
        "ارسال": "gifts_sent",
        "إرسال": "gifts_sent",
        "gifts_sent": "gifts_sent",
        "مكافآت": "rewards",
        "مكافات": "rewards",
        "rewards": "rewards",
        "اسبوعي": "weekly_best",
        "أسبوعي": "weekly_best",
        "نشاط": "activity",
        "activity": "activity",
    }
    p_map = {
        "يومي": "daily",
        "daily": "daily",
        "اسبوعي": "weekly",
        "أسبوعي": "weekly",
        "weekly": "weekly",
        "شهري": "monthly",
        "monthly": "monthly",
    }
    kind = t_map.get(board_type.lower(), "wins")
    per = p_map.get(period.lower(), "all")
    interval = {
        "daily": "AND created_at >= NOW() - INTERVAL '1 day'",
        "weekly": "AND created_at >= NOW() - INTERVAL '7 days'",
        "monthly": "AND created_at >= NOW() - INTERVAL '30 days'",
    }.get(per, "")

    if kind == "gifts_received":
        sql = f"SELECT recipient_id AS uid, COALESCE(SUM(total_amount),0) AS score FROM gift_transactions WHERE 1=1 {interval} GROUP BY recipient_id ORDER BY score DESC LIMIT 10"
    elif kind == "gifts_sent":
        sql = f"SELECT sender_id AS uid, COALESCE(SUM(total_amount),0) AS score FROM gift_transactions WHERE 1=1 {interval} GROUP BY sender_id ORDER BY score DESC LIMIT 10"
    elif kind == "rewards":
        sql = f"SELECT user_id AS uid, COALESCE(SUM(amount),0) AS score FROM ledger_entries WHERE entry_type='BATTLE_REWARD' AND amount>0 {interval} GROUP BY user_id ORDER BY score DESC LIMIT 10"
    elif kind == "weekly_best":
        sql = "SELECT recipient_id AS uid, COALESCE(SUM(total_amount),0) AS score FROM gift_transactions WHERE created_at >= NOW() - INTERVAL '7 days' GROUP BY recipient_id ORDER BY score DESC LIMIT 10"
    elif kind == "activity":
        sql = "SELECT uid, COUNT(*) AS score FROM (SELECT challenger_id AS uid FROM battles WHERE status IN ('ACTIVE','FINISHED','DRAW') UNION ALL SELECT opponent_id AS uid FROM battles WHERE status IN ('ACTIVE','FINISHED','DRAW')) t GROUP BY uid ORDER BY score DESC LIMIT 10"
    else:
        sql = "SELECT winner_id AS uid, COUNT(*) AS score FROM battles WHERE status='FINISHED' AND winner_id IS NOT NULL GROUP BY winner_id ORDER BY score DESC LIMIT 10"

    rows = await pool.fetch(sql)
    lines = [f"**{i + 1}.** <@{r['uid']}> — **{int(r['score']):,}**" for i, r in enumerate(rows)] or ["لا توجد بيانات."]
    embed = discord.Embed(title=f"👑 المتصدرين ({board_type} • {period})", description="\n".join(lines), color=THEME["gold"])
    await ctx.send(embed=embed)


@bot.group(name="ادارة", aliases=["admin"], invoke_without_command=True)
async def cmd_admin(ctx: commands.Context) -> None:
    """لوحة إدارة المواجهات والهدايا"""
    p = COMMAND_PREFIX
    await ctx.reply(
        f"أوامر الإدارة:\n"
        f"`{p}ادارة حالة تشغيل|ايقاف`\n"
        f"`{p}ادارة مدة <ثواني>`\n"
        f"`{p}ادارة نسبة <0-1>`\n"
        f"`{p}ادارة تعادل <NO_REWARD|REFUND_GIFTS|SPLIT_POOL>`\n"
        f"`{p}ادارة انهاء <رقم>` | `{p}ادارة الغاء <رقم>`\n"
        f"`{p}ادارة اضافة_هدية <اسم> <إيموجي> <سعر> [STANDARD|RARE|EXCLUSIVE]`\n"
        f"`{p}ادارة حذف_هدية <id>` | `{p}ادارة سعر_هدية <id> <سعر>`\n"
        f"`{p}ادارة اضافة_منتج <اسم> <فئة> <سعر> [أيام] [role_id] [موافقة]`\n"
        f"`{p}ادارة سجل [عدد]`"
    )


@cmd_admin.command(name="حالة", aliases=["status"])
async def admin_status(ctx: commands.Context, state: str) -> None:
    if not is_admin_ctx(ctx):
        await ctx.reply("غير مصرح.")
        return
    enabled = state.lower() in {"تشغيل", "true", "on", "1", "enable"}
    await set_setting("system_enabled", "true" if enabled else "false")
    await audit(ctx.author.id, "SET_STATUS", {"enabled": enabled})
    await ctx.reply(f"تم {'التفعيل' if enabled else 'الإيقاف'}.")


@cmd_admin.command(name="مدة", aliases=["duration"])
async def admin_duration(ctx: commands.Context, seconds: int) -> None:
    if not is_admin_ctx(ctx):
        await ctx.reply("غير مصرح.")
        return
    sec = max(30, seconds)
    await set_setting("battle_duration_sec", str(sec))
    await audit(ctx.author.id, "SET_DURATION", {"seconds": sec})
    await ctx.reply(f"تم ضبط المدة إلى {sec} ثانية.")


@cmd_admin.command(name="نسبة", aliases=["share"])
async def admin_share(ctx: commands.Context, ratio: float) -> None:
    if not is_admin_ctx(ctx):
        await ctx.reply("غير مصرح.")
        return
    val = min(1.0, max(0.0, ratio))
    await set_setting("winner_share", str(val))
    await audit(ctx.author.id, "SET_SHARE", {"ratio": val})
    await ctx.reply(f"تم ضبط نسبة الفائز إلى {val}.")


@cmd_admin.command(name="تعادل", aliases=["draw-policy"])
async def admin_draw_policy(ctx: commands.Context, policy: str) -> None:
    if not is_admin_ctx(ctx):
        await ctx.reply("غير مصرح.")
        return
    pol = policy.upper()
    if pol not in {"NO_REWARD", "REFUND_GIFTS", "SPLIT_POOL"}:
        await ctx.reply("القيم المسموحة: `NO_REWARD` أو `REFUND_GIFTS` أو `SPLIT_POOL`.")
        return
    await set_setting("draw_policy", pol)
    await audit(ctx.author.id, "SET_DRAW_POLICY", {"policy": pol})
    await ctx.reply(f"تم ضبط سياسة التعادل إلى `{pol}`.")


@cmd_admin.command(name="انهاء", aliases=["end-battle"])
async def admin_end_battle(ctx: commands.Context, battle_id: int) -> None:
    if not is_admin_ctx(ctx):
        await ctx.reply("غير مصرح.")
        return
    await bot.finish_battle(battle_id)
    await audit(ctx.author.id, "END_BATTLE", {"battle_id": battle_id})
    await ctx.reply(f"تم إنهاء المواجهة #{battle_id}.")


@cmd_admin.command(name="الغاء", aliases=["cancel-battle"])
async def admin_cancel_battle(ctx: commands.Context, battle_id: int) -> None:
    assert pool is not None
    if not is_admin_ctx(ctx):
        await ctx.reply("غير مصرح.")
        return
    row = await pool.fetchrow(
        "UPDATE battles SET status = 'CANCELLED' WHERE id = $1 AND status IN ('PENDING','ACTIVE') RETURNING *",
        battle_id,
    )
    if not row:
        await ctx.reply("المواجهة غير موجودة أو منتهية.")
        return
    task = battle_tasks.pop(battle_id, None)
    if task and not task.done():
        task.cancel()
    await bot.update_battle_message(dict(row), status_override="❌ تم إلغاء المواجهة بواسطة الإدارة", disable_buttons=True)
    await audit(ctx.author.id, "CANCEL_BATTLE", {"battle_id": battle_id})
    await ctx.reply(f"تم إلغاء المواجهة #{battle_id}.")


@cmd_admin.command(name="اضافة_هدية", aliases=["add-gift"])
async def admin_add_gift(
    ctx: commands.Context, name: str, emoji: str, price: int, tier: str = "STANDARD"
) -> None:
    assert pool is not None
    if not is_admin_ctx(ctx):
        await ctx.reply("غير مصرح.")
        return
    t = tier.upper() if tier.upper() in {"STANDARD", "RARE", "EXCLUSIVE"} else ("EXCLUSIVE" if price >= 1000 else "STANDARD")
    await pool.execute("INSERT INTO gifts (name, emoji, price, tier) VALUES ($1, $2, $3, $4)", name, emoji, price, t)
    await audit(ctx.author.id, "ADD_GIFT", {"name": name, "price": price, "tier": t})
    await ctx.reply(f"تمت إضافة {emoji} {name} ({price:,}) [{t}].")


@cmd_admin.command(name="حذف_هدية", aliases=["delete-gift"])
async def admin_delete_gift(ctx: commands.Context, gift_id: int) -> None:
    assert pool is not None
    if not is_admin_ctx(ctx):
        await ctx.reply("غير مصرح.")
        return
    await pool.execute("UPDATE gifts SET is_active = FALSE WHERE id = $1", gift_id)
    await audit(ctx.author.id, "DISABLE_GIFT", {"gift_id": gift_id})
    await ctx.reply(f"تم إيقاف الهدية #{gift_id}.")


@cmd_admin.command(name="سعر_هدية", aliases=["price-gift"])
async def admin_price_gift(ctx: commands.Context, gift_id: int, price: int) -> None:
    assert pool is not None
    if not is_admin_ctx(ctx):
        await ctx.reply("غير مصرح.")
        return
    await pool.execute("UPDATE gifts SET price = $2 WHERE id = $1", gift_id, price)
    await audit(ctx.author.id, "PRICE_GIFT", {"gift_id": gift_id, "price": price})
    await ctx.reply(f"تم تحديث سعر الهدية #{gift_id} إلى {price:,}.")


@cmd_admin.command(name="اضافة_منتج", aliases=["add-item"])
async def admin_add_item(
    ctx: commands.Context,
    name: str,
    category: str,
    price: int,
    duration_days: Optional[int] = None,
    role_id: Optional[str] = None,
    requires_approval: bool = True,
) -> None:
    assert pool is not None
    if not is_admin_ctx(ctx):
        await ctx.reply("غير مصرح.")
        return
    await pool.execute(
        """
        INSERT INTO shop_items (name, category, price, duration_days, role_id, requires_approval)
        VALUES ($1, $2, $3, $4, $5, $6)
        """,
        name,
        category.upper(),
        price,
        duration_days,
        role_id,
        requires_approval,
    )
    await audit(ctx.author.id, "ADD_SHOP_ITEM", {"name": name, "price": price})
    await ctx.reply(f"تمت إضافة المنتج **{name}** ({price:,}).")


@cmd_admin.command(name="سجل", aliases=["audit"])
async def admin_audit(ctx: commands.Context, limit: int = 8) -> None:
    assert pool is not None
    if not is_admin_ctx(ctx):
        await ctx.reply("غير مصرح.")
        return
    rows = await pool.fetch(
        "SELECT admin_id, action, created_at FROM admin_audit_logs ORDER BY id DESC LIMIT $1",
        max(1, min(20, limit)),
    )
    lines = [f"• <@{r['admin_id']}> — `{r['action']}`" for r in rows] or ["لا توجد سجلات."]
    await ctx.reply("\n".join(lines))


if __name__ == "__main__":
    bot.run(DISCORD_TOKEN)
