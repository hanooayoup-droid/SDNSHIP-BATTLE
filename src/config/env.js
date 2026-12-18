require('dotenv').config();

function requireEnv(name) {
  const val = process.env[name];
  if (!val || !String(val).trim()) {
    throw new Error(`Missing required environment variable: ${name}`);
  }
  return String(val).trim();
}

function parseRoleIds(raw) {
  if (!raw) return [];
  return String(raw)
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
}

const drawPolicyRaw = String(process.env.BATTLE_DRAW_POLICY || 'NO_REWARD')
  .trim()
  .toUpperCase();
const allowedDrawPolicies = new Set(['NO_REWARD', 'REFUND_GIFTS', 'SPLIT_POOL']);

module.exports = {
  discordToken: requireEnv('DISCORD_TOKEN'),
  clientId: process.env.CLIENT_ID ? String(process.env.CLIENT_ID).trim() : '',
  guildId: process.env.GUILD_ID ? String(process.env.GUILD_ID).trim() : '',
  databaseUrl: requireEnv('DATABASE_URL'),
  wallet: {
    table: String(process.env.WALLET_TABLE || 'users').trim(),
    idColumn: String(process.env.WALLET_ID_COLUMN || 'user_id').trim(),
    balanceColumn: String(process.env.WALLET_BALANCE_COLUMN || 'balance').trim(),
  },
  battle: {
    defaultDurationSec: Math.max(
      30,
      Number.parseInt(process.env.BATTLE_DEFAULT_DURATION_SEC || '180', 10) || 180
    ),
    winnerShare: Math.min(
      1,
      Math.max(0, Number.parseFloat(process.env.BATTLE_WINNER_SHARE || '0.50') || 0.5)
    ),
    drawPolicy: allowedDrawPolicies.has(drawPolicyRaw) ? drawPolicyRaw : 'NO_REWARD',
  },
  adminRoleIds: parseRoleIds(process.env.ADMIN_ROLE_IDS),
};
