import asyncio
import os
import time
import traceback
from typing import Dict, List, Optional, Tuple

import asyncpg
import discord
from discord.ext import commands, tasks

PREFIX = "&"
DEFAULT_BATTLE_DURATION = 300  # 5 minutes in seconds
VOICE_REWARD_INTERVAL = 3600  # 1 hour in seconds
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

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True
intents.voice_states = True


class SudanshipBot(commands.Bot):
    def __init__(self) -> None:
        super().__init__(command_prefix=PREFIX, intents=intents, help_command=None)
        self.db: Optional[asyncpg.Pool] = None
        self.active_battles: Dict[int, dict] = {}
        self.busy_players: Dict[int, int] = {}  # user_id -> guild_id
        self.random_queue: List[Tuple[int, int, int]] = []  # (user_id, guild_id, channel_id)
        self.voice_join_times: Dict[Tuple[int, int], float] = {}
        self.views_registered = False

    async def setup_hook(self) -> None:
        dsn = os.getenv("DATABASE_URL", "").strip()
        if not dsn:
            raise RuntimeError("DATABASE_URL environment variable is missing.")

        self.db = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=10)
        await init_db(self.db)

        if not self.views_registered:
            from views_admin import AdminPanelView
            from views_battle import ActiveBattleView, BattleInviteView, BattlePanelView
            from views_shop import ShopPanelView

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
# Database Schema & Seed
# ==============================================================================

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

            CREATE TABLE IF NOT EXISTS shop_items (
                item_key TEXT PRIMARY KEY,
                emoji TEXT NOT NULL,
                name TEXT NOT NULL,
                price BIGINT NOT NULL,
                active BOOLEAN NOT NULL DEFAULT TRUE,
                sort_order INT NOT NULL DEFAULT 0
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
                leaderboard_channel_id BIGINT,
                battle_duration_sec INT NOT NULL DEFAULT 300,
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
            """
        )

        # Upgrade legacy shop_items schema if item_key is missing
        await conn.execute(
            """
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
            """
        )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS shop_items (
                item_key TEXT PRIMARY KEY,
                emoji TEXT NOT NULL,
                name TEXT NOT NULL,
                price BIGINT NOT NULL,
                active BOOLEAN NOT NULL DEFAULT TRUE,
                sort_order INT NOT NULL DEFAULT 0
            );
            """
        )

        for idx, (key, emoji, name, price) in enumerate(DEFAULT_GIFTS):
            await conn.execute(
                """
                INSERT INTO shop_items (item_key, emoji, name, price, active, sort_order)
                VALUES ($1, $2, $3, $4, TRUE, $5)
                ON CONFLICT (item_key) DO NOTHING
                """,
                key,
                emoji,
                name,
                price,
                idx,
            )


async def ensure_user(conn: asyncpg.Connection, user_id: int) -> None:
    await conn.execute("INSERT INTO users (user_id) VALUES ($1) ON CONFLICT (user_id) DO NOTHING", user_id)


async def get_guild_config(guild_id: int) -> dict:
    assert bot.db is not None
    async with bot.db.acquire() as conn:
        await conn.execute(
            "INSERT INTO guild_config (guild_id, battle_duration_sec) VALUES ($1, $2) ON CONFLICT (guild_id) DO NOTHING",
            guild_id,
            DEFAULT_BATTLE_DURATION,
        )
        row = await conn.fetchrow("SELECT * FROM guild_config WHERE guild_id = $1", guild_id)
        return dict(row)


async def set_guild_field(guild_id: int, field: str, value) -> None:
    assert bot.db is not None
    allowed = {
        "battle_announce_channel_id",
        "tx_log_channel_id",
        "shop_log_channel_id",
        "leaderboard_channel_id",
        "battle_duration_sec",
    }
    if field not in allowed:
        return
    async with bot.db.acquire() as conn:
        await conn.execute(
            f"""
            INSERT INTO guild_config (guild_id, {field})
            VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET {field} = EXCLUDED.{field}, updated_at = NOW()
            """,
            guild_id,
            value,
        )


async def send_tx_log(guild_id: int, title: str, description: str, shop: bool = False) -> None:
    cfg = await get_guild_config(guild_id)
    ch_id = cfg.get("shop_log_channel_id") if shop else cfg.get("tx_log_channel_id")
    if not ch_id:
        return
    ch = bot.get_channel(ch_id)
    if isinstance(ch, discord.TextChannel):
        embed = discord.Embed(
            title=title,
            description=description,
            color=discord.Color.gold() if shop else discord.Color.dark_theme(),
        )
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
    async with bot.db.acquire() as conn:
        async with conn.transaction():
            await ensure_user(conn, target_id)
            reward_inc = max(0, amount) if count_as_reward else 0
            row = await conn.fetchrow(
                """
                UPDATE users
                SET balance = GREATEST(0, balance + $2),
                    total_rewards = total_rewards + $3,
                    weekly_score = weekly_score + $3,
                    updated_at = NOW()
                WHERE user_id = $1
                RETURNING balance
                """,
                target_id,
                amount,
                reward_inc,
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
            "💳 سجل المعاملات",
            f"**النوع:** `{entry_type}`\n**العضو:** <@{target_id}>\n**المبلغ:** `{amount:+,}`\n**الرصيد الحالي:** `{new_balance:,}`\n**التفاصيل:** {details}",
            shop=False,
        )
    return new_balance


async def reset_user_account(target_id: int, guild_id: int, actor_id: int) -> None:
    assert bot.db is not None
    async with bot.db.acquire() as conn:
        async with conn.transaction():
            await ensure_user(conn, target_id)
            await conn.execute(
                """
                UPDATE users
                SET balance = 0, wins = 0, draws = 0, battles_played = 0,
                    gifts_received = 0, gifts_sent = 0, total_rewards = 0, weekly_score = 0,
                    updated_at = NOW()
                WHERE user_id = $1
                """,
                target_id,
            )
            await conn.execute("DELETE FROM user_inventory WHERE user_id = $1", target_id)
            await conn.execute(
                """
                INSERT INTO ledger (guild_id, actor_id, target_id, entry_type, amount, details)
                VALUES ($1, $2, $3, 'RESET', 0, 'تصفير حساب ومخزون إداري')
                """,
                guild_id,
                actor_id,
                target_id,
            )
    await send_tx_log(guild_id, "🧹 تصفير حساب", f"تم تصفير رصيد ومخزون <@{target_id}> بواسطة <@{actor_id}>.")


# ==============================================================================
# Battle Restoration & Background Loops
# ==============================================================================

async def restore_active_battles(client: SudanshipBot) -> None:
    assert client.db is not None
    async with client.db.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM battles WHERE status = 'active'")
    now = time.time()
    for r in rows:
        battle = {
            "battle_id": r["battle_id"],
            "guild_id": r["guild_id"],
            "channel_id": r["channel_id"],
            "message_id": r["message_id"],
            "mode": r["mode"],
            "team_a": list(r["team_a"]),
            "team_b": list(r["team_b"]),
            "score_a": int(r["score_a"]),
            "score_b": int(r["score_b"]),
            "reward_claimed": bool(r["reward_claimed"]),
            "ends_at": float(r["ends_at"]),
        }
        if battle["ends_at"] > now:
            client.active_battles[r["guild_id"]] = battle
            for uid in set(battle["team_a"] + battle["team_b"]):
                client.busy_players[uid] = r["guild_id"]
        else:
            from views_battle import finish_battle

            client.active_battles[r["guild_id"]] = battle
            await finish_battle(r["guild_id"], forced=False)


@tasks.loop(seconds=5)
async def battle_tick() -> None:
    from views_battle import finish_battle

    now = time.time()
    expired = [gid for gid, b in bot.active_battles.items() if now >= b["ends_at"]]
    for gid in expired:
        try:
            await finish_battle(gid, forced=False)
        except Exception as e:
            print(f"[SUDANSHIP] finish_battle error ({gid}): {e}")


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
                if now - joined >= VOICE_REWARD_INTERVAL:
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
    print(f"[SUDANSHIP] Online as {bot.user}")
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
        await ctx.send("❌ هذا الأمر مخصص للأدمن (`Administrator`) فقط.", delete_after=10)
        return
    if isinstance(error, commands.CommandNotFound):
        return
    print(f"[SUDANSHIP] Command error: {error}")
    traceback.print_exc()


@bot.command(name="لوحه", aliases=["لوحة"])
@commands.has_permissions(administrator=True)
async def panel_cmd(ctx: commands.Context, *, kind: str = "مواجهة") -> None:
    from graphics import image_to_discord_file, open_template
    from views_admin import AdminPanelView
    from views_battle import BattlePanelView

    if "تحكم" in kind or "اداره" in kind or "إدارة" in kind:
        await ctx.send(content="🛡️ **لوحة تحكم الإدارة — SUDANSHIP**", view=AdminPanelView())
        return
    file = image_to_discord_file(open_template("battle_panel", (1400, 320)), "battle_panel.jpg")
    await ctx.send(file=file, view=BattlePanelView())


@bot.command(name="متجر")
async def shop_cmd(ctx: commands.Context) -> None:
    from graphics import image_to_discord_file, open_template
    from views_shop import ShopPanelView

    file = image_to_discord_file(open_template("shop_panel", (1400, 320)), "shop_panel.jpg")
    await ctx.send(file=file, view=ShopPanelView())


@bot.command(name="ليدبورد", aliases=["ليدربورد"])
async def leaderboard_cmd(ctx: commands.Context) -> None:
    assert ctx.guild is not None
    from graphics import render_leaderboard_card

    await set_guild_field(ctx.guild.id, "leaderboard_channel_id", ctx.channel.id)
    card = await render_leaderboard_card(ctx.guild)
    await ctx.send(file=card)


@bot.command(name="اعلن")
@commands.has_permissions(administrator=True)
async def announce_cmd(ctx: commands.Context, *, kind: str = "مواجهة") -> None:
    assert ctx.guild is not None
    await set_guild_field(ctx.guild.id, "battle_announce_channel_id", ctx.channel.id)
    await ctx.send(f"✅ تم اعتماد هذه القناة لإعلانات ({kind}).")


@bot.command(name="لوق")
@commands.has_permissions(administrator=True)
async def log_cmd(ctx: commands.Context, *, kind: str = "معاملات") -> None:
    assert ctx.guild is not None
    if "شراء" in kind:
        await set_guild_field(ctx.guild.id, "shop_log_channel_id", ctx.channel.id)
        await ctx.send("✅ تم اعتماد هذه القناة للوق معاملات الشراء.")
    else:
        await set_guild_field(ctx.guild.id, "tx_log_channel_id", ctx.channel.id)
        await ctx.send("✅ تم اعتماد هذه القناة للوق المعاملات.")


@bot.command(name="سجل")
async def history_cmd(ctx: commands.Context, limit: int = 8) -> None:
    assert ctx.guild is not None and bot.db is not None
    limit = max(1, min(limit, 15))
    async with bot.db.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM battle_history WHERE guild_id = $1 ORDER BY id DESC LIMIT $2",
            ctx.guild.id,
            limit,
        )
    if not rows:
        await ctx.send("📜 لا توجد مواجهات مسجلة في السجل بعد.")
        return

    embed = discord.Embed(title="📜 سجل المواجهات — SUDANSHIP", color=discord.Color.gold())
    for r in rows:
        a_txt = " ".join(f"<@{u}>" for u in r["team_a"])
        b_txt = " ".join(f"<@{u}>" for u in r["team_b"])
        outcome_ar = "تعادل" if r["outcome"] == "DRAW" else f"فوز الفريق {r['outcome']}"
        embed.add_field(
            name=f"`{r['battle_id']}` • {outcome_ar}",
            value=f"{a_txt} (`{r['score_a']:,}`) **VS** {b_txt} (`{r['score_b']:,}`)\nمكافأة الفائز: `{r['reward_amount']:,}`",
            inline=False,
        )
    await ctx.send(embed=embed)


@bot.command(name="اداره", aliases=["إدارة"])
@commands.has_permissions(administrator=True)
async def admin_cmd(ctx: commands.Context) -> None:
    from views_admin import AdminPanelView

    await ctx.send(content="🛡️ **لوحة تحكم الإدارة — SUDANSHIP**", view=AdminPanelView())


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("DISCORD_TOKEN environment variable is missing.")
    bot.run(token)
