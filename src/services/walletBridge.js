const env = require('../config/env');

function assertSafeIdentifier(name, label) {
  if (!/^[a-zA-Z_][a-zA-Z0-9_]*$/.test(name)) {
    throw new Error(`Unsafe SQL identifier for ${label}: ${name}`);
  }
  return name;
}

const WALLET_TABLE = assertSafeIdentifier(env.wallet.table, 'WALLET_TABLE');
const WALLET_ID_COL = assertSafeIdentifier(env.wallet.idColumn, 'WALLET_ID_COLUMN');
const WALLET_BAL_COL = assertSafeIdentifier(
  env.wallet.balanceColumn,
  'WALLET_BALANCE_COLUMN'
);

async function getBalance(client, userId) {
  const res = await client.query(
    `SELECT ${WALLET_BAL_COL} AS balance FROM ${WALLET_TABLE} WHERE ${WALLET_ID_COL} = $1`,
    [String(userId)]
  );
  if (!res.rows.length) return 0n;
  return BigInt(res.rows[0].balance ?? 0);
}

async function recordLedger(client, { idempotencyKey, userId, entryType, amount, refType, refId }) {
  const inserted = await client.query(
    `INSERT INTO ledger_entries (idempotency_key, user_id, entry_type, amount, ref_type, ref_id)
     VALUES ($1, $2, $3, $4, $5, $6)
     ON CONFLICT (idempotency_key) DO NOTHING
     RETURNING id`,
    [idempotencyKey, String(userId), entryType, amount.toString(), refType || null, refId || null]
  );
  return inserted.rows.length > 0;
}

async function debitWallet(client, { idempotencyKey, userId, amount, entryType, refType, refId }) {
  const amt = BigInt(amount);
  if (amt <= 0n) throw new Error('Debit amount must be positive');

  const isNew = await recordLedger(client, {
    idempotencyKey,
    userId,
    entryType,
    amount: -amt,
    refType,
    refId,
  });
  if (!isNew) {
    return { applied: false, duplicate: true };
  }

  const updated = await client.query(
    `UPDATE ${WALLET_TABLE}
     SET ${WALLET_BAL_COL} = ${WALLET_BAL_COL} - $1
     WHERE ${WALLET_ID_COL} = $2 AND ${WALLET_BAL_COL} >= $1
     RETURNING ${WALLET_BAL_COL} AS balance`,
    [amt.toString(), String(userId)]
  );

  if (!updated.rows.length) {
    throw new Error('INSUFFICIENT_BALANCE');
  }

  return {
    applied: true,
    duplicate: false,
    newBalance: BigInt(updated.rows[0].balance),
  };
}

async function creditWallet(client, { idempotencyKey, userId, amount, entryType, refType, refId }) {
  const amt = BigInt(amount);
  if (amt <= 0n) throw new Error('Credit amount must be positive');

  const isNew = await recordLedger(client, {
    idempotencyKey,
    userId,
    entryType,
    amount: amt,
    refType,
    refId,
  });
  if (!isNew) {
    return { applied: false, duplicate: true };
  }

  const updated = await client.query(
    `UPDATE ${WALLET_TABLE}
     SET ${WALLET_BAL_COL} = ${WALLET_BAL_COL} + $1
     WHERE ${WALLET_ID_COL} = $2
     RETURNING ${WALLET_BAL_COL} AS balance`,
    [amt.toString(), String(userId)]
  );

  if (!updated.rows.length) {
    await client.query(
      `INSERT INTO ${WALLET_TABLE} (${WALLET_ID_COL}, ${WALLET_BAL_COL})
       VALUES ($1, $2)`,
      [String(userId), amt.toString()]
    );
  }

  return { applied: true, duplicate: false };
}

module.exports = {
  getBalance,
  debitWallet,
  creditWallet,
};
