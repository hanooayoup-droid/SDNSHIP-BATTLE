const crypto = require('crypto');
const { withTransaction } = require('../db/pool');
const { debitWallet } = require('./walletBridge');
const { settleBattleRewards } = require('./rewardService');

const activeTimers = new Map();
const lastUiEditAt = new Map();
const pendingUiEdit = new Map();

function buildProgressBar(leftVal, rightVal, length = 14) {
  const l = BigInt(leftVal || 0);
  const r = BigInt(rightVal || 0);
  const total = l + r;
  if (total <= 0n) return '▬'.repeat(length);
  const leftBlocks = Number((l * BigInt(length)) / total);
  const clamped = Math.max(0, Math.min(length, leftBlocks));
  return '🟥'.repeat(clamped) + '🟦'.repeat(length - clamped);
}

function formatRemaining(endsAt) {
  const diffSec = Math.max(0, Math.floor((new Date(endsAt).getTime() - Date.now()) / 1000));
  const mins = Math.floor(diffSec / 60);
  const secs = diffSec % 60;
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}

function clearBattleTimer(battleId) {
  const timer = activeTimers.get(battleId);
  if (timer) {
    clearTimeout(timer);
    activeTimers.delete(battleId);
  }
}

async function createChallenge(challengerId, opponentId, durationSec) {
  if (challengerId === opponentId) {
    return { ok: false, reason: 'SELF_CHALLENGE' };
  }

  return withTransaction(async (client) => {
    const busy = await client.query(
      `SELECT id FROM battles
       WHERE status IN ('PENDING', 'ACTIVE')
         AND (
           challenger_id = $1 OR opponent_id = $1
           OR challenger_id = $2 OR opponent_id = $2
         )
       LIMIT 1`,
      [String(challengerId), String(opponentId)]
    );

    if (busy.rows.length) {
      return { ok: false, reason: 'USER_BUSY' };
    }

    const res = await client.query(
      `INSERT INTO battles (challenger_id, opponent_id, status, duration_sec)
       VALUES ($1, $2, 'PENDING', $3)
       RETURNING *`,
      [String(challengerId), String(opponentId), Number(durationSec)]
    );

    return { ok: true, battle: res.rows[0] };
  });
}

async function acceptChallenge(battleId, opponentId, channelId, messageId, onExpire) {
  const battle = await withTransaction(async (client) => {
    const res = await client.query(
      'SELECT * FROM battles WHERE id = $1 FOR UPDATE',
      [battleId]
    );
    const row = res.rows[0];
    if (!row || row.status !== 'PENDING') return null;
    if (String(row.opponent_id) !== String(opponentId)) return null;

    const now = new Date();
    const endsAt = new Date(now.getTime() + Number(row.duration_sec) * 1000);

    const updated = await client.query(
      `UPDATE battles
       SET status = 'ACTIVE', started_at = $2, ends_at = $3, channel_id = $4, message_id = $5
       WHERE id = $1
       RETURNING *`,
      [battleId, now.toISOString(), endsAt.toISOString(), String(channelId), String(messageId)]
    );
    return updated.rows[0];
  });

  if (battle) {
    scheduleBattleEnd(battle, onExpire);
  }
  return battle;
}

async function declineChallenge(battleId, opponentId) {
  return withTransaction(async (client) => {
    const res = await client.query(
      `UPDATE battles
       SET status = 'CANCELLED'
       WHERE id = $1 AND status = 'PENDING' AND opponent_id = $2
       RETURNING *`,
      [battleId, String(opponentId)]
    );
    return res.rows[0] || null;
  });
}

function scheduleBattleEnd(battle, onExpire) {
  clearBattleTimer(battle.id);
  const delayMs = Math.max(0, new Date(battle.ends_at).getTime() - Date.now());
  const timer = setTimeout(async () => {
    activeTimers.delete(battle.id);
    try {
      await finishBattle(battle.id, onExpire);
    } catch (err) {
      console.error(`[Battle End Error #${battle.id}]`, err.message);
    }
  }, delayMs);
  activeTimers.set(battle.id, timer);
}

async function finishBattle(battleId, onFinishCallback) {
  const result = await withTransaction(async (client) => {
    const res = await client.query(
      'SELECT * FROM battles WHERE id = $1 FOR UPDATE',
      [battleId]
    );
    const battle = res.rows[0];
    if (!battle) return null;
    if (battle.status === 'FINISHED' || battle.status === 'DRAW' || battle.status === 'CANCELLED') {
      return { battle, settlement: { status: 'ALREADY_CLOSED' } };
    }

    const settlement = await settleBattleRewards(client, battle);
    const freshRes = await client.query('SELECT * FROM battles WHERE id = $1', [battleId]);
    return { battle: freshRes.rows[0], settlement };
  });

  clearBattleTimer(battleId);
  if (result && typeof onFinishCallback === 'function') {
    await onFinishCallback(result.battle, result.settlement);
  }
  return result;
}

async function sendBattleGift({ battleId, senderId, recipientId, giftId, quantity = 1 }) {
  const qty = Math.max(1, Number.parseInt(quantity, 10) || 1);
  const txUuid = crypto.randomUUID();

  return withTransaction(async (client) => {
    const battleRes = await client.query(
      'SELECT * FROM battles WHERE id = $1 FOR UPDATE',
      [battleId]
    );
    const battle = battleRes.rows[0];
    if (!battle || battle.status !== 'ACTIVE') {
      return { ok: false, reason: 'BATTLE_NOT_ACTIVE' };
    }
    if (new Date(battle.ends_at).getTime() <= Date.now()) {
      return { ok: false, reason: 'BATTLE_EXPIRED' };
    }
    if (
      String(recipientId) !== String(battle.challenger_id) &&
      String(recipientId) !== String(battle.opponent_id)
    ) {
      return { ok: false, reason: 'INVALID_RECIPIENT' };
    }

    const giftRes = await client.query(
      'SELECT * FROM gifts WHERE id = $1 AND is_active = TRUE',
      [giftId]
    );
    const gift = giftRes.rows[0];
    if (!gift) {
      return { ok: false, reason: 'GIFT_UNAVAILABLE' };
    }

    const totalAmount = BigInt(gift.price) * BigInt(qty);
    const idempotencyKey = `gift:${battleId}:${txUuid}`;

    let debit;
    try {
      debit = await debitWallet(client, {
        idempotencyKey,
        userId: senderId,
        amount: totalAmount,
        entryType: 'GIFT_SEND',
        refType: 'BATTLE',
        refId: String(battleId),
      });
    } catch (err) {
      if (err.message === 'INSUFFICIENT_BALANCE') {
        return { ok: false, reason: 'INSUFFICIENT_BALANCE' };
      }
      throw err;
    }

    if (!debit.applied) {
      return { ok: false, reason: 'DUPLICATE_TX' };
    }

    await client.query(
      `INSERT INTO gift_transactions
         (idempotency_key, battle_id, sender_id, recipient_id, gift_id, quantity, unit_price, total_amount)
       VALUES ($1, $2, $3, $4, $5, $6, $7, $8)`,
      [
        idempotencyKey,
        battleId,
        String(senderId),
        String(recipientId),
        gift.id,
        qty,
        gift.price,
        totalAmount.toString(),
      ]
    );

    const isChallenger = String(recipientId) === String(battle.challenger_id);
    const updatedRes = await client.query(
      `UPDATE battles
       SET challenger_total = challenger_total + $2,
           opponent_total = opponent_total + $3
       WHERE id = $1
       RETURNING *`,
      [
        battleId,
        isChallenger ? totalAmount.toString() : '0',
        !isChallenger ? totalAmount.toString() : '0',
      ]
    );

    return {
      ok: true,
      battle: updatedRes.rows[0],
      gift,
      quantity: qty,
      totalAmount,
      newBalance: debit.newBalance,
    };
  });
}

async function recoverActiveBattles(onExpire) {
  const res = await withTransaction(async (client) => {
    const active = await client.query(
      `SELECT * FROM battles WHERE status = 'ACTIVE' ORDER BY id ASC`
    );
    return active.rows;
  });

  const now = Date.now();
  for (const battle of res) {
    if (!battle.ends_at || new Date(battle.ends_at).getTime() <= now) {
      await finishBattle(battle.id, onExpire);
    } else {
      scheduleBattleEnd(battle, onExpire);
    }
  }
  return res.length;
}

function scheduleDebouncedUiEdit(battleId, editFn, minIntervalMs = 1700) {
  const now = Date.now();
  const last = lastUiEditAt.get(battleId) || 0;
  const elapsed = now - last;

  if (elapsed >= minIntervalMs && !pendingUiEdit.has(battleId)) {
    lastUiEditAt.set(battleId, now);
    Promise.resolve(editFn()).catch((err) => {
      console.error(`[Battle UI Edit Error #${battleId}]`, err.message);
    });
    return;
  }

  if (pendingUiEdit.has(battleId)) return;
  const waitMs = Math.max(250, minIntervalMs - elapsed);
  const timeout = setTimeout(async () => {
    pendingUiEdit.delete(battleId);
    lastUiEditAt.set(battleId, Date.now());
    try {
      await editFn();
    } catch (err) {
      console.error(`[Battle UI Edit Error #${battleId}]`, err.message);
    }
  }, waitMs);
  pendingUiEdit.set(battleId, timeout);
}

module.exports = {
  buildProgressBar,
  formatRemaining,
  createChallenge,
  acceptChallenge,
  declineChallenge,
  finishBattle,
  sendBattleGift,
  recoverActiveBattles,
  scheduleDebouncedUiEdit,
};
