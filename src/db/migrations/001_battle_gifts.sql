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
