require('dotenv').config();
const crypto = require('crypto');
const { Pool } = require('pg');
const {
  Client,
  GatewayIntentBits,
  EmbedBuilder,
  ActionRowBuilder,
  ButtonBuilder,
  ButtonStyle,
  StringSelectMenuBuilder,
  SlashCommandBuilder,
  PermissionFlagsBits,
} = require('discord.js');

// ==================== 1. CONFIG & THEME ====================
function requireEnv(name) {
  const val = process.env[name];
  if (!val || !String(val).trim()) {
    throw new Error(`Missing required environment variable: ${name}`);
  }
  return String(val).trim();
}

function assertSafeIdentifier(name, label) {
  if (!/^[a-zA-Z_][a-zA-Z0-9_]*$/.test(name)) {
    throw new Error(`Unsafe SQL identifier for ${label}: ${name}`);
  }
  return name;
}

const drawPolicyRaw = String(process.env.BATTLE_DRAW_POLICY || 'NO_REWARD').trim().toUpperCase();
const allowedDrawPolicies = new Set(['NO_REWARD', 'REFUND_GIFTS', 'SPLIT_POOL']);

const ENV = {
  discordToken: requireEnv('DISCORD_TOKEN'),
  clientId: (process.env.CLIENT_ID || '').trim(),
  guildId: (process.env.GUILD_ID || '').trim(),
  databaseUrl: requireEnv('DATABASE_URL'),
  wallet: {
    table: assertSafeIdentifier((process.env.WALLET_TABLE || 'users').trim(), 'WALLET_TABLE'),
    idColumn: assertSafeIdentifier((process.env.WALLET_ID_COLUMN || 'user_id').trim(), 'WALLET_ID_COLUMN'),
    balanceColumn: assertSafeIdentifier((process.env.WALLET_BALANCE_COLUMN || 'balance').trim(), 'WALLET_BALANCE_COLUMN'),
  },
  battle: {
    defaultDurationSec: Math.max(30, Number.parseInt(process.env.BATTLE_DEFAULT_DURATION_SEC || '180', 10) || 180),
    winnerShare: Math.min(1, Math.max(0, Number.parseFloat(process.env.BATTLE_WINNER_SHARE || '0.50') || 0.5)),
    drawPolicy: allowedDrawPolicies.has(drawPolicyRaw) ? drawPolicyRaw : 'NO_REWARD',
  },
  adminRoleIds: (process.env.ADMIN_ROLE_IDS || '')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean),
};

const THEME = {
  brandName: 'SUDANSHIP',
  colors: {
    crimson: 0x5a1e2a,
    gold: 0xc9a24d,
    darkBrown: 0x241914,
    win: 0xc9a24d,
    draw: 0x6e5b4f,
    error: 0x7c1d2b,
  },
  accents: { leaf: '🌿', sprout: '🍃', spark: '✦', crown: '👑' },
};

// ==================== 2. DATABASE POOL & SCHEMA ====================
const useSsl = !/localhost|127\.0\.0\.1/.test(ENV.databaseUrl) && process.env.DB_SSL !== 'false';
const pool = new Pool({
  connectionString: ENV.databaseUrl,
  ssl: useSsl ? { rejectUnauthorized: false } : false,
  max: 10,
  idleTimeoutMillis: 30000,
  connectionTimeoutMillis: 10000,
});

pool.on('error', (err) => console.error('[DB Pool Error]', err.message));

async function withTransaction(fn) {
  const client = await pool.connect();
  try {
    await client.query('BEGIN');
    const res = await fn(client);
    await client.query('COMMIT');
    return res;
  } catch (err) {
    try { await client.query('ROLLBACK'); } catch (_) {}
    throw err;
  } finally {
    client.release();
  }
}

const SCHEMA_SQL = `
CREATE TABLE IF NOT EXISTS ${ENV.wallet.table} (
  ${ENV.wallet.idColumn} VARCHAR(32) PRIMARY KEY,
  ${ENV.wallet.balanceColumn} BIGINT NOT NULL DEFAULT 0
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
`;

async function runMigrations() {
  await pool.query(SCHEMA_SQL);
}

// ==================== 3. WALLET & REWARDS ====================
async function getBalance(client, userId) {
  const res = await client.query(
    `SELECT ${ENV.wallet.balanceColumn} AS balance FROM ${ENV.wallet.table} WHERE ${ENV.wallet.idColumn} = $1`,
    [String(userId)]
  );
  return res.rows.length ? BigInt(res.rows[0].balance ?? 0) : 0n;
}

async function recordLedger(client, { idempotencyKey, userId, entryType, amount, refType, refId }) {
  const res = await client.query(
    `INSERT INTO ledger_entries (idempotency_key, user_id, entry_type, amount, ref_type, ref_id)
     VALUES ($1, $2, $3, $4, $5, $6)
     ON CONFLICT (idempotency_key) DO NOTHING
     RETURNING id`,
    [idempotencyKey, String(userId), entryType, amount.toString(), refType || null, refId || null]
  );
  return res.rows.length > 0;
}

async function debitWallet(client, { idempotencyKey, userId, amount, entryType, refType, refId }) {
  const amt = BigInt(amount);
  if (amt <= 0n) throw new Error('Debit amount must be positive');
  const isNew = await recordLedger(client, { idempotencyKey, userId, entryType, amount: -amt, refType, refId });
  if (!isNew) return { applied: false, duplicate: true };

  const updated = await client.query(
    `UPDATE ${ENV.wallet.table}
     SET ${ENV.wallet.balanceColumn} = ${ENV.wallet.balanceColumn} - $1
     WHERE ${ENV.wallet.idColumn} = $2 AND ${ENV.wallet.balanceColumn} >= $1
     RETURNING ${ENV.wallet.balanceColumn} AS balance`,
    [amt.toString(), String(userId)]
  );
  if (!updated.rows.length) throw new Error('INSUFFICIENT_BALANCE');
  return { applied: true, duplicate: false, newBalance: BigInt(updated.rows[0].balance) };
}

async function creditWallet(client, { idempotencyKey, userId, amount, entryType, refType, refId }) {
  const amt = BigInt(amount);
  if (amt <= 0n) throw new Error('Credit amount must be positive');
  const isNew = await recordLedger(client, { idempotencyKey, userId, entryType, amount: amt, refType, refId });
  if (!isNew) return { applied: false, duplicate: true };

  const updated = await client.query(
    `UPDATE ${ENV.wallet.table}
     SET ${ENV.wallet.balanceColumn} = ${ENV.wallet.balanceColumn} + $1
     WHERE ${ENV.wallet.idColumn} = $2
     RETURNING ${ENV.wallet.balanceColumn} AS balance`,
    [amt.toString(), String(userId)]
  );
  if (!updated.rows.length) {
    await client.query(
      `INSERT INTO ${ENV.wallet.table} (${ENV.wallet.idColumn}, ${ENV.wallet.balanceColumn}) VALUES ($1, $2)`,
      [String(userId), amt.toString()]
    );
  }
  return { applied: true, duplicate: false };
}

async function getSetting(key, fallback) {
  const res = await pool.query('SELECT value FROM bot_settings WHERE key = $1', [key]);
  return res.rows.length ? res.rows[0].value : fallback;
}

async function setSetting(key, value) {
  await pool.query(
    `INSERT INTO bot_settings (key, value, updated_at) VALUES ($1, $2, NOW())
     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()`,
    [key, String(value)]
  );
}

async function logAdminAudit(adminId, action, payload = {}) {
  await pool.query(
    'INSERT INTO admin_audit_logs (admin_id, action, payload) VALUES ($1, $2, $3::jsonb)',
    [String(adminId), action, JSON.stringify(payload)]
  );
}

async function settleBattleRewards(client, battle) {
  const locked = (await client.query('SELECT * FROM battles WHERE id = $1 FOR UPDATE', [battle.id])).rows[0];
  if (!locked) return { status: 'NOT_FOUND' };
  if (locked.reward_distributed) return { status: 'ALREADY_DISTRIBUTED', winnerId: locked.winner_id, rewardAmount: 0n };

  const cTotal = BigInt(locked.challenger_total || 0);
  const oTotal = BigInt(locked.opponent_total || 0);
  const shareRes = await client.query("SELECT value FROM bot_settings WHERE key = 'winner_share'");
  const policyRes = await client.query("SELECT value FROM bot_settings WHERE key = 'draw_policy'");

  const winnerShare = Math.min(1, Math.max(0, Number.parseFloat(shareRes.rows[0]?.value ?? ENV.battle.winnerShare) || 0.5));
  const drawPolicyRaw = policyRes.rows[0]?.value ?? ENV.battle.drawPolicy;
  const drawPolicy = allowedDrawPolicies.has(drawPolicyRaw) ? drawPolicyRaw : 'NO_REWARD';

  if (cTotal === oTotal) {
    let refundedCount = 0;
    if (drawPolicy === 'REFUND_GIFTS') {
      const gifts = await client.query('SELECT id, sender_id, total_amount FROM gift_transactions WHERE battle_id = $1', [locked.id]);
      for (const tx of gifts.rows) {
        const amt = BigInt(tx.total_amount || 0);
        if (amt > 0n) {
          await creditWallet(client, {
            idempotencyKey: `draw_refund:${locked.id}:${tx.id}`,
            userId: tx.sender_id,
            amount: amt,
            entryType: 'REFUND',
            refType: 'BATTLE_DRAW',
            refId: String(locked.id),
          });
          refundedCount += 1;
        }
      }
    } else if (drawPolicy === 'SPLIT_POOL' && cTotal > 0n) {
      const splitEach = (cTotal * BigInt(Math.round(winnerShare * 100))) / 200n;
      if (splitEach > 0n) {
        for (const uid of [locked.challenger_id, locked.opponent_id]) {
          await creditWallet(client, {
            idempotencyKey: `draw_split:${locked.id}:${uid}`,
            userId: uid,
            amount: splitEach,
            entryType: 'BATTLE_REWARD',
            refType: 'BATTLE_DRAW',
            refId: String(locked.id),
          });
        }
      }
    }
    await client.query("UPDATE battles SET status = 'DRAW', winner_id = NULL, reward_distributed = TRUE WHERE id = $1", [locked.id]);
    return { status: 'DRAW', drawPolicy, refundedCount, rewardAmount: 0n };
  }

  const winnerId = cTotal > oTotal ? locked.challenger_id : locked.opponent_id;
  const winnerTotal = cTotal > oTotal ? cTotal : oTotal;
  const rewardAmount = (winnerTotal * BigInt(Math.round(winnerShare * 10000))) / 10000n;

  if (rewardAmount > 0n) {
    await creditWallet(client, {
      idempotencyKey: `reward:${locked.id}:${winnerId}`,
      userId: winnerId,
      amount: rewardAmount,
      entryType: 'BATTLE_REWARD',
      refType: 'BATTLE',
      refId: String(locked.id),
    });
  }
  await client.query("UPDATE battles SET status = 'FINISHED', winner_id = $2, reward_distributed = TRUE WHERE id = $1", [locked.id, winnerId]);
  return { status: 'FINISHED', winnerId, rewardAmount };
}

// ==================== 4. BATTLE ENGINE ====================
const activeTimers = new Map();
const lastUiEditAt = new Map();
const pendingUiEdit = new Map();
const pendingGiftDrafts = new Map();
const pendingShopDrafts = new Map();

function buildProgressBar(leftVal, rightVal, length = 14) {
  const l = BigInt(leftVal || 0);
  const r = BigInt(rightVal || 0);
  const total = l + r;
  if (total <= 0n) return '▬'.repeat(length);
  const leftBlocks = Math.max(0, Math.min(length, Number((l * BigInt(length)) / total)));
  return '🟥'.repeat(leftBlocks) + '🟦'.repeat(length - leftBlocks);
}

function formatRemaining(endsAt) {
  const diff = Math.max(0, Math.floor((new Date(endsAt).getTime() - Date.now()) / 1000));
  return `${String(Math.floor(diff / 60)).padStart(2, '0')}:${String(diff % 60).padStart(2, '0')}`;
}

function scheduleBattleEnd(battle, onExpire) {
  const prev = activeTimers.get(battle.id);
  if (prev) clearTimeout(prev);
  const delay = Math.max(0, new Date(battle.ends_at).getTime() - Date.now());
  const timer = setTimeout(async () => {
    activeTimers.delete(battle.id);
    try { await finishBattle(battle.id, onExpire); } catch (e) { console.error(`[Battle End #${battle.id}]`, e.message); }
  }, delay);
  activeTimers.set(battle.id, timer);
}

async function finishBattle(battleId, onFinish) {
  const result = await withTransaction(async (client) => {
    const battle = (await client.query('SELECT * FROM battles WHERE id = $1 FOR UPDATE', [battleId])).rows[0];
    if (!battle) return null;
    if (['FINISHED', 'DRAW', 'CANCELLED'].includes(battle.status)) {
      return { battle, settlement: { status: 'ALREADY_CLOSED' } };
    }
    const settlement = await settleBattleRewards(client, battle);
    const fresh = (await client.query('SELECT * FROM battles WHERE id = $1', [battleId])).rows[0];
    return { battle: fresh, settlement };
  });
  const prev = activeTimers.get(battleId);
  if (prev) { clearTimeout(prev); activeTimers.delete(battleId); }
  if (result && typeof onFinish === 'function') await onFinish(result.battle, result.settlement);
  return result;
}

function scheduleDebouncedUiEdit(battleId, editFn, minIntervalMs = 1700) {
  const now = Date.now();
  const elapsed = now - (lastUiEditAt.get(battleId) || 0);
  if (elapsed >= minIntervalMs && !pendingUiEdit.has(battleId)) {
    lastUiEditAt.set(battleId, now);
    Promise.resolve(editFn()).catch((e) => console.error(`[UI Edit #${battleId}]`, e.message));
    return;
  }
  if (pendingUiEdit.has(battleId)) return;
  const timeout = setTimeout(async () => {
    pendingUiEdit.delete(battleId);
    lastUiEditAt.set(battleId, Date.now());
    try { await editFn(); } catch (e) { console.error(`[UI Edit #${battleId}]`, e.message); }
  }, Math.max(250, minIntervalMs - elapsed));
  pendingUiEdit.set(battleId, timeout);
}

// ==================== 5. DISCORD BOT & UI ====================
function isAdminMember(interaction) {
  if (interaction.memberPermissions?.has(PermissionFlagsBits.Administrator)) return true;
  const roles = interaction.member?.roles?.cache;
  return roles ? ENV.adminRoleIds.some((id) => roles.has(id)) : false;
}

async function buildBattleEmbed(client, battle, settlement = null) {
  const p1 = await client.users.fetch(battle.challenger_id).catch(() => null);
  const p2 = await client.users.fetch(battle.opponent_id).catch(() => null);
  const supportersRes = await pool.query(
    'SELECT recipient_id, sender_id, SUM(total_amount) AS total FROM gift_transactions WHERE battle_id = $1 GROUP BY recipient_id, sender_id ORDER BY total DESC',
    [battle.id]
  );
  const topMap = new Map();
  for (const r of supportersRes.rows) {
    if (!topMap.has(String(r.recipient_id))) topMap.set(String(r.recipient_id), { id: String(r.sender_id), total: BigInt(r.total) });
  }
  const giftCount = Number((await pool.query('SELECT COALESCE(SUM(quantity),0) AS c FROM gift_transactions WHERE battle_id = $1', [battle.id])).rows[0]?.c || 0);
  const cTotal = BigInt(battle.challenger_total || 0);
  const oTotal = BigInt(battle.opponent_total || 0);

  let statusLine = `⏳ المتبقي: **${formatRemaining(battle.ends_at)}**`;
  let color = THEME.colors.crimson;
  if (battle.status === 'PENDING') { statusLine = '📨 بانتظار قبول أو رفض التحدي'; color = THEME.colors.darkBrown; }
  else if (battle.status === 'FINISHED') { color = THEME.colors.win; statusLine = `🏆 الفائز: <@${battle.winner_id}>${settlement?.rewardAmount ? ` • المكافأة: **${Number(settlement.rewardAmount).toLocaleString()}**` : ''}`; }
  else if (battle.status === 'DRAW') { color = THEME.colors.draw; statusLine = `🤝 تعادل (${settlement?.drawPolicy || 'NO_REWARD'})`; }
  else if (battle.status === 'CANCELLED') { statusLine = '❌ تم إلغاء التحدي'; color = THEME.colors.error; }

  const top1 = topMap.get(String(battle.challenger_id));
  const top2 = topMap.get(String(battle.opponent_id));

  const embed = new EmbedBuilder()
    .setColor(color)
    .setTitle(`${THEME.accents.leaf} ${THEME.brandName} | مواجهة #${battle.id} ${THEME.accents.spark}`)
    .setDescription(`${statusLine}\n${buildProgressBar(cTotal, oTotal, 14)}\n🎁 الهدايا: **${giftCount.toLocaleString()}**`)
    .addFields(
      { name: `🟥 ${p1 ? p1.username : battle.challenger_id}`, value: `الدعم: **${cTotal.toLocaleString()}**\nأعلى داعم: ${top1 ? `<@${top1.id}> (${top1.total.toLocaleString()})` : 'لا يوجد'}`, inline: true },
      { name: `🟦 ${p2 ? p2.username : battle.opponent_id}`, value: `الدعم: **${oTotal.toLocaleString()}**\nأعلى داعم: ${top2 ? `<@${top2.id}> (${top2.total.toLocaleString()})` : 'لا يوجد'}`, inline: true }
    )
    .setFooter({ text: `${THEME.brandName} Battle System • ${THEME.accents.sprout}` })
    .setTimestamp();

  if (p1?.displayAvatarURL()) embed.setThumbnail(p1.displayAvatarURL({ size: 256 }));
  if (p2?.displayAvatarURL()) embed.setImage(p2.displayAvatarURL({ size: 512 }));
  return embed;
}

const pendingRows = (id) => [new ActionRowBuilder().addComponents(
  new ButtonBuilder().setCustomId(`battle_accept:${id}`).setLabel('قبول التحدي').setStyle(ButtonStyle.Success),
  new ButtonBuilder().setCustomId(`battle_decline:${id}`).setLabel('رفض التحدي').setStyle(ButtonStyle.Danger)
)];

const activeRows = (id, disabled = false) => [new ActionRowBuilder().addComponents(
  new ButtonBuilder().setCustomId(`battle_gift_btn:${id}`).setLabel('إرسال هدية').setEmoji('🎁').setStyle(ButtonStyle.Primary).setDisabled(disabled),
  new ButtonBuilder().setCustomId(`battle_refresh:${id}`).setLabel('تحديث').setStyle(ButtonStyle.Secondary).setDisabled(disabled)
)];

const COMMANDS = [
  new SlashCommandBuilder().setName('battle').setDescription('تحدي عضو آخر في مواجهة SUDANSHIP')
    .addUserOption((o) => o.setName('opponent').setDescription('العضو').setRequired(true)),
  new SlashCommandBuilder().setName('shop').setDescription('فتح متجر SUDANSHIP ومحفظتك'),
  new SlashCommandBuilder().setName('leaderboard').setDescription('لوحة المتصدرين')
    .addStringOption((o) => o.setName('type').setDescription('النوع').setRequired(true)
      .addChoices(
        { name: 'أكثر فوزاً', value: 'wins' },
        { name: 'أكثر استلاماً للهدايا', value: 'gifts_received' },
        { name: 'أكثر إرسالاً للهدايا', value: 'gifts_sent' },
        { name: 'أعلى مكافآت', value: 'rewards' },
        { name: 'أكثر نشاطاً', value: 'activity' }
      ))
    .addStringOption((o) => o.setName('period').setDescription('الفترة')
      .addChoices(
        { name: 'يومي', value: 'daily' },
        { name: 'أسبوعي', value: 'weekly' },
        { name: 'شهري', value: 'monthly' },
        { name: 'إجمالي', value: 'all' }
      )),
  new SlashCommandBuilder().setName('battle-admin').setDescription('لوحة إدارة المواجهات والهدايا')
    .addSubcommand((s) => s.setName('status').setDescription('تفعيل/إيقاف').addBooleanOption((o) => o.setName('enabled').setDescription('تفعيل').setRequired(true)))
    .addSubcommand((s) => s.setName('duration').setDescription('مدة الجولة بالثواني').addIntegerOption((o) => o.setName('seconds').setDescription('ثواني').setRequired(true)))
    .addSubcommand((s) => s.setName('share').setDescription('نسبة الفائز').addNumberOption((o) => o.setName('ratio').setDescription('0 إلى 1').setRequired(true)))
    .addSubcommand((s) => s.setName('draw-policy').setDescription('سياسة التعادل').addStringOption((o) => o.setName('policy').setDescription('السياسة').setRequired(true)
      .addChoices({ name: 'NO_REWARD', value: 'NO_REWARD' }, { name: 'REFUND_GIFTS', value: 'REFUND_GIFTS' }, { name: 'SPLIT_POOL', value: 'SPLIT_POOL' })))
    .addSubcommand((s) => s.setName('end-battle').setDescription('إنهاء مواجهة').addIntegerOption((o) => o.setName('battle_id').setDescription('رقم').setRequired(true)))
    .addSubcommand((s) => s.setName('add-gift').setDescription('إضافة هدية')
      .addStringOption((o) => o.setName('name').setDescription('الاسم').setRequired(true))
      .addStringOption((o) => o.setName('emoji').setDescription('الإيموجي').setRequired(true))
      .addIntegerOption((o) => o.setName('price').setDescription('السعر').setRequired(true)))
    .addSubcommand((s) => s.setName('add-item').setDescription('إضافة منتج')
      .addStringOption((o) => o.setName('name').setDescription('الاسم').setRequired(true))
      .addIntegerOption((o) => o.setName('price').setDescription('السعر').setRequired(true))
      .addIntegerOption((o) => o.setName('days').setDescription('أيام'))
      .addRoleOption((o) => o.setName('role').setDescription('رتبة'))
      .addBooleanOption((o) => o.setName('approval').setDescription('موافقة الإدارة'))),
].map((c) => c.toJSON());

const client = new Client({ intents: [GatewayIntentBits.Guilds] });

const onBattleFinish = async (battle, settlement) => {
  if (!battle?.channel_id || !battle?.message_id) return;
  const ch = await client.channels.fetch(battle.channel_id).catch(() => null);
  const msg = ch ? await ch.messages.fetch(battle.message_id).catch(() => null) : null;
  if (!msg) return;
  const embed = await buildBattleEmbed(client, battle, settlement);
  await msg.edit({ embeds: [embed], components: activeRows(battle.id, true) }).catch(() => null);
};

client.once('ready', async () => {
  await runMigrations();
  const active = (await pool.query("SELECT * FROM battles WHERE status = 'ACTIVE' ORDER BY id ASC")).rows;
  for (const b of active) {
    if (!b.ends_at || new Date(b.ends_at).getTime() <= Date.now()) await finishBattle(b.id, onBattleFinish);
    else scheduleBattleEnd(b, onBattleFinish);
  }
  console.log(`[SUDANSHIP] Ready. Restored ${active.length} active battle(s).`);

  if (ENV.clientId) {
    if (ENV.guildId) {
      const g = await client.guilds.fetch(ENV.guildId).catch(() => null);
      if (g) await g.commands.set(COMMANDS).catch(() => null);
    } else {
      await client.application.commands.set(COMMANDS).catch(() => null);
    }
  }
});

client.on('interactionCreate', async (interaction) => {
  if (interaction.isChatInputCommand()) {
    const enabled = (await getSetting('system_enabled', 'true')) === 'true';

    if (interaction.commandName === 'battle') {
      if (!enabled) return interaction.reply({ content: 'النظام متوقف حالياً.', ephemeral: true });
      const opponent = interaction.options.getUser('opponent', true);
      if (opponent.id === interaction.user.id) return interaction.reply({ content: 'لا يمكنك تحدي نفسك.', ephemeral: true });
      const duration = Number.parseInt(await getSetting('battle_duration_sec', String(ENV.battle.defaultDurationSec)), 10);

      const created = await withTransaction(async (c) => {
        const busy = await c.query(
          "SELECT id FROM battles WHERE status IN ('PENDING','ACTIVE') AND (challenger_id=$1 OR opponent_id=$1 OR challenger_id=$2 OR opponent_id=$2) LIMIT 1",
          [interaction.user.id, opponent.id]
        );
        if (busy.rows.length) return null;
        return (await c.query(
          "INSERT INTO battles (challenger_id, opponent_id, status, duration_sec) VALUES ($1,$2,'PENDING',$3) RETURNING *",
          [interaction.user.id, opponent.id, duration]
        )).rows[0];
      });
      if (!created) return interaction.reply({ content: 'أحد الطرفين في مواجهة حالياً.', ephemeral: true });
      return interaction.reply({
        content: `<@${opponent.id}> وصلك تحدٍ من <@${interaction.user.id}>!`,
        embeds: [await buildBattleEmbed(client, created)],
        components: pendingRows(created.id),
      });
    }

    if (interaction.commandName === 'shop') {
      const items = (await pool.query('SELECT * FROM shop_items WHERE is_active = TRUE ORDER BY price ASC')).rows;
      const embed = new EmbedBuilder().setColor(THEME.colors.crimson).setTitle(`${THEME.accents.leaf} ${THEME.brandName} SHOP`)
        .setDescription(items.length ? items.slice(0, 12).map((i) => `• **${i.name}** — **${Number(i.price).toLocaleString()}**`).join('\n') : 'المتجر فارغ حالياً.');
      const rows = [new ActionRowBuilder().addComponents(
        new ButtonBuilder().setCustomId('shop_buy_btn:0').setLabel('شراء').setStyle(ButtonStyle.Success),
        new ButtonBuilder().setCustomId('shop_wallet:0').setLabel('محفظتي').setStyle(ButtonStyle.Primary),
        new ButtonBuilder().setCustomId('shop_history:0').setLabel('مشترياتي').setStyle(ButtonStyle.Secondary)
      )];
      return interaction.reply({ embeds: [embed], components: rows, ephemeral: true });
    }

    if (interaction.commandName === 'leaderboard') {
      const type = interaction.options.getString('type', true);
      const period = interaction.options.getString('period') || 'all';
      const interval = period === 'daily' ? "AND created_at >= NOW() - INTERVAL '1 day'"
        : period === 'weekly' ? "AND created_at >= NOW() - INTERVAL '7 days'"
        : period === 'monthly' ? "AND created_at >= NOW() - INTERVAL '30 days'" : '';
      let sql = "SELECT winner_id AS uid, COUNT(*) AS score FROM battles WHERE status='FINISHED' AND winner_id IS NOT NULL GROUP BY winner_id ORDER BY score DESC LIMIT 10";
      if (type === 'gifts_received') sql = `SELECT recipient_id AS uid, COALESCE(SUM(total_amount),0) AS score FROM gift_transactions WHERE 1=1 ${interval} GROUP BY recipient_id ORDER BY score DESC LIMIT 10`;
      else if (type === 'gifts_sent') sql = `SELECT sender_id AS uid, COALESCE(SUM(total_amount),0) AS score FROM gift_transactions WHERE 1=1 ${interval} GROUP BY sender_id ORDER BY score DESC LIMIT 10`;
      else if (type === 'rewards') sql = `SELECT user_id AS uid, COALESCE(SUM(amount),0) AS score FROM ledger_entries WHERE entry_type='BATTLE_REWARD' AND amount>0 ${interval} GROUP BY user_id ORDER BY score DESC LIMIT 10`;
      else if (type === 'activity') sql = "SELECT uid, COUNT(*) AS score FROM (SELECT challenger_id AS uid FROM battles WHERE status IN ('ACTIVE','FINISHED','DRAW') UNION ALL SELECT opponent_id AS uid FROM battles WHERE status IN ('ACTIVE','FINISHED','DRAW')) t GROUP BY uid ORDER BY score DESC LIMIT 10";

      const rows = (await pool.query(sql)).rows;
      const embed = new EmbedBuilder().setColor(THEME.colors.gold).setTitle(`${THEME.accents.crown} المتصدرين (${type} • ${period})`)
        .setDescription(rows.length ? rows.map((r, idx) => `**${idx + 1}.** <@${r.uid}> — **${Number(r.score).toLocaleString()}**`).join('\n') : 'لا توجد بيانات.');
      return interaction.reply({ embeds: [embed] });
    }

    if (interaction.commandName === 'battle-admin') {
      if (!isAdminMember(interaction)) return interaction.reply({ content: 'غير مصرح.', ephemeral: true });
      const sub = interaction.options.getSubcommand();
      if (sub === 'status') { const v = interaction.options.getBoolean('enabled', true); await setSetting('system_enabled', String(v)); await logAdminAudit(interaction.user.id, 'SET_STATUS', { v }); return interaction.reply({ content: `تم ${v ? 'التفعيل' : 'الإيقاف'}.`, ephemeral: true }); }
      if (sub === 'duration') { const s = interaction.options.getInteger('seconds', true); await setSetting('battle_duration_sec', String(s)); return interaction.reply({ content: `المدة: ${s} ثانية.`, ephemeral: true }); }
      if (sub === 'share') { const r = interaction.options.getNumber('ratio', true); await setSetting('winner_share', String(r)); return interaction.reply({ content: `النسبة: ${r}.`, ephemeral: true }); }
      if (sub === 'draw-policy') { const p = interaction.options.getString('policy', true); await setSetting('draw_policy', p); return interaction.reply({ content: `السياسة: ${p}.`, ephemeral: true }); }
      if (sub === 'end-battle') { const id = interaction.options.getInteger('battle_id', true); await finishBattle(id, onBattleFinish); return interaction.reply({ content: `تم إنهاء #${id}.`, ephemeral: true }); }
      if (sub === 'add-gift') {
        const name = interaction.options.getString('name', true);
        const emoji = interaction.options.getString('emoji', true);
        const price = interaction.options.getInteger('price', true);
        await pool.query('INSERT INTO gifts (name, emoji, price, tier) VALUES ($1,$2,$3,$4)', [name, emoji, price, price >= 1000 ? 'EXCLUSIVE' : 'STANDARD']);
        return interaction.reply({ content: `تمت إضافة ${emoji} ${name}.`, ephemeral: true });
      }
      if (sub === 'add-item') {
        const name = interaction.options.getString('name', true);
        const price = interaction.options.getInteger('price', true);
        const days = interaction.options.getInteger('days') || null;
        const role = interaction.options.getRole('role');
        const approval = interaction.options.getBoolean('approval') || false;
        await pool.query('INSERT INTO shop_items (name, category, price, duration_days, role_id, requires_approval) VALUES ($1,$2,$3,$4,$5,$6)', [name, role ? 'ROLE_TEMP' : 'TITLE', price, days, role?.id || null, approval]);
        return interaction.reply({ content: `تمت إضافة ${name}.`, ephemeral: true });
      }
    }
  }

  if (interaction.isButton()) {
    const [action, idStr] = interaction.customId.split(':');
    const id = Number.parseInt(idStr, 10);

    if (action === 'battle_accept') {
      const battle = await withTransaction(async (c) => {
        const row = (await c.query('SELECT * FROM battles WHERE id=$1 FOR UPDATE', [id])).rows[0];
        if (!row || row.status !== 'PENDING' || row.opponent_id !== interaction.user.id) return null;
        const now = new Date();
        const endsAt = new Date(now.getTime() + Number(row.duration_sec) * 1000);
        return (await c.query(
          "UPDATE battles SET status='ACTIVE', started_at=$2, ends_at=$3, channel_id=$4, message_id=$5 WHERE id=$1 RETURNING *",
          [id, now.toISOString(), endsAt.toISOString(), interaction.channelId, interaction.message.id]
        )).rows[0];
      });
      if (!battle) return interaction.reply({ content: 'غير متاح.', ephemeral: true });
      scheduleBattleEnd(battle, onBattleFinish);
      return interaction.update({ content: `🔥 بدأت المواجهة #${battle.id}!`, embeds: [await buildBattleEmbed(client, battle)], components: activeRows(battle.id, false) });
    }

    if (action === 'battle_decline') {
      const row = (await pool.query("UPDATE battles SET status='CANCELLED' WHERE id=$1 AND status='PENDING' AND opponent_id=$2 RETURNING *", [id, interaction.user.id])).rows[0];
      if (!row) return interaction.reply({ content: 'غير متاح.', ephemeral: true });
      return interaction.update({ content: 'تم رفض التحدي.', embeds: [await buildBattleEmbed(client, row)], components: [] });
    }

    if (action === 'battle_refresh') {
      const row = (await pool.query('SELECT * FROM battles WHERE id=$1', [id])).rows[0];
      if (!row) return interaction.reply({ content: 'غير موجودة.', ephemeral: true });
      return interaction.update({ embeds: [await buildBattleEmbed(client, row)] });
    }

    if (action === 'battle_gift_btn') {
      const battle = (await pool.query('SELECT * FROM battles WHERE id=$1', [id])).rows[0];
      if (!battle || battle.status !== 'ACTIVE') return interaction.reply({ content: 'المواجهة غير نشطة.', ephemeral: true });
      const gifts = (await pool.query('SELECT * FROM gifts WHERE is_active=TRUE ORDER BY price ASC LIMIT 25')).rows;
      const gMenu = new StringSelectMenuBuilder().setCustomId(`gift_select:${id}`).setPlaceholder('اختر الهدية').addOptions(gifts.map((g) => ({ label: `${g.name} (${Number(g.price).toLocaleString()})`, emoji: g.emoji, value: String(g.id) })));
      const tMenu = new StringSelectMenuBuilder().setCustomId(`gift_target:${id}`).setPlaceholder('اختر المتنافس').addOptions({ label: 'المتنافس الأول', value: battle.challenger_id }, { label: 'المتنافس الثاني', value: battle.opponent_id });
      return interaction.reply({ components: [new ActionRowBuilder().addComponents(gMenu), new ActionRowBuilder().addComponents(tMenu)], ephemeral: true });
    }

    if (action === 'gift_confirm') {
      const draft = pendingGiftDrafts.get(interaction.user.id);
      pendingGiftDrafts.delete(interaction.user.id);
      if (!draft) return interaction.reply({ content: 'انتهت المهلة.', ephemeral: true });

      const sent = await withTransaction(async (c) => {
        const battle = (await c.query('SELECT * FROM battles WHERE id=$1 FOR UPDATE', [draft.battleId])).rows[0];
        if (!battle || battle.status !== 'ACTIVE' || new Date(battle.ends_at).getTime() <= Date.now()) return { ok: false, reason: 'INACTIVE' };
        const gift = (await c.query('SELECT * FROM gifts WHERE id=$1 AND is_active=TRUE', [draft.giftId])).rows[0];
        if (!gift) return { ok: false, reason: 'NO_GIFT' };
        const total = BigInt(gift.price);
        const key = `gift:${draft.battleId}:${crypto.randomUUID()}`;
        let debit;
        try { debit = await debitWallet(c, { idempotencyKey: key, userId: interaction.user.id, amount: total, entryType: 'GIFT_SEND', refType: 'BATTLE', refId: String(draft.battleId) }); }
        catch (e) { if (e.message === 'INSUFFICIENT_BALANCE') return { ok: false, reason: 'NO_BALANCE' }; throw e; }
        await c.query('INSERT INTO gift_transactions (idempotency_key, battle_id, sender_id, recipient_id, gift_id, quantity, unit_price, total_amount) VALUES ($1,$2,$3,$4,$5,1,$6,$7)', [key, draft.battleId, interaction.user.id, draft.recipientId, gift.id, gift.price, total.toString()]);
        const isC = draft.recipientId === battle.challenger_id;
        const updated = (await c.query('UPDATE battles SET challenger_total=challenger_total+$2, opponent_total=opponent_total+$3 WHERE id=$1 RETURNING *', [draft.battleId, isC ? total.toString() : '0', !isC ? total.toString() : '0'])).rows[0];
        return { ok: true, battle: updated, gift, balance: debit.newBalance };
      });

      if (!sent.ok) return interaction.update({ content: sent.reason === 'NO_BALANCE' ? 'رصيدك غير كافٍ.' : 'تعذر الإرسال.', components: [] });
      scheduleDebouncedUiEdit(sent.battle.id, async () => {
        const ch = await client.channels.fetch(sent.battle.channel_id).catch(() => null);
        const msg = ch ? await ch.messages.fetch(sent.battle.message_id).catch(() => null) : null;
        if (msg) await msg.edit({ embeds: [await buildBattleEmbed(client, sent.battle)], components: activeRows(sent.battle.id, false) });
      });
      return interaction.update({ content: `✅ تم إرسال ${sent.gift.emoji} **${sent.gift.name}**! رصيدك: **${Number(sent.balance).toLocaleString()}**`, components: [] });
    }

    if (action === 'gift_cancel') { pendingGiftDrafts.delete(interaction.user.id); pendingShopDrafts.delete(interaction.user.id); return interaction.update({ content: 'تم الإلغاء.', components: [] }); }

    if (action === 'shop_wallet') {
      const bal = await withTransaction((c) => getBalance(c, interaction.user.id));
      return interaction.reply({ content: `💼 رصيدك الحالي: **${bal.toLocaleString()}**`, ephemeral: true });
    }

    if (action === 'shop_history') {
      const rows = (await pool.query('SELECT p.status, p.price_paid, s.name FROM shop_purchases p LEFT JOIN shop_items s ON s.id=p.item_id WHERE p.user_id=$1 ORDER BY p.id DESC LIMIT 10', [interaction.user.id])).rows;
      return interaction.reply({ content: rows.length ? rows.map((r) => `• **${r.name || 'منتج'}** — ${Number(r.price_paid).toLocaleString()} (${r.status})`).join('\n') : 'لا توجد مشتريات.', ephemeral: true });
    }

    if (action === 'shop_buy_btn') {
      const items = (await pool.query('SELECT * FROM shop_items WHERE is_active=TRUE ORDER BY price ASC LIMIT 25')).rows;
      if (!items.length) return interaction.reply({ content: 'المتجر فارغ.', ephemeral: true });
      const menu = new StringSelectMenuBuilder().setCustomId('shop_select_item').setPlaceholder('اختر المنتج').addOptions(items.map((i) => ({ label: `${i.name} (${Number(i.price).toLocaleString()})`, value: String(i.id) })));
      return interaction.reply({ components: [new ActionRowBuilder().addComponents(menu)], ephemeral: true });
    }

    if (action === 'shop_confirm') {
      const draft = pendingShopDrafts.get(interaction.user.id);
      pendingShopDrafts.delete(interaction.user.id);
      if (!draft) return interaction.reply({ content: 'انتهت المهلة.', ephemeral: true });
      const res = await withTransaction(async (c) => {
        const item = (await c.query('SELECT * FROM shop_items WHERE id=$1 AND is_active=TRUE', [draft.itemId])).rows[0];
        if (!item) return { ok: false };
        const price = BigInt(item.price);
        const key = `shop:${interaction.user.id}:${crypto.randomUUID()}`;
        let debit;
        try { debit = await debitWallet(c, { idempotencyKey: key, userId: interaction.user.id, amount: price, entryType: 'SHOP_BUY', refType: 'SHOP_ITEM', refId: String(item.id) }); }
        catch (e) { if (e.message === 'INSUFFICIENT_BALANCE') return { ok: false, reason: 'NO_BALANCE' }; throw e; }
        const status = item.requires_approval ? 'PENDING_APPROVAL' : 'COMPLETED';
        const exp = item.duration_days ? new Date(Date.now() + Number(item.duration_days) * 86400000).toISOString() : null;
        await c.query('INSERT INTO shop_purchases (idempotency_key, user_id, item_id, price_paid, status, expires_at) VALUES ($1,$2,$3,$4,$5,$6)', [key, interaction.user.id, item.id, price.toString(), status, exp]);
        if (!item.requires_approval && item.role_id && interaction.guild) {
          const m = await interaction.guild.members.fetch(interaction.user.id).catch(() => null);
          if (m) await m.roles.add(item.role_id).catch(() => null);
        }
        return { ok: true, item, status, balance: debit.newBalance };
      });
      if (!res.ok) return interaction.update({ content: res.reason === 'NO_BALANCE' ? 'رصيدك غير كافٍ.' : 'تعذر الشراء.', components: [] });
      return interaction.update({ content: `✅ تم شراء **${res.item.name}** (${res.status})! رصيدك: **${Number(res.balance).toLocaleString()}**`, components: [] });
    }
  }

  if (interaction.isStringSelectMenu()) {
    const [action, idStr] = interaction.customId.split(':');
    if (action === 'gift_select' || action === 'gift_target') {
      const cur = pendingGiftDrafts.get(interaction.user.id) || { battleId: Number.parseInt(idStr, 10) };
      if (action === 'gift_select') cur.giftId = Number.parseInt(interaction.values[0], 10);
      if (action === 'gift_target') cur.recipientId = interaction.values[0];
      pendingGiftDrafts.set(interaction.user.id, cur);
      if (cur.giftId && cur.recipientId) {
        const g = (await pool.query('SELECT * FROM gifts WHERE id=$1', [cur.giftId])).rows[0];
        return interaction.update({
          content: `تأكيد إرسال ${g.emoji} **${g.name}** (${Number(g.price).toLocaleString()}) إلى <@${cur.recipientId}>؟`,
          components: [new ActionRowBuilder().addComponents(
            new ButtonBuilder().setCustomId('gift_confirm:1').setLabel('تأكيد').setStyle(ButtonStyle.Success),
            new ButtonBuilder().setCustomId('gift_cancel:1').setLabel('إلغاء').setStyle(ButtonStyle.Secondary)
          )],
        });
      }
      return interaction.deferUpdate();
    }
    if (interaction.customId === 'shop_select_item') {
      const item = (await pool.query('SELECT * FROM shop_items WHERE id=$1', [Number.parseInt(interaction.values[0], 10)])).rows[0];
      if (!item) return interaction.update({ content: 'غير متاح.', components: [] });
      pendingShopDrafts.set(interaction.user.id, { itemId: item.id });
      return interaction.update({
        content: `تأكيد شراء **${item.name}** بسعر **${Number(item.price).toLocaleString()}**؟`,
        components: [new ActionRowBuilder().addComponents(
          new ButtonBuilder().setCustomId('shop_confirm:1').setLabel('تأكيد').setStyle(ButtonStyle.Success),
          new ButtonBuilder().setCustomId('gift_cancel:1').setLabel('إلغاء').setStyle(ButtonStyle.Secondary)
        )],
      });
    }
  }
});

client.login(ENV.discordToken).catch((err) => {
  console.error('[Login Error]', err.message);
  process.exit(1);
});
