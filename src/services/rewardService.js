const env = require('../config/env');
const { creditWallet } = require('./walletBridge');

async function getSetting(client, key, fallback) {
  const res = await client.query(
    'SELECT value FROM bot_settings WHERE key = $1',
    [key]
  );
  return res.rows.length ? res.rows[0].value : fallback;
}

async function settleBattleRewards(client, battle) {
  const lockedRes = await client.query(
    'SELECT * FROM battles WHERE id = $1 FOR UPDATE',
    [battle.id]
  );
  const current = lockedRes.rows[0];
  if (!current) return { status: 'NOT_FOUND' };

  if (current.reward_distributed) {
    return { status: 'ALREADY_DISTRIBUTED', winnerId: current.winner_id, rewardAmount: 0n };
  }

  const challengerTotal = BigInt(current.challenger_total || 0);
  const opponentTotal = BigInt(current.opponent_total || 0);

  const shareRaw = await getSetting(
    client,
    'winner_share',
    String(env.battle.winnerShare)
  );
  const drawPolicyRaw = await getSetting(
    client,
    'draw_policy',
    env.battle.drawPolicy
  );

  const winnerShare = Math.min(1, Math.max(0, Number.parseFloat(shareRaw) || 0.5));
  const drawPolicy = ['NO_REWARD', 'REFUND_GIFTS', 'SPLIT_POOL'].includes(drawPolicyRaw)
    ? drawPolicyRaw
    : 'NO_REWARD';

  if (challengerTotal === opponentTotal) {
    let refundedCount = 0;

    if (drawPolicy === 'REFUND_GIFTS') {
      const giftsRes = await client.query(
        `SELECT id, sender_id, total_amount
         FROM gift_transactions
         WHERE battle_id = $1`,
        [current.id]
      );
      for (const tx of giftsRes.rows) {
        const amt = BigInt(tx.total_amount || 0);
        if (amt > 0n) {
          await creditWallet(client, {
            idempotencyKey: `draw_refund:${current.id}:${tx.id}`,
            userId: tx.sender_id,
            amount: amt,
            entryType: 'REFUND',
            refType: 'BATTLE_DRAW',
            refId: String(current.id),
          });
          refundedCount += 1;
        }
      }
    } else if (drawPolicy === 'SPLIT_POOL' && challengerTotal > 0n) {
      const splitEach = (challengerTotal * BigInt(Math.round(winnerShare * 100))) / 200n;
      if (splitEach > 0n) {
        await creditWallet(client, {
          idempotencyKey: `draw_split:${current.id}:${current.challenger_id}`,
          userId: current.challenger_id,
          amount: splitEach,
          entryType: 'BATTLE_REWARD',
          refType: 'BATTLE_DRAW',
          refId: String(current.id),
        });
        await creditWallet(client, {
          idempotencyKey: `draw_split:${current.id}:${current.opponent_id}`,
          userId: current.opponent_id,
          amount: splitEach,
          entryType: 'BATTLE_REWARD',
          refType: 'BATTLE_DRAW',
          refId: String(current.id),
        });
      }
    }

    await client.query(
      `UPDATE battles
       SET status = 'DRAW', winner_id = NULL, reward_distributed = TRUE
       WHERE id = $1`,
      [current.id]
    );

    return {
      status: 'DRAW',
      drawPolicy,
      refundedCount,
      rewardAmount: 0n,
    };
  }

  const winnerId =
    challengerTotal > opponentTotal ? current.challenger_id : current.opponent_id;
  const loserId =
    winnerId === current.challenger_id ? current.opponent_id : current.challenger_id;
  const winnerGiftsTotal =
    challengerTotal > opponentTotal ? challengerTotal : opponentTotal;

  const rewardAmount =
    (winnerGiftsTotal * BigInt(Math.round(winnerShare * 10000))) / 10000n;
  const systemCut = winnerGiftsTotal - rewardAmount;

  if (rewardAmount > 0n) {
    await creditWallet(client, {
      idempotencyKey: `reward:${current.id}:${winnerId}`,
      userId: winnerId,
      amount: rewardAmount,
      entryType: 'BATTLE_REWARD',
      refType: 'BATTLE',
      refId: String(current.id),
    });
  }

  await client.query(
    `UPDATE battles
     SET status = 'FINISHED', winner_id = $2, reward_distributed = TRUE
     WHERE id = $1`,
    [current.id, winnerId]
  );

  return {
    status: 'FINISHED',
    winnerId,
    loserId,
    winnerGiftsTotal,
    rewardAmount,
    systemCut,
  };
}

module.exports = {
  settleBattleRewards,
};
