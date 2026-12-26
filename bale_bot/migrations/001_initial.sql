CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    traffic_bytes INTEGER NOT NULL DEFAULT 0 CHECK (traffic_bytes >= 0),
    traffic_day TEXT,
    search_used INTEGER NOT NULL DEFAULT 0 CHECK (search_used >= 0),
    search_day TEXT,
    premium_until TEXT,
    banned_at TEXT,
    preferred_quality TEXT,
    discount_code TEXT,
    premium_daily_mb INTEGER NOT NULL DEFAULT 2000 CHECK (premium_daily_mb > 0),
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS users_username ON users(username);
CREATE INDEX IF NOT EXISTS users_premium ON users(premium_until);

CREATE TABLE IF NOT EXISTS admin_members (
    user_id INTEGER PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('owner', 'admin', 'support')),
    granted_by INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    price_irr INTEGER NOT NULL CHECK (price_irr > 0),
    days INTEGER NOT NULL CHECK (days BETWEEN 1 AND 3650),
    traffic_mb INTEGER NOT NULL CHECK (traffic_mb > 0),
    active INTEGER NOT NULL DEFAULT 1,
    sort INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    plan_id INTEGER NOT NULL,
    plan_title TEXT NOT NULL,
    amount_irr INTEGER NOT NULL CHECK (amount_irr > 0),
    currency TEXT NOT NULL DEFAULT 'IRR',
    days INTEGER NOT NULL,
    traffic_mb INTEGER NOT NULL,
    payload TEXT NOT NULL UNIQUE,
    coupon_code TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    precheckout_tx_id TEXT,
    telegram_charge_id TEXT UNIQUE,
    provider_charge_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    paid_at TEXT
);
CREATE INDEX IF NOT EXISTS orders_user ON orders(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS orders_status ON orders(status, created_at);

CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    reference TEXT NOT NULL UNIQUE,
    days INTEGER NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS subscriptions_user ON subscriptions(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    args TEXT NOT NULL,
    lane TEXT NOT NULL CHECK (lane IN ('metadata', 'download')),
    status TEXT NOT NULL DEFAULT 'queued',
    priority INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    progress TEXT NOT NULL DEFAULT '',
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 2,
    source_update_id INTEGER UNIQUE,
    reserved_bytes INTEGER NOT NULL DEFAULT 0,
    bytes_used INTEGER NOT NULL DEFAULT 0,
    search_reserved INTEGER NOT NULL DEFAULT 0,
    quota_state TEXT NOT NULL DEFAULT 'active' CHECK (quota_state IN ('active', 'settled', 'released')),
    phase TEXT NOT NULL DEFAULT 'queued',
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    restore_note TEXT
);
CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(status, lane, created_at);
CREATE INDEX IF NOT EXISTS jobs_user ON jobs(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS jobs_source ON jobs(source_update_id);

CREATE TABLE IF NOT EXISTS quota_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    job_id TEXT,
    kind TEXT NOT NULL,
    delta_bytes INTEGER NOT NULL DEFAULT 0,
    delta_searches INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS quota_events_user ON quota_events(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS choices (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS choices_expiry ON choices(expires_at);

CREATE TABLE IF NOT EXISTS sessions (
    user_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    payload TEXT NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS favorites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(user_id, url)
);

CREATE TABLE IF NOT EXISTS ads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_by INTEGER NOT NULL,
    content_type TEXT NOT NULL CHECK (content_type IN ('text', 'photo', 'video')),
    text TEXT NOT NULL,
    media_file_id TEXT,
    button_text TEXT,
    button_url TEXT,
    audience TEXT NOT NULL DEFAULT 'free' CHECK (audience IN ('all', 'free', 'premium')),
    active INTEGER NOT NULL DEFAULT 1,
    archived INTEGER NOT NULL DEFAULT 0,
    starts_at TEXT,
    ends_at TEXT,
    frequency_per_day INTEGER NOT NULL DEFAULT 2 CHECK (frequency_per_day BETWEEN 1 AND 100),
    impressions INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ad_deliveries (
    ad_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    seen INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ad_id, user_id, day)
);
CREATE INDEX IF NOT EXISTS ad_deliveries_user ON ad_deliveries(user_id, day);

CREATE TABLE IF NOT EXISTS broadcasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_by INTEGER NOT NULL,
    content_type TEXT NOT NULL CHECK (content_type IN ('text', 'photo', 'video')),
    text TEXT NOT NULL,
    media_file_id TEXT,
    audience TEXT NOT NULL DEFAULT 'all' CHECK (audience IN ('all', 'free', 'premium')),
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'paused', 'done', 'cancelled')),
    cursor_id INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS broadcast_recipients (
    broadcast_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    sent_at TEXT,
    PRIMARY KEY (broadcast_id, user_id)
);
CREATE INDEX IF NOT EXISTS broadcast_pending ON broadcast_recipients(broadcast_id, status, user_id);

CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('featured', 'mandatory')),
    title TEXT NOT NULL,
    ref TEXT NOT NULL,
    url TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    position INTEGER NOT NULL DEFAULT 0,
    UNIQUE(kind, ref)
);

CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ticket_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL,
    sender_role TEXT NOT NULL CHECK (sender_role IN ('user', 'admin')),
    sender_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ticket_messages_ticket ON ticket_messages(ticket_id, id);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    target TEXT,
    details TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_time ON audit(created_at DESC);

CREATE TABLE IF NOT EXISTS coupons (
    code TEXT PRIMARY KEY,
    percent INTEGER NOT NULL CHECK (percent BETWEEN 1 AND 100),
    active INTEGER NOT NULL DEFAULT 1,
    expires_at TEXT,
    max_uses INTEGER NOT NULL CHECK (max_uses > 0),
    used INTEGER NOT NULL DEFAULT 0 CHECK (used >= 0),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS updates (
    update_id INTEGER PRIMARY KEY,
    payload TEXT NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS backup_history (
    name TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    size INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    status TEXT NOT NULL,
    error TEXT,
    restored_from TEXT
);

CREATE TABLE IF NOT EXISTS provider_health (
    provider TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    last_success_at TEXT,
    last_error_at TEXT,
    message TEXT
);
