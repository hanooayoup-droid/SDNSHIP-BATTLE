const {
  EmbedBuilder,
  ActionRowBuilder,
  ButtonBuilder,
  ButtonStyle,
  StringSelectMenuBuilder,
  SlashCommandBuilder,
  PermissionFlagsBits,
} = require('discord.js');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');

const env = require('./config/env');
const theme = require('./config/theme');
const { pool, withTransaction } = require('./db/pool');
const { getBalance, debitWallet, creditWallet } = require('./services/walletBridge');
const {
  buildProgressBar,
  formatRemaining,
  createChallenge,
  acceptChallenge,
  declineChallenge,
  finishBattle,
  sendBattleGift,
  recoverActiveBattles,
  scheduleDebouncedUiEdit,
} = require('./services/battleEngine');

const pendingGiftDrafts = new Map();
const pendingShopDrafts = new Map();

function isAdminMember(interaction) {
  if (interaction.memberPermissions?.has(PermissionFlagsBits.Administrator)) {
    return true;
  }
  if (!env.adminRoleIds.length) return false;
  const roles = interaction.member?.roles?.cache;
  if (!roles) return false;
  return env.adminRoleIds.some((roleId) => roles.has(roleId));
}

async function runMigrations() {
  const migrationPath = path.join(__dirname, 'db/migrations/001_battle_gifts.sql');
  if (!fs.existsSync(migrationPath)) return;
  const sql = fs.readFileSync(migrationPath, 'utf8');
  await pool.query(sql);
}

async function getSetting(key, fallback) {
  const res = await pool.query('SELECT value FROM bot_settings WHERE key = $1', [key]);
  return res.rows.length ? res.rows[0].value : fallback;
}

async function setSetting(key, value) {
  await pool.query(
    `INSERT INTO bot_settings (key, value, updated_at)
     VALUES ($1, $2, NOW())
     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()`,
    [key, String(value)]
  );
}

async function logAdminAudit(adminId, action, payload = {}) {
  await pool.query(
    `INSERT INTO admin_audit_logs (admin_id, action, payload)
     VALUES ($1, $2, $3::jsonb)`,
    [String(adminId), action, JSON.stringify(payload)]
  );
}

async function listActiveGifts() {
  const res = await pool.query(
    'SELECT * FROM gifts WHERE is_active = TRUE ORDER BY price ASC, id ASC'
  );
  return res.rows;
}

async function listAllGifts() {
  const res = await pool.query('SELECT * FROM gifts ORDER BY price ASC, id ASC');
  return res.rows;
}

async function listShopItems(onlyActive = true) {
  const sql = onlyActive
    ? 'SELECT * FROM shop_items WHERE is_active = TRUE ORDER BY price ASC, id ASC'
    : 'SELECT * FROM shop_items ORDER BY price ASC, id ASC';
  const res = await pool.query(sql);
  return res.rows;
}

async function getTopSupporters(battleId) {
  const res = await pool.query(
    `SELECT recipient_id, sender_id, SUM(total_amount) AS total
     FROM gift_transactions
     WHERE battle_id = $1
     GROUP BY recipient_id, sender_id
     ORDER BY total DESC`,
    [battleId]
  );
  const topByRecipient = new Map();
  for (const row of res.rows) {
    if (!topByRecipient.has(String(row.recipient_id))) {
      topByRecipient.set(String(row.recipient_id), {
        senderId: String(row.sender_id),
        total: BigInt(row.total),
      });
    }
  }
  return topByRecipient;
}

async function getGiftStats(battleId) {
  const res = await pool.query(
    `SELECT COALESCE(SUM(quantity), 0) AS total_count
     FROM gift_transactions
     WHERE battle_id = $1`,
    [battleId]
  );
  return Number(res.rows[0]?.total_count || 0);
}

async function buildBattleEmbed(client, battle, settlement = null) {
  const p1 = await client.users.fetch(battle.challenger_id).catch(() => null);
  const p2 = await client.users.fetch(battle.opponent_id).catch(() => null);
  const p1Name = p1 ? p1.username : `<@${battle.challenger_id}>`;
  const p2Name = p2 ? p2.username : `<@${battle.opponent_id}>`;

  const topSupporters = await getTopSupporters(battle.id);
  const top1 = topSupporters.get(String(battle.challenger_id));
  const top2 = topSupporters.get(String(battle.opponent_id));
  const giftCount = await getGiftStats(battle.id);

  const cTotal = BigInt(battle.challenger_total || 0);
  const oTotal = BigInt(battle.opponent_total || 0);
  const bar = buildProgressBar(cTotal, oTotal, 14);

  let statusLine = `⏳ المتبقي: **${formatRemaining(battle.ends_at)}**`;
  let color = theme.colors.crimson;

  if (battle.status === 'PENDING') {
    statusLine = '📨 بانتظار قبول أو رفض التحدي';
    color = theme.colors.darkBrown;
  } else if (battle.status === 'FINISHED') {
    color = theme.colors.win;
    const rewardText = settlement?.rewardAmount
      ? ` • المكافأة: **${Number(settlement.rewardAmount).toLocaleString()}**`
      : '';
    statusLine = `🏆 انتهت الجولة — الفائز: <@${battle.winner_id}>${rewardText}`;
  } else if (battle.status === 'DRAW') {
    color = theme.colors.draw;
    statusLine = `🤝 انتهت الجولة بالتعادل (${settlement?.drawPolicy || 'NO_REWARD'})`;
  } else if (battle.status === 'CANCELLED') {
    statusLine = '❌ تم إلغاء التحدي';
    color = theme.colors.error;
  }

  const embed = new EmbedBuilder()
    .setColor(color)
    .setTitle(`${theme.accents.leaf} ${theme.brandName} | مواجهة #${battle.id} ${theme.accents.spark}`)
    .setDescription(
      `${statusLine}\n` +
        `${bar}\n` +
        `🎁 إجمالي الهدايا المستلمة: **${giftCount.toLocaleString()}**`
    )
    .addFields(
      {
        name: `🟥 ${p1Name}`,
        value:
          `الدعم: **${cTotal.toLocaleString()}**\n` +
          `أعلى داعم: ${top1 ? `<@${top1.senderId}> (${top1.total.toLocaleString()})` : 'لا يوجد'}`,
        inline: true,
      },
      {
        name: `🟦 ${p2Name}`,
        value:
          `الدعم: **${oTotal.toLocaleString()}**\n` +
          `أعلى داعم: ${top2 ? `<@${top2.senderId}> (${top2.total.toLocaleString()})` : 'لا يوجد'}`,
        inline: true,
      }
    )
    .setFooter({ text: `${theme.brandName} Battle System • ${theme.accents.sprout}` })
    .setTimestamp();

  if (p1?.displayAvatarURL()) {
    embed.setThumbnail(p1.displayAvatarURL({ size: 256 }));
  }
  if (p2?.displayAvatarURL()) {
    embed.setImage(p2.displayAvatarURL({ size: 512 }));
  }

  return embed;
}

function buildPendingBattleRows(battleId) {
  return [
    new ActionRowBuilder().addComponents(
      new ButtonBuilder()
        .setCustomId(`battle_accept:${battleId}`)
        .setLabel('قبول التحدي')
        .setStyle(ButtonStyle.Success),
      new ButtonBuilder()
        .setCustomId(`battle_decline:${battleId}`)
        .setLabel('رفض التحدي')
        .setStyle(ButtonStyle.Danger)
    ),
  ];
}

function buildActiveBattleRows(battleId, disabled = false) {
  return [
    new ActionRowBuilder().addComponents(
      new ButtonBuilder()
        .setCustomId(`battle_gift_btn:${battleId}`)
        .setLabel('إرسال هدية')
        .setEmoji('🎁')
        .setStyle(ButtonStyle.Primary)
        .setDisabled(disabled),
      new ButtonBuilder()
        .setCustomId(`battle_refresh:${battleId}`)
        .setLabel('تحديث')
        .setStyle(ButtonStyle.Secondary)
        .setDisabled(disabled)
    ),
  ];
}

async function purchaseShopItem({ guild, userId, itemId }) {
  const txUuid = crypto.randomUUID();
  return withTransaction(async (client) => {
    const itemRes = await client.query('SELECT * FROM shop_items WHERE id = $1 AND is_active = TRUE', [itemId]);
    const item = itemRes.rows[0];
    if (!item) return { ok: false, reason: 'ITEM_UNAVAILABLE' };

    const price = BigInt(item.price);
    const idempotencyKey = `shop:${userId}:${txUuid}`;

    let debit;
    try {
      debit = await debitWallet(client, {
        idempotencyKey,
        userId,
        amount: price,
        entryType: 'SHOP_BUY',
        refType: 'SHOP_ITEM',
        refId: String(item.id),
      });
    } catch (err) {
      if (err.message === 'INSUFFICIENT_BALANCE') {
        return { ok: false, reason: 'INSUFFICIENT_BALANCE' };
      }
      throw err;
    }

    if (!debit.applied) return { ok: false, reason: 'DUPLICATE_TX' };

    const expiresAt = item.duration_days
      ? new Date(Date.now() + Number(item.duration_days) * 86400000).toISOString()
      : null;

    const status = item.requires_approval ? 'PENDING_APPROVAL' : 'COMPLETED';

    const purchaseRes = await client.query(
      `INSERT INTO shop_purchases
         (idempotency_key, user_id, item_id, price_paid, status, expires_at)
       VALUES ($1, $2, $3, $4, $5, $6)
       RETURNING *`,
      [idempotencyKey, String(userId), item.id, price.toString(), status, expiresAt]
    );

    if (!item.requires_approval && item.role_id && guild) {
      const member = await guild.members.fetch(String(userId)).catch(() => null);
      if (member) {
        await member.roles.add(String(item.role_id)).catch(() => null);
      }
    }

    return {
      ok: true,
      item,
      purchase: purchaseRes.rows[0],
      newBalance: debit.newBalance,
    };
  });
}

async function getWalletSummary(userId) {
  const balance = await withTransaction((client) => getBalance(client, userId));
  const statsRes = await pool.query(
    `SELECT
       COALESCE(SUM(CASE WHEN amount < 0 THEN ABS(amount) ELSE 0 END), 0) AS total_spent,
       COALESCE(SUM(CASE WHEN entry_type = 'BATTLE_REWARD' AND amount > 0 THEN amount ELSE 0 END), 0) AS total_rewards
     FROM ledger_entries
     WHERE user_id = $1`,
    [String(userId)]
  );
  const giftsRes = await pool.query(
    `SELECT COALESCE(SUM(total_amount), 0) AS total_gifts_received
     FROM gift_transactions
     WHERE recipient_id = $1`,
    [String(userId)]
  );
  const recentRes = await pool.query(
    `SELECT entry_type, amount, created_at
     FROM ledger_entries
     WHERE user_id = $1
     ORDER BY id DESC
     LIMIT 5`,
    [String(userId)]
  );

  return {
    balance: BigInt(balance),
    totalSpent: BigInt(statsRes.rows[0]?.total_spent || 0),
    totalRewards: BigInt(statsRes.rows[0]?.total_rewards || 0),
    totalGiftsReceived: BigInt(giftsRes.rows[0]?.total_gifts_received || 0),
    recent: recentRes.rows,
  };
}

async function getLeaderboard(type, period) {
  let intervalSql = '';
  if (period === 'daily') intervalSql = "AND created_at >= NOW() - INTERVAL '1 day'";
  else if (period === 'weekly') intervalSql = "AND created_at >= NOW() - INTERVAL '7 days'";
  else if (period === 'monthly') intervalSql = "AND created_at >= NOW() - INTERVAL '30 days'";

  if (type === 'wins') {
    const res = await pool.query(
      `SELECT winner_id AS user_id, COUNT(*) AS score
       FROM battles
       WHERE status = 'FINISHED' AND winner_id IS NOT NULL ${intervalSql.replace('created_at', 'ends_at')}
       GROUP BY winner_id ORDER BY score DESC LIMIT 10`
    );
    return res.rows;
  }
  if (type === 'gifts_received') {
    const res = await pool.query(
      `SELECT recipient_id AS user_id, COALESCE(SUM(total_amount), 0) AS score
       FROM gift_transactions
       WHERE 1=1 ${intervalSql}
       GROUP BY recipient_id ORDER BY score DESC LIMIT 10`
    );
    return res.rows;
  }
  if (type === 'gifts_sent') {
    const res = await pool.query(
      `SELECT sender_id AS user_id, COALESCE(SUM(total_amount), 0) AS score
       FROM gift_transactions
       WHERE 1=1 ${intervalSql}
       GROUP BY sender_id ORDER BY score DESC LIMIT 10`
    );
    return res.rows;
  }
  if (type === 'rewards') {
    const res = await pool.query(
      `SELECT user_id, COALESCE(SUM(amount), 0) AS score
       FROM ledger_entries
       WHERE entry_type = 'BATTLE_REWARD' AND amount > 0 ${intervalSql}
       GROUP BY user_id ORDER BY score DESC LIMIT 10`
    );
    return res.rows;
  }
  const res = await pool.query(
    `SELECT uid AS user_id, COUNT(*) AS score
     FROM (
       SELECT challenger_id AS uid FROM battles WHERE status IN ('ACTIVE', 'FINISHED', 'DRAW') ${intervalSql.replace('created_at', 'started_at')}
       UNION ALL
       SELECT opponent_id AS uid FROM battles WHERE status IN ('ACTIVE', 'FINISHED', 'DRAW') ${intervalSql.replace('created_at', 'started_at')}
     ) t
     GROUP BY uid ORDER BY score DESC LIMIT 10`
  );
  return res.rows;
}

function buildShopUi(items) {
  const embed = new EmbedBuilder()
    .setColor(theme.colors.crimson)
    .setTitle(`${theme.accents.leaf} ${theme.brandName} GIFT SHOP ${theme.accents.spark}`)
    .setDescription(
      items.length
        ? items
            .slice(0, 12)
            .map(
              (it) =>
                `• **${it.name}** (${it.category}) — **${Number(it.price).toLocaleString()}**` +
                (it.duration_days ? ` • ${it.duration_days} يوم` : '') +
                (it.requires_approval ? ' • يتطلب موافقة الإدارة' : '')
            )
            .join('\n')
        : 'لا توجد منتجات مضافة حالياً في المتجر.'
    )
    .setFooter({ text: `${theme.brandName} Shop • ${theme.accents.sprout}` });

  const rows = [
    new ActionRowBuilder().addComponents(
      new ButtonBuilder().setCustomId('shop_items').setLabel('عرض المنتجات').setStyle(ButtonStyle.Secondary),
      new ButtonBuilder().setCustomId('shop_buy_btn').setLabel('شراء').setStyle(ButtonStyle.Success),
      new ButtonBuilder().setCustomId('shop_wallet').setLabel('محفظتي').setStyle(ButtonStyle.Primary),
      new ButtonBuilder().setCustomId('shop_history').setLabel('سجل مشترياتي').setStyle(ButtonStyle.Secondary)
    ),
  ];

  return { embed, rows };
}

function getSlashCommandsJson() {
  return [
    new SlashCommandBuilder()
      .setName('battle')
      .setDescription('تحدي عضو آخر في مواجهة SUDANSHIP')
      .addUserOption((opt) =>
        opt.setName('opponent').setDescription('العضو المطلوب تحديه').setRequired(true)
      )
      .toJSON(),
    new SlashCommandBuilder()
      .setName('shop')
      .setDescription('فتح متجر SUDANSHIP ومحفظتك')
      .toJSON(),
    new SlashCommandBuilder()
      .setName('leaderboard')
      .setDescription('عرض لوحة متصدري المواجهات والهدايا')
      .addStringOption((opt) =>
        opt
          .setName('type')
          .setDescription('نوع التصنيف')
          .setRequired(true)
          .addChoices(
            { name: 'أكثر فوزاً', value: 'wins' },
            { name: 'أكثر استلاماً للهدايا', value: 'gifts_received' },
            { name: 'أكثر إرسالاً للهدايا', value: 'gifts_sent' },
            { name: 'أعلى مكافآت', value: 'rewards' },
            { name: 'أكثر نشاطاً', value: 'activity' }
          )
      )
      .addStringOption((opt) =>
        opt
          .setName('period')
          .setDescription('الفترة الزمنية')
          .addChoices(
            { name: 'يومي', value: 'daily' },
            { name: 'أسبوعي', value: 'weekly' },
            { name: 'شهري', value: 'monthly' },
            { name: 'إجمالي', value: 'all' }
          )
      )
      .toJSON(),
    new SlashCommandBuilder()
      .setName('battle-admin')
      .setDescription('لوحة إدارة نظام المواجهات والهدايا')
      .addSubcommand((sub) =>
        sub
          .setName('status')
          .setDescription('تشغيل أو إيقاف النظام')
          .addBooleanOption((o) => o.setName('enabled').setDescription('تفعيل').setRequired(true))
      )
      .addSubcommand((sub) =>
        sub
          .setName('duration')
          .setDescription('تحديد مدة الجولة بالثواني')
          .addIntegerOption((o) =>
            o.setName('seconds').setDescription('المدة بالثواني').setRequired(true)
          )
      )
      .addSubcommand((sub) =>
        sub
          .setName('share')
          .setDescription('تعديل نسبة مكافأة الفائز (مثال 0.50)')
          .addNumberOption((o) =>
            o.setName('ratio').setDescription('النسبة بين 0 و 1').setRequired(true)
          )
      )
      .addSubcommand((sub) =>
        sub
          .setName('draw-policy')
          .setDescription('تحديد سياسة التعادل')
          .addStringOption((o) =>
            o
              .setName('policy')
              .setDescription('السياسة')
              .setRequired(true)
              .addChoices(
                { name: 'بدون مكافأة', value: 'NO_REWARD' },
                { name: 'استرجاع الهدايا', value: 'REFUND_GIFTS' },
                { name: 'تقسيم المجمع', value: 'SPLIT_POOL' }
              )
          )
      )
      .addSubcommand((sub) =>
        sub
          .setName('end-battle')
          .setDescription('إنهاء مواجهة نشطة يدوياً')
          .addIntegerOption((o) =>
            o.setName('battle_id').setDescription('رقم المواجهة').setRequired(true)
          )
      )
      .addSubcommand((sub) =>
        sub
          .setName('add-gift')
          .setDescription('إضافة هدية جديدة')
          .addStringOption((o) => o.setName('name').setDescription('الاسم').setRequired(true))
          .addStringOption((o) => o.setName('emoji').setDescription('الإيموجي').setRequired(true))
          .addIntegerOption((o) => o.setName('price').setDescription('السعر').setRequired(true))
      )
      .addSubcommand((sub) =>
        sub
          .setName('add-item')
          .setDescription('إضافة منتج حصري للمتجر')
          .addStringOption((o) => o.setName('name').setDescription('الاسم').setRequired(true))
          .addIntegerOption((o) => o.setName('price').setDescription('السعر').setRequired(true))
          .addIntegerOption((o) => o.setName('days').setDescription('مدة الصلاحية بالأيام'))
          .addRoleOption((o) => o.setName('role').setDescription('الرتبة المرتبطة'))
          .addBooleanOption((o) => o.setName('approval').setDescription('يتطلب موافقة الإدارة'))
      )
      .toJSON(),
  ];
}

function attachBattleSystem(client) {
  const handleBattleFinished = async (battle, settlement) => {
    if (!battle?.channel_id || !battle?.message_id) return;
    const channel = await client.channels.fetch(battle.channel_id).catch(() => null);
    const msg = channel ? await channel.messages.fetch(battle.message_id).catch(() => null) : null;
    if (!msg) return;
    const embed = await buildBattleEmbed(client, battle, settlement);
    await msg.edit({ embeds: [embed], components: buildActiveBattleRows(battle.id, true) }).catch(() => null);
  };

  client.once('ready', async () => {
    await runMigrations();
    const restored = await recoverActiveBattles(handleBattleFinished);
    console.log(`[SUDANSHIP] Ready. Restored ${restored} active battle(s).`);

    if (env.clientId) {
      const cmds = getSlashCommandsJson();
      if (env.guildId) {
        const guild = await client.guilds.fetch(env.guildId).catch(() => null);
        if (guild) await guild.commands.set(cmds).catch(() => null);
      } else {
        await client.application.commands.set(cmds).catch(() => null);
      }
    }
  });

  client.on('interactionCreate', async (interaction) => {
    if (interaction.isChatInputCommand()) {
      const enabled = (await getSetting('system_enabled', 'true')) === 'true';

      if (interaction.commandName === 'battle') {
        if (!enabled) {
          return interaction.reply({ content: 'نظام المواجهات متوقف حالياً من الإدارة.', ephemeral: true });
        }
        const opponent = interaction.options.getUser('opponent', true);
        const duration = Number.parseInt(
          await getSetting('battle_duration_sec', String(env.battle.defaultDurationSec)),
          10
        );
        const created = await createChallenge(interaction.user.id, opponent.id, duration);
        if (!created.ok) {
          const msg =
            created.reason === 'SELF_CHALLENGE'
              ? 'لا يمكنك تحدي نفسك.'
              : 'أحد الطرفين مشارك بالفعل في مواجهة نشطة أو معلقة.';
          return interaction.reply({ content: msg, ephemeral: true });
        }
        const embed = await buildBattleEmbed(client, created.battle);
        return interaction.reply({
          content: `<@${opponent.id}> وصلك تحدٍ من <@${interaction.user.id}>!`,
          embeds: [embed],
          components: buildPendingBattleRows(created.battle.id),
        });
      }

      if (interaction.commandName === 'shop') {
        const items = await listShopItems(true);
        const { embed, rows } = buildShopUi(items);
        return interaction.reply({ embeds: [embed], components: rows, ephemeral: true });
      }

      if (interaction.commandName === 'leaderboard') {
        const type = interaction.options.getString('type', true);
        const period = interaction.options.getString('period') || 'all';
        const rows = await getLeaderboard(type, period);
        const lines = rows.length
          ? rows.map((r, i) => `**${i + 1}.** <@${r.user_id}> — **${Number(r.score).toLocaleString()}**`)
          : ['لا توجد بيانات كافية بعد.'];
        const embed = new EmbedBuilder()
          .setColor(theme.colors.gold)
          .setTitle(`${theme.accents.crown} لوحة المتصدرين (${type} • ${period})`)
          .setDescription(lines.join('\n'));
        return interaction.reply({ embeds: [embed] });
      }

      if (interaction.commandName === 'battle-admin') {
        if (!isAdminMember(interaction)) {
          return interaction.reply({ content: 'غير مصرح لك باستخدام أوامر الإدارة.', ephemeral: true });
        }
        const sub = interaction.options.getSubcommand();
        if (sub === 'status') {
          const val = interaction.options.getBoolean('enabled', true);
          await setSetting('system_enabled', String(val));
          await logAdminAudit(interaction.user.id, 'SET_STATUS', { enabled: val });
          return interaction.reply({ content: `تم ${val ? 'تشغيل' : 'إيقاف'} النظام.`, ephemeral: true });
        }
        if (sub === 'duration') {
          const sec = interaction.options.getInteger('seconds', true);
          await setSetting('battle_duration_sec', String(sec));
          await logAdminAudit(interaction.user.id, 'SET_DURATION', { seconds: sec });
          return interaction.reply({ content: `تم ضبط مدة الجولة إلى ${sec} ثانية.`, ephemeral: true });
        }
        if (sub === 'share') {
          const ratio = interaction.options.getNumber('ratio', true);
          await setSetting('winner_share', String(ratio));
          await logAdminAudit(interaction.user.id, 'SET_SHARE', { ratio });
          return interaction.reply({ content: `تم ضبط نسبة الفائز إلى ${ratio}.`, ephemeral: true });
        }
        if (sub === 'draw-policy') {
          const policy = interaction.options.getString('policy', true);
          await setSetting('draw_policy', policy);
          await logAdminAudit(interaction.user.id, 'SET_DRAW_POLICY', { policy });
          return interaction.reply({ content: `تم ضبط سياسة التعادل إلى ${policy}.`, ephemeral: true });
        }
        if (sub === 'end-battle') {
          const battleId = interaction.options.getInteger('battle_id', true);
          const closed = await finishBattle(battleId, handleBattleFinished);
          await logAdminAudit(interaction.user.id, 'FORCE_END_BATTLE', { battleId });
          return interaction.reply({
            content: closed ? `تم إنهاء المواجهة #${battleId}.` : 'المواجهة غير موجودة.',
            ephemeral: true,
          });
        }
        if (sub === 'add-gift') {
          const name = interaction.options.getString('name', true);
          const emoji = interaction.options.getString('emoji', true);
          const price = interaction.options.getInteger('price', true);
          await pool.query(
            'INSERT INTO gifts (name, emoji, price, tier) VALUES ($1, $2, $3, $4)',
            [name, emoji, price, price >= 1000 ? 'EXCLUSIVE' : 'STANDARD']
          );
          await logAdminAudit(interaction.user.id, 'ADD_GIFT', { name, emoji, price });
          return interaction.reply({ content: `تمت إضافة الهدية ${emoji} ${name}.`, ephemeral: true });
        }
        if (sub === 'add-item') {
          const name = interaction.options.getString('name', true);
          const price = interaction.options.getInteger('price', true);
          const days = interaction.options.getInteger('days') || null;
          const role = interaction.options.getRole('role');
          const approval = interaction.options.getBoolean('approval') || false;
          await pool.query(
            `INSERT INTO shop_items (name, category, price, duration_days, role_id, requires_approval)
             VALUES ($1, $2, $3, $4, $5, $6)`,
            [name, role ? 'ROLE_TEMP' : 'TITLE', price, days, role?.id || null, approval]
          );
          await logAdminAudit(interaction.user.id, 'ADD_SHOP_ITEM', { name, price, days, roleId: role?.id });
          return interaction.reply({ content: `تمت إضافة المنتج **${name}** للمتجر.`, ephemeral: true });
        }
      }
    }

    if (interaction.isButton()) {
      const [action, idStr] = interaction.customId.split(':');
      const id = Number.parseInt(idStr, 10);

      if (action === 'battle_accept') {
        const battle = await acceptChallenge(
          id,
          interaction.user.id,
          interaction.channelId,
          interaction.message.id,
          handleBattleFinished
        );
        if (!battle) {
          return interaction.reply({ content: 'هذا التحدي ليس لك أو لم يعد متاحاً.', ephemeral: true });
        }
        const embed = await buildBattleEmbed(client, battle);
        return interaction.update({
          content: `🔥 بدأت المواجهة #${battle.id}!`,
          embeds: [embed],
          components: buildActiveBattleRows(battle.id, false),
        });
      }

      if (action === 'battle_decline') {
        const declined = await declineChallenge(id, interaction.user.id);
        if (!declined) {
          return interaction.reply({ content: 'لا يمكنك رفض هذا التحدي.', ephemeral: true });
        }
        const embed = await buildBattleEmbed(client, declined);
        return interaction.update({ content: 'تم رفض التحدي.', embeds: [embed], components: [] });
      }

      if (action === 'battle_refresh') {
        const res = await pool.query('SELECT * FROM battles WHERE id = $1', [id]);
        if (!res.rows.length) return interaction.reply({ content: 'المواجهة غير موجودة.', ephemeral: true });
        const embed = await buildBattleEmbed(client, res.rows[0]);
        return interaction.update({ embeds: [embed] });
      }

      if (action === 'battle_gift_btn') {
        const battleRes = await pool.query('SELECT * FROM battles WHERE id = $1', [id]);
        const battle = battleRes.rows[0];
        if (!battle || battle.status !== 'ACTIVE') {
          return interaction.reply({ content: 'المواجهة غير نشطة حالياً.', ephemeral: true });
        }
        const gifts = await listActiveGifts();
        const giftMenu = new StringSelectMenuBuilder()
          .setCustomId(`gift_select:${id}`)
          .setPlaceholder('اختر الهدية')
          .addOptions(
            gifts.slice(0, 25).map((g) => ({
              label: `${g.name} (${Number(g.price).toLocaleString()})`,
              emoji: g.emoji,
              value: String(g.id),
            }))
          );
        const targetMenu = new StringSelectMenuBuilder()
          .setCustomId(`gift_target:${id}`)
          .setPlaceholder('اختر المتنافس للدعم')
          .addOptions(
            { label: 'المتنافس الأول', value: String(battle.challenger_id) },
            { label: 'المتنافس الثاني', value: String(battle.opponent_id) }
          );
        return interaction.reply({
          content: 'اختر الهدية ثم المتنافس:',
          components: [
            new ActionRowBuilder().addComponents(giftMenu),
            new ActionRowBuilder().addComponents(targetMenu),
          ],
          ephemeral: true,
        });
      }

      if (action === 'gift_confirm') {
        const draft = pendingGiftDrafts.get(interaction.user.id);
        if (!draft) return interaction.reply({ content: 'انتهت مهلة التأكيد.', ephemeral: true });
        pendingGiftDrafts.delete(interaction.user.id);

        const sent = await sendBattleGift({
          battleId: draft.battleId,
          senderId: interaction.user.id,
          recipientId: draft.recipientId,
          giftId: draft.giftId,
          quantity: 1,
        });
        if (!sent.ok) {
          const reasonMap = {
            INSUFFICIENT_BALANCE: 'رصيدك غير كافٍ لإرسال الهدية.',
            BATTLE_NOT_ACTIVE: 'انتهت الجولة أو ليست نشطة.',
            BATTLE_EXPIRED: 'انتهى وقت الجولة.',
          };
          return interaction.update({
            content: reasonMap[sent.reason] || 'تعذر إرسال الهدية.',
            components: [],
          });
        }

        scheduleDebouncedUiEdit(sent.battle.id, async () => {
          const ch = await client.channels.fetch(sent.battle.channel_id).catch(() => null);
          const msg = ch ? await ch.messages.fetch(sent.battle.message_id).catch(() => null) : null;
          if (!msg) return;
          const embed = await buildBattleEmbed(client, sent.battle);
          await msg.edit({ embeds: [embed], components: buildActiveBattleRows(sent.battle.id, false) });
        });

        return interaction.update({
          content: `✅ تم إرسال ${sent.gift.emoji} **${sent.gift.name}** إلى <@${draft.recipientId}>! رصيدك المتبقي: **${Number(sent.newBalance).toLocaleString()}**`,
          components: [],
        });
      }

      if (action === 'gift_cancel') {
        pendingGiftDrafts.delete(interaction.user.id);
        return interaction.update({ content: 'تم إلغاء الإرسال.', components: [] });
      }

      if (action === 'shop_items') {
        const items = await listShopItems(true);
        const { embed, rows } = buildShopUi(items);
        return interaction.update({ embeds: [embed], components: rows });
      }

      if (action === 'shop_wallet') {
        const w = await getWalletSummary(interaction.user.id);
        const embed = new EmbedBuilder()
          .setColor(theme.colors.gold)
          .setTitle(`💼 محفظة ${theme.brandName}`)
          .addFields(
            { name: 'الرصيد الحالي', value: `**${w.balance.toLocaleString()}**`, inline: true },
            { name: 'إجمالي الإنفاق', value: `**${w.totalSpent.toLocaleString()}**`, inline: true },
            { name: 'إجمالي المكافآت', value: `**${w.totalRewards.toLocaleString()}**`, inline: true },
            { name: 'الهدايا المستلمة', value: `**${w.totalGiftsReceived.toLocaleString()}**`, inline: true }
          );
        return interaction.reply({ embeds: [embed], ephemeral: true });
      }

      if (action === 'shop_history') {
        const res = await pool.query(
          `SELECT p.status, p.price_paid, p.created_at, s.name
           FROM shop_purchases p
           LEFT JOIN shop_items s ON s.id = p.item_id
           WHERE p.user_id = $1 ORDER BY p.id DESC LIMIT 10`,
          [String(interaction.user.id)]
        );
        const text = res.rows.length
          ? res.rows
              .map((r) => `• **${r.name || 'منتج'}** — ${Number(r.price_paid).toLocaleString()} (${r.status})`)
              .join('\n')
          : 'لا توجد مشتريات بعد.';
        return interaction.reply({ content: text, ephemeral: true });
      }

      if (action === 'shop_buy_btn') {
        const items = await listShopItems(true);
        if (!items.length) return interaction.reply({ content: 'المتجر فارغ حالياً.', ephemeral: true });
        const menu = new StringSelectMenuBuilder()
          .setCustomId('shop_select_item')
          .setPlaceholder('اختر المنتج للشراء')
          .addOptions(
            items.slice(0, 25).map((it) => ({
              label: `${it.name} (${Number(it.price).toLocaleString()})`,
              value: String(it.id),
            }))
          );
        return interaction.reply({
          content: 'اختر المنتج:',
          components: [new ActionRowBuilder().addComponents(menu)],
          ephemeral: true,
        });
      }

      if (action === 'shop_confirm') {
        const draft = pendingShopDrafts.get(interaction.user.id);
        if (!draft) return interaction.reply({ content: 'انتهت مهلة الشراء.', ephemeral: true });
        pendingShopDrafts.delete(interaction.user.id);
        const res = await purchaseShopItem({
          guild: interaction.guild,
          userId: interaction.user.id,
          itemId: draft.itemId,
        });
        if (!res.ok) {
          return interaction.update({
            content:
              res.reason === 'INSUFFICIENT_BALANCE'
                ? 'رصيدك غير كافٍ لإتمام الشراء.'
                : 'تعذر إتمام الشراء.',
            components: [],
          });
        }
        return interaction.update({
          content: `✅ تم شراء **${res.item.name}** (${res.purchase.status}). رصيدك المتبقي: **${Number(res.newBalance).toLocaleString()}**`,
          components: [],
        });
      }
    }

    if (interaction.isStringSelectMenu()) {
      const [action, idStr] = interaction.customId.split(':');
      const battleId = Number.parseInt(idStr, 10);

      if (action === 'gift_select' || action === 'gift_target') {
        const current = pendingGiftDrafts.get(interaction.user.id) || { battleId };
        if (action === 'gift_select') current.giftId = Number.parseInt(interaction.values[0], 10);
        if (action === 'gift_target') current.recipientId = interaction.values[0];
        pendingGiftDrafts.set(interaction.user.id, current);

        if (current.giftId && current.recipientId) {
          const gRes = await pool.query('SELECT * FROM gifts WHERE id = $1', [current.giftId]);
          const gift = gRes.rows[0];
          const row = new ActionRowBuilder().addComponents(
            new ButtonBuilder().setCustomId('gift_confirm:1').setLabel('تأكيد الإرسال').setStyle(ButtonStyle.Success),
            new ButtonBuilder().setCustomId('gift_cancel:1').setLabel('إلغاء').setStyle(ButtonStyle.Secondary)
          );
          return interaction.update({
            content: `تأكيد إرسال ${gift.emoji} **${gift.name}** (${Number(gift.price).toLocaleString()}) إلى <@${current.recipientId}>؟`,
            components: [row],
          });
        }
        return interaction.deferUpdate();
      }

      if (interaction.customId === 'shop_select_item') {
        const itemId = Number.parseInt(interaction.values[0], 10);
        const iRes = await pool.query('SELECT * FROM shop_items WHERE id = $1', [itemId]);
        const item = iRes.rows[0];
        if (!item) return interaction.update({ content: 'المنتج غير متاح.', components: [] });
        pendingShopDrafts.set(interaction.user.id, { itemId });
        const row = new ActionRowBuilder().addComponents(
          new ButtonBuilder().setCustomId('shop_confirm:1').setLabel('تأكيد الشراء').setStyle(ButtonStyle.Success),
          new ButtonBuilder().setCustomId('gift_cancel:1').setLabel('إلغاء').setStyle(ButtonStyle.Secondary)
        );
        return interaction.update({
          content: `تأكيد شراء **${item.name}** بسعر **${Number(item.price).toLocaleString()}**؟`,
          components: [row],
        });
      }
    }
  });
}

module.exports = {
  runMigrations,
  attachBattleSystem,
};
