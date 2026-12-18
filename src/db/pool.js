const { Pool } = require('pg');
const env = require('../config/env');

const useSsl =
  !/localhost|127\.0\.0\.1/.test(env.databaseUrl) &&
  process.env.DB_SSL !== 'false';

const pool = new Pool({
  connectionString: env.databaseUrl,
  ssl: useSsl ? { rejectUnauthorized: false } : false,
  max: 10,
  idleTimeoutMillis: 30000,
  connectionTimeoutMillis: 10000,
});

pool.on('error', (err) => {
  console.error('[DB Pool Error]', err.message);
});

async function withTransaction(fn) {
  const client = await pool.connect();
  try {
    await client.query('BEGIN');
    const result = await fn(client);
    await client.query('COMMIT');
    return result;
  } catch (err) {
    try {
      await client.query('ROLLBACK');
    } catch (_) {
      // تجاهل خطأ التراجع إذا كان الاتصال قد قُفل
    }
    throw err;
  } finally {
    client.release();
  }
}

module.exports = {
  pool,
  withTransaction,
};
