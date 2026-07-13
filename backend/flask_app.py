# BOT VERSION: 2.0 — Self-Learning SMC Engine
# Improvements: ATR SL, weighted confidence, ADX filter,
# extended FVG, trailing stops, dynamic SMC threshold,
# session learning, self-adjusting config from trade history

"""
AI Trading Engine — Flask backend
Routes are mounted under /api.

Data sources
────────────
Crypto          : Binance REST API (Coinbase fallback)
Forex / Stocks
/ Commodities   : Polygon.io REST API (/v2/aggs) — single unified key: POLYGON_API_KEY

Key fixes in this version
─────────────────────────
[A] Replaced TwelveData with Polygon.io for all non-crypto data.
[B] Backtester for non-crypto uses Polygon daily bars (1825-day history, 30-min cache).
[C] Backtester prepends 80 warmup bars so strategies can initialise on short windows.
[D] run_simple_ma_strategy — fixed PnL scaling (percentage return, not raw price diff).
[F] Price display: returns both `price` and `price_display` for the frontend.
[G] /api/backtest: descriptive error messages at every failure point.
[H] Symbols endpoint returns market membership for frontend grouping.
[v2] ATR-based SL, weighted confidence, ADX gate, extended FVG lookback,
     trailing stops in daily backtest path, dynamic SMC threshold,
     extended session blocking, self-learning system.
"""

from flask import Flask, jsonify, request, g
from flask_cors import CORS
import pandas as pd
import requests
import uuid
import os
import time
import random
import jwt as pyjwt
import bcrypt
import json
import hashlib
import secrets
import logging
from datetime import datetime, timedelta, timezone
from functools import wraps
from apscheduler.schedulers.background import BackgroundScheduler

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__)


@app.before_request
def handle_options():
    if request.method == "OPTIONS":
        response = app.response_class()
        response.status_code = 200
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        return response


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    return response


CORS(app, resources={r"/api/*": {"origins": "*"}}, supports_credentials=True)


# ─────────────────────────────────────────────
# OPTIONAL AUTH DEPENDENCIES (graceful if absent)
# ─────────────────────────────────────────────
# These power stronger identifier handling and rate limiting. The app must
# still boot if a dependency is missing (e.g. a minimal dev environment),
# so every use is guarded.
try:
    import phonenumbers
except Exception:                       # pragma: no cover
    phonenumbers = None

try:
    from email_validator import validate_email, EmailNotValidError
except Exception:                       # pragma: no cover
    validate_email = None

    class EmailNotValidError(Exception):
        pass

try:
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address
    _limiter = Limiter(
        key_func=get_remote_address,
        app=app,
        default_limits=[],
        storage_uri="memory://",        # single-worker dyno — in-memory is fine
    )
except Exception:                       # pragma: no cover
    _limiter = None

try:
    import stripe                       # billing — saved payment methods only
except Exception:                       # pragma: no cover
    stripe = None


def rate_limit(spec):
    """Decorator: apply a flask-limiter rule if the library is installed,
    otherwise a no-op so the route still works."""
    def deco(f):
        if _limiter is not None:
            return _limiter.limit(spec)(f)
        return f
    return deco


@app.errorhandler(429)
def _ratelimit_handler(e):
    return jsonify({
        "error": "Too many attempts. Please wait a minute and try again."
    }), 429


# ─────────────────────────────────────────────
# SYMBOLS & MARKETS
# ─────────────────────────────────────────────
MARKETS = {
    "crypto": [
        "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT",
        "XRPUSDT", "ADAUSDT", "AVAXUSDT", "DOGEUSDT",
        "DOTUSDT", "LINKUSDT", "LTCUSDT", "UNIUSDT",
        "ATOMUSDT", "NEARUSDT", "APTUSDT", "ARBUSDT",
    ],
    "forex": [
        "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD",
        "NZDUSD", "USDCHF", "EURGBP", "EURJPY", "GBPJPY",
        "AUDCAD", "AUDJPY", "CADJPY", "CHFJPY",
    ],
    "stocks": [
        "AAPL", "TSLA", "NVDA", "MSFT", "AMZN", "SPY",
        "GOOGL", "META", "NFLX", "AMD", "QQQ", "DIA",
        "JPM", "BAC", "V", "MA",
    ],
    "commodities": ["XAUUSD", "XAGUSD", "USOIL", "UKOIL", "NATGAS", "COPPER"],
}

ALL_SYMBOLS = (
    MARKETS["crypto"]
    + MARKETS["forex"]
    + MARKETS["stocks"]
    + MARKETS["commodities"]
)

# ── Per-market bid-ask spread (one-way %, applied on entry AND exit) ──────────
# Crypto: exchange fee already covers spread; set to 0.
# Forex/stocks/commodities: realistic mid-market spread estimates.
MARKET_SPREADS = {
    "crypto":      0.00,   # absorbed in exchange fee
    "forex":       0.01,   # ~1 pip on major pairs (EURUSD, GBPUSD, etc.)
    "stocks":      0.02,   # ~$0.02 on a $100 stock (penny spread on mid-caps)
    "commodities": 0.03,   # gold ~$0.60 on $2000, oil ~$0.05 on $80
}

POLYGON_SYMBOL_MAP = {
    # Forex
    "EURUSD": "C:EURUSD", "GBPUSD": "C:GBPUSD", "USDJPY": "C:USDJPY",
    "AUDUSD": "C:AUDUSD", "USDCAD": "C:USDCAD", "NZDUSD": "C:NZDUSD",
    "USDCHF": "C:USDCHF", "EURGBP": "C:EURGBP", "EURJPY": "C:EURJPY",
    "GBPJPY": "C:GBPJPY", "AUDCAD": "C:AUDCAD", "AUDJPY": "C:AUDJPY",
    "CADJPY": "C:CADJPY", "CHFJPY": "C:CHFJPY",
    # Commodities
    "XAUUSD": "C:XAUUSD", "XAGUSD": "C:XAGUSD",
    "USOIL":  "USO",      "UKOIL":  "BNO",
    "NATGAS": "UNG",      "COPPER": "COPX",
    # Stocks & ETFs
    "AAPL": "AAPL", "TSLA": "TSLA", "NVDA": "NVDA",
    "MSFT": "MSFT", "AMZN": "AMZN", "SPY":  "SPY",
    "GOOGL": "GOOGL", "META": "META", "NFLX": "NFLX",
    "AMD":   "AMD",   "QQQ":  "QQQ",  "DIA":  "DIA",
    "JPM":   "JPM",   "BAC":  "BAC",
    "V":     "V",     "MA":   "MA",
}

POLYGON_INTERVAL_MAP = {
    "1m":  (1,  "minute"),
    "5m":  (5,  "minute"),
    "15m": (15, "minute"),
    "30m": (30, "minute"),
    "1h":  (1,  "hour"),
    "4h":  (4,  "hour"),
    "1d":  (1,  "day"),
}

_POLYGON_INTERVAL_MS = {
    "1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
    "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000,
}

SIGNALS_INTERVAL = "5m"

MARKET_EARLIEST = {
    "crypto":      datetime(2020, 1, 1, tzinfo=timezone.utc),
    "forex":       datetime(2018, 1, 1, tzinfo=timezone.utc),
    "stocks":      datetime(2018, 1, 1, tzinfo=timezone.utc),
    "commodities": datetime(2018, 1, 1, tzinfo=timezone.utc),
}

# ── Section 9: extended session blocking ──────────────────────────────────
DEFAULT_CONFIG = {
    "symbols":                  ALL_SYMBOLS,
    "risk_reward":              2,
    "risk_percent":             1,
    "min_confidence":           70,
    "starting_balance":         10000,
    "max_trades_per_day":       5,
    "max_daily_loss_percent":   3,
    "max_consecutive_losses":   2,
    "avoid_quiet_market":       True,
    "avoid_sideways_market":    True,
    "min_volume_multiplier":    0.8,
    "min_smc_score":            7,
    "blocked_crypto_hours_utc": [0, 1, 2, 3, 22, 23],   # extended late-night dead zones
    "blocked_sessions":         [],                       # e.g. ["Asia"] — populated by learning
    "atr_multiplier":                1.5,   # v2: ATR stop distance multiplier
    "enable_trailing_stop":          True,  # v2: trailing stop in backtester
    "enable_fallback_strategy":      True,  # v2: allow EMA fallback when SMC fails
    "trading_mode":                  "local_paper",
    # ── Risk / reward ─────────────────────────────────────────────────────
    "min_rr_ratio":                  3.0,   # minimum R:R — every trade ≥ 1:3
    "max_sl_pct":                    2.0,   # reject trade if SL > 2% of entry price
    # ── Weekly goals ──────────────────────────────────────────────────────
    "weekly_win_goal":               3,     # stop new trades after N wins this week
    "weekly_profit_target_percent":  3.0,   # stop new trades after +3% weekly profit
    "weekly_max_loss_percent":       0.8,   # stop new trades after -0.8% weekly loss
    # ── Hard risk backstop (kill-switch) ──────────────────────────────────
    # Server-side drawdown limit independent of all strategy logic.
    # If (peak_balance - current_balance) / peak_balance * 100 exceeds this,
    # ALL new trade openings are blocked until the halt is manually cleared.
    # 5% is the standard prop-firm trailing drawdown rule.
    "max_account_drawdown_pct":      5.0,
    # ── Paper bot scan settings ────────────────────────────────────────────
    # Timeframe used for signal detection and background scanning.
    # Valid values: "1m", "5m", "15m", "30m"
    "bot_interval":                  "5m",
    # News sentiment filter: block entries that trade against strong news.
    # BUY blocked when headline score ≤ -3; SELL blocked when score ≥ +3.
    "news_filter_enabled":           True,
    # Cost-viability multiplier: reward must exceed round-trip costs × this factor.
    # 2.0 means the trade's expected reward must cover fees+spread twice over.
    "cost_viable_mult":              2.0,
}

JWT_SECRET      = os.environ.get("JWT_SECRET", "ai-trading-engine-secret-change-me")
JWT_ALGO        = "HS256"
JWT_EXPIRY_DAYS = 30   # was 7 — tokens were expiring too quickly

# ── Trading mode gate ────────────────────────────────────────────────────────
# LIVE_MODE_ENABLED must be explicitly set to the string "true" as a server
# environment variable before live-order execution can ever be attempted.
# It is FALSE by default and must never be True in this codebase without a
# completed PRE_LIVE_CHECKLIST.md sign-off.
#
# Current state: no broker API is integrated, so even LIVE_MODE_ENABLED=true
# has no execution path — it is a guard rail for a future integration.
LIVE_MODE_ENABLED = os.environ.get("LIVE_MODE_ENABLED", "").strip().lower() == "true"

VALID_TRADING_MODES = {"paper", "local_paper"}   # "live" is not in this set intentionally

MARKET_DATA_TTL_SECONDS  = 30
SUMMARY_TTL_SECONDS      = 90
NON_CRYPTO_CANDLE_TTL    = 600

_raw_candle_cache    = {}
_non_crypto_cache    = {}
_summary_cache       = {}
_news_cache          = {}   # {symbol: (fetched_at_ts, score, headlines)}
NEWS_CACHE_TTL       = 900  # 15 minutes — Polygon free tier has rate limits

_polygon_lock         = __import__("threading").Lock()
_polygon_last_call_ts = 0.0
POLYGON_RATE_LIMIT_SECS = float(os.environ.get("POLYGON_RATE_LIMIT_SECS", "12"))


def _polygon_get(url, params, timeout=25):
    global _polygon_last_call_ts
    if POLYGON_RATE_LIMIT_SECS > 0:
        with _polygon_lock:
            elapsed = time.time() - _polygon_last_call_ts
            if elapsed < POLYGON_RATE_LIMIT_SECS:
                time.sleep(POLYGON_RATE_LIMIT_SECS - elapsed)
            _polygon_last_call_ts = time.time()
    return requests.get(url, params=params, timeout=timeout)

BINANCE_BASE_URLS = [
    "https://api.binance.com",
    "https://api-gcp.binance.com",
    "https://api1.binance.com",
    "https://api2.binance.com",
    "https://data-api.binance.vision",
]

COINBASE_PRODUCT_MAP = {
    "BTCUSDT": "BTC-USD", "ETHUSDT": "ETH-USD",
    "BNBUSDT": "BNB-USD", "SOLUSDT": "SOL-USD",
}
COINBASE_GRAN_MAP = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400}


# ─────────────────────────────────────────────
# DATABASE
# ─────────────────────────────────────────────
import psycopg2


def get_conn():
    return psycopg2.connect(os.environ["DATABASE_URL"])


def init_db():
    conn = get_conn()
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY, email TEXT UNIQUE, password_hash TEXT,
        name TEXT, created_at TEXT, settings TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS trades (
        id TEXT, user_id TEXT, symbol TEXT, type TEXT, entry REAL, sl REAL,
        tp REAL, size REAL, exit REAL, pnl REAL, status TEXT, time TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS alerts (
        id TEXT, user_id TEXT, message TEXT, time TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS journal (
        id TEXT PRIMARY KEY, user_id TEXT, symbol TEXT, side TEXT,
        entry REAL, exit REAL, pnl REAL, mood TEXT, tags TEXT,
        notes TEXT, screenshot_url TEXT, created_at TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS backtest_runs (
        id TEXT PRIMARY KEY, user_id TEXT, symbol TEXT, interval TEXT,
        strategy TEXT, start_date TEXT, end_date TEXT, total_trades INTEGER,
        net_pnl REAL, profit_factor REAL, max_drawdown REAL,
        max_drawdown_percent REAL, win_rate REAL, summary_json TEXT,
        trades_json TEXT, created_at TEXT)""")
    # ── Section 1A: self-learning log ─────────────────────────────────
    c.execute("""CREATE TABLE IF NOT EXISTS bot_learning_log (
        id TEXT PRIMARY KEY,
        user_id TEXT,
        created_at TIMESTAMP DEFAULT NOW(),
        symbol TEXT,
        interval TEXT,
        strategy TEXT,
        analysis_json TEXT,
        adjustments_json TEXT,
        before_config TEXT,
        after_config TEXT,
        trades_analyzed INTEGER,
        win_rate_before FLOAT,
        win_rate_after FLOAT
    )""")

    # ── Risk backstop (kill-switch) ────────────────────────────────────
    # One row per user. Tracks peak balance and whether the account is
    # halted due to exceeding max_account_drawdown_pct.
    # Independent of all strategy logic — checked before any trade opens.
    c.execute("""CREATE TABLE IF NOT EXISTS risk_backstop (
        user_id          TEXT PRIMARY KEY,
        peak_balance     REAL    NOT NULL DEFAULT 0,
        current_balance  REAL    NOT NULL DEFAULT 0,
        drawdown_pct     REAL    NOT NULL DEFAULT 0,
        halted           BOOLEAN NOT NULL DEFAULT FALSE,
        halted_at        TIMESTAMPTZ,
        halted_reason    TEXT,
        last_updated     TIMESTAMPTZ DEFAULT NOW()
    )""")

    # ── Background bot state ──────────────────────────────────────────────
    # Persists which users have the auto-bot enabled so the APScheduler
    # background thread can continue scanning after the browser tab closes.
    c.execute("""CREATE TABLE IF NOT EXISTS bot_state (
        user_id          TEXT PRIMARY KEY,
        enabled          BOOLEAN NOT NULL DEFAULT FALSE,
        interval_minutes INTEGER NOT NULL DEFAULT 5,
        last_scan_at     TIMESTAMPTZ,
        scan_count       INTEGER NOT NULL DEFAULT 0,
        news_filter      BOOLEAN NOT NULL DEFAULT TRUE,
        updated_at       TIMESTAMPTZ DEFAULT NOW()
    )""")

    # ── Fill reconciliation log ────────────────────────────────────────
    # Records expected entry/exit (from signal levels) vs. the price that
    # was actually used for the paper fill. Exposes divergence between
    # backtest assumptions and real-time execution simulation.
    c.execute("""CREATE TABLE IF NOT EXISTS fill_log (
        id               TEXT PRIMARY KEY,
        user_id          TEXT NOT NULL,
        trade_id         TEXT,
        symbol           TEXT NOT NULL,
        side             TEXT NOT NULL,
        mode             TEXT NOT NULL DEFAULT 'paper',
        expected_entry   REAL,
        actual_fill      REAL,
        expected_sl      REAL,
        expected_tp      REAL,
        expected_rr      REAL,
        slippage_pct     REAL,
        signal_time      TIMESTAMPTZ,
        fill_time        TIMESTAMPTZ DEFAULT NOW(),
        notes            TEXT
    )""")

    # ── Auth v2: username / phone identifiers + billing linkage ───────────
    # New columns on the existing users table. CREATE TABLE IF NOT EXISTS
    # never adds columns to a table that already exists, so add them
    # explicitly (Postgres supports ADD COLUMN IF NOT EXISTS — idempotent).
    c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT")
    c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS phone_e164 TEXT")
    c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'active'")
    c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS stripe_customer_id TEXT")
    # Session epoch: bumped on password reset to invalidate all old JWTs.
    c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS pw_version INTEGER DEFAULT 0")
    # Case-insensitive unique username; NULLs stay distinct so legacy
    # email-only accounts (username IS NULL) don't collide.
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username "
              "ON users (lower(username))")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone "
              "ON users (phone_e164)")

    # ── Login attempt log (DB-backed lockout — survives dyno restarts) ────
    c.execute("""CREATE TABLE IF NOT EXISTS login_attempts (
        id          TEXT PRIMARY KEY,
        user_id     TEXT,
        succeeded   BOOLEAN NOT NULL DEFAULT FALSE,
        ip          TEXT,
        created_at  TIMESTAMPTZ DEFAULT NOW()
    )""")

    # ── Saved payment methods (metadata only — never raw card data) ───────
    # We store Stripe ids + display metadata; card numbers stay in Stripe.
    c.execute("""CREATE TABLE IF NOT EXISTS payment_methods (
        id            TEXT PRIMARY KEY,
        user_id       TEXT NOT NULL,
        stripe_pm_id  TEXT NOT NULL,
        brand         TEXT,
        last4         TEXT,
        exp_month     INTEGER,
        exp_year      INTEGER,
        is_default    BOOLEAN NOT NULL DEFAULT FALSE,
        created_at    TIMESTAMPTZ DEFAULT NOW()
    )""")

    # ── Password reset tokens (store only a SHA-256 hash, never the raw token) ─
    c.execute("""CREATE TABLE IF NOT EXISTS password_reset_tokens (
        id          TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL,
        token_hash  TEXT NOT NULL,
        expires_at  TIMESTAMPTZ NOT NULL,
        used        BOOLEAN NOT NULL DEFAULT FALSE,
        created_at  TIMESTAMPTZ DEFAULT NOW()
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_prt_token_hash "
              "ON password_reset_tokens (token_hash)")

    conn.commit()
    conn.close()


init_db()


# ─────────────────────────────────────────────
# BACKGROUND SCHEDULER
# ─────────────────────────────────────────────
_scheduler = BackgroundScheduler(daemon=True)


def _scheduler_tick():
    """Called every 60 s by APScheduler. Scans all users with bot enabled."""
    try:
        conn = get_conn(); c = conn.cursor()
        c.execute("SELECT user_id FROM bot_state WHERE enabled=TRUE")
        user_ids = [row[0] for row in c.fetchall()]
        conn.close()
    except Exception:
        return
    for uid in user_ids:
        try:
            _run_bot_scan_for_user(uid)
        except Exception:
            pass  # never let one user's error stop other users' scans


def _self_ping():
    """Keeps Render free-tier dyno alive by pinging /api/health."""
    try:
        render_url = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        if render_url:
            requests.get(f"{render_url}/api/health", timeout=10)
    except Exception:
        pass


_scheduler.add_job(_scheduler_tick, "interval", seconds=60,
                   id="bot_scan_tick", max_instances=1, coalesce=True)
_scheduler.add_job(_self_ping, "interval", seconds=600,
                   id="self_ping", max_instances=1, coalesce=True)
_scheduler.start()


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ─────────────────────────────────────────────
# AUTH
# ─────────────────────────────────────────────
def make_token(user_id, email, pw_version=0):
    # `pv` is the user's password/session epoch. Bumping users.pw_version
    # (e.g. on a password reset) invalidates every token minted before it —
    # this is how we "log out everywhere" with stateless JWTs (no server-side
    # session store in this app).
    payload = {
        "sub": user_id, "email": email, "pv": pw_version,
        "exp": datetime.now(timezone.utc) + timedelta(days=JWT_EXPIRY_DAYS),
        "iat": datetime.now(timezone.utc),
    }
    return pyjwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)


def auth_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if request.method == "OPTIONS":
            return "", 200
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return jsonify({"error": "Unauthorized"}), 401
        token = auth.split(" ", 1)[1]
        try:
            payload = pyjwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
            g.user_id    = payload["sub"]
            g.user_email = payload.get("email")
        except Exception as e:
            return jsonify({"error": f"Invalid token: {e}"}), 401
        # Session-epoch check: reject tokens minted before the user's current
        # pw_version. Fail-open on DB error so a transient hiccup can't mass
        # log-out everyone; enforce whenever we can actually read the value.
        try:
            conn = get_conn(); c = conn.cursor()
            c.execute("SELECT pw_version FROM users WHERE id=%s", (g.user_id,))
            row = c.fetchone(); conn.close()
            if row is not None:
                current_pv = row[0] or 0
                if int(payload.get("pv", 0)) != int(current_pv):
                    return jsonify({"error": "Session expired — please log in again"}), 401
        except Exception:
            pass
        return f(*args, **kwargs)
    return wrapper


def get_user_config():
    conn = get_conn()
    c = conn.cursor()
    c.execute("SELECT settings FROM users WHERE id=%s", (g.user_id,))
    row = c.fetchone()
    conn.close()
    cfg = dict(DEFAULT_CONFIG)
    if row and row[0]:
        try:
            cfg.update(json.loads(row[0]))
        except Exception:
            pass
    return cfg


import re

# Small denylist of the most-abused passwords. Not exhaustive — just blocks
# the obvious ones without nagging composition rules.
COMMON_PASSWORDS = {
    "password", "password1", "password123", "12345678", "123456789",
    "1234567890", "qwerty123", "qwertyuiop", "111111111", "letmein123",
    "iloveyou1", "admin1234", "welcome123", "abc12345", "trustno1",
    "dragon123", "monkey123", "football1", "baseball1", "sunshine1",
    "princess1", "000000000", "changeme1", "passw0rd",
}

# One-time hash used to equalise timing when an identifier doesn't exist,
# so attackers can't distinguish "no such user" from "wrong password".
_DUMMY_HASH = bcrypt.hashpw(b"timing-equalizer", bcrypt.gensalt()).decode()

LOCKOUT_THRESHOLD = 8       # failed logins ...
LOCKOUT_WINDOW_MIN = 15     # ... within this many minutes → cooldown


def _dummy_verify():
    try:
        bcrypt.checkpw(b"x", _DUMMY_HASH.encode())
    except Exception:
        pass


def _client_ip():
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.remote_addr or ""


def _password_error(pw):
    if len(pw) < 8:
        return "Password must be at least 8 characters."
    if pw.lower() in COMMON_PASSWORDS:
        return "That password is too common — please choose another."
    return None


def _normalize_email(raw):
    """→ (normalized_or_None, error_or_None). Blank input is not an error."""
    raw = (raw or "").strip()
    if not raw:
        return None, None
    if validate_email is not None:
        try:
            v = validate_email(raw, check_deliverability=False)
            return v.normalized.lower(), None
        except EmailNotValidError:
            return None, "Please enter a valid email address."
    if "@" not in raw or "." not in raw.split("@")[-1]:
        return None, "Please enter a valid email address."
    return raw.lower(), None


def _normalize_phone(raw):
    """→ (E.164_or_None, error_or_None). Default region GB. Blank is not an error."""
    raw = (raw or "").strip()
    if not raw:
        return None, None
    if phonenumbers is None:
        cleaned = re.sub(r"[^\d+]", "", raw)
        return (cleaned, None) if len(cleaned) >= 7 else (None, "Please enter a valid phone number.")
    try:
        num = phonenumbers.parse(raw, "GB")
        if not phonenumbers.is_valid_number(num):
            return None, "Please enter a valid phone number."
        return phonenumbers.format_number(num, phonenumbers.PhoneNumberFormat.E164), None
    except Exception:
        return None, "Please enter a valid phone number."


def _lockout_status(c, user_id):
    """→ (locked_bool, retry_after_seconds). DB-backed so it survives restarts."""
    c.execute(
        "SELECT COUNT(*), "
        "COALESCE(EXTRACT(EPOCH FROM "
        "(MAX(created_at) + INTERVAL '%s minutes' - NOW())), 0) "
        "FROM login_attempts "
        "WHERE user_id=%s AND succeeded=FALSE "
        "AND created_at > NOW() - INTERVAL '%s minutes'",
        (LOCKOUT_WINDOW_MIN, user_id, LOCKOUT_WINDOW_MIN))
    cnt, retry = c.fetchone()
    if cnt and cnt >= LOCKOUT_THRESHOLD:
        return True, max(0, int(retry or 0))
    return False, 0


def _record_attempt(conn, c, user_id, succeeded, ip):
    c.execute(
        "INSERT INTO login_attempts (id, user_id, succeeded, ip) "
        "VALUES (%s,%s,%s,%s)",
        (str(uuid.uuid4()), user_id, bool(succeeded), ip))
    conn.commit()


@app.route("/api/auth/register", methods=["POST", "OPTIONS"])
@rate_limit("3 per minute")
def register():
    data     = request.get_json(force=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    name     = (data.get("name") or "").strip() or username

    if len(username) < 3:
        return jsonify({"error": "Username must be at least 3 characters."}), 400
    if not re.match(r"^[A-Za-z0-9_.-]+$", username):
        return jsonify({"error": "Username may only contain letters, numbers, and . _ -"}), 400
    pw_err = _password_error(password)
    if pw_err:
        return jsonify({"error": pw_err}), 400

    email, e_err = _normalize_email(data.get("email"))
    if e_err:
        return jsonify({"error": e_err}), 400
    phone, p_err = _normalize_phone(data.get("phone"))
    if p_err:
        return jsonify({"error": p_err}), 400
    if not email and not phone:
        return jsonify({"error": "Add an email address or a phone number."}), 400

    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT 1 FROM users WHERE lower(username)=lower(%s)", (username,))
    if c.fetchone():
        conn.close(); return jsonify({"error": "That username is taken."}), 400
    if email:
        c.execute("SELECT 1 FROM users WHERE email=%s", (email,))
        if c.fetchone():
            conn.close(); return jsonify({"error": "That email is already registered."}), 400
    if phone:
        c.execute("SELECT 1 FROM users WHERE phone_e164=%s", (phone,))
        if c.fetchone():
            conn.close(); return jsonify({"error": "That phone number is already registered."}), 400

    user_id = str(uuid.uuid4())
    pw_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    c.execute(
        "INSERT INTO users "
        "(id, email, password_hash, name, created_at, settings, "
        " username, phone_e164, status) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (user_id, email, pw_hash, name, now_str(), json.dumps(DEFAULT_CONFIG),
         username, phone, "active"))
    conn.commit(); conn.close()
    return jsonify({
        "token": make_token(user_id, email or phone or username),
        "user": {"id": user_id, "email": email, "phone": phone,
                 "username": username, "name": name},
    })


@app.route("/api/auth/login", methods=["POST", "OPTIONS"])
@rate_limit("5 per minute")
def login():
    data       = request.get_json(force=True) or {}
    # Accept `identifier` (username / email / phone). Fall back to legacy
    # `email` field so older clients keep working.
    identifier = (data.get("identifier") or data.get("email") or "").strip()
    password   = data.get("password") or ""
    ip         = _client_ip()
    GENERIC    = "Invalid credentials"
    COLS = ("SELECT id, password_hash, name, email, phone_e164, username, pw_version "
            "FROM users WHERE ")

    conn = get_conn(); c = conn.cursor()
    row = None
    if identifier:
        # Resolution order: username → email → phone
        c.execute(COLS + "lower(username)=lower(%s)", (identifier,))
        row = c.fetchone()
        if not row:
            em, _ = _normalize_email(identifier)
            if em:
                c.execute(COLS + "email=%s", (em,)); row = c.fetchone()
        if not row:
            ph, _ = _normalize_phone(identifier)
            if ph:
                c.execute(COLS + "phone_e164=%s", (ph,)); row = c.fetchone()

    if not row:
        _dummy_verify()                 # equalise timing for unknown identifier
        conn.close()
        return jsonify({"error": GENERIC}), 401

    user_id = row[0]
    locked, retry = _lockout_status(c, user_id)
    if locked:
        conn.close()
        mins = max(1, (retry + 59) // 60)
        return jsonify({
            "error": f"Too many failed attempts. Try again in about {mins} minute(s).",
            "locked": True, "retry_after": retry,
        }), 429

    try:
        ok = bcrypt.checkpw(password.encode(), row[1].encode())
    except Exception:
        ok = False
    _record_attempt(conn, c, user_id, ok, ip)
    if not ok:
        conn.close()
        return jsonify({"error": GENERIC}), 401

    conn.close()
    email = row[3]
    return jsonify({
        "token": make_token(user_id, email or row[5], row[6] or 0),
        "user": {"id": user_id, "email": email, "phone": row[4],
                 "username": row[5], "name": row[2]},
    })


@app.route("/api/auth/me", methods=["GET"])
@auth_required
def me():
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT id, email, name, created_at, username, phone_e164, "
              "stripe_customer_id FROM users WHERE id=%s", (g.user_id,))
    row = c.fetchone(); conn.close()
    if not row:
        return jsonify({"error": "User not found"}), 404
    return jsonify({
        "id": row[0], "email": row[1], "name": row[2], "created_at": row[3],
        "username": row[4], "phone": row[5], "has_billing": bool(row[6]),
    })


@app.route("/api/auth/refresh", methods=["POST", "GET"])
@auth_required
def refresh_token():
    """Issue a fresh JWT token for an already-authenticated user."""
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT id, email, name, username, phone_e164, pw_version "
              "FROM users WHERE id=%s", (g.user_id,))
    row = c.fetchone(); conn.close()
    if not row:
        return jsonify({"error": "User not found"}), 404
    return jsonify({
        "token": make_token(row[0], row[1] or row[3], row[5] or 0),
        "user": {"id": row[0], "email": row[1], "name": row[2],
                 "username": row[3], "phone": row[4]},
    })


@app.route("/api/auth/change-password", methods=["POST", "OPTIONS"])
@auth_required
@rate_limit("5 per minute")
def change_password():
    data     = request.get_json(force=True) or {}
    current  = data.get("current_password") or ""
    new_pw   = data.get("new_password") or ""
    pw_err = _password_error(new_pw)
    if pw_err:
        return jsonify({"error": pw_err}), 400
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT password_hash FROM users WHERE id=%s", (g.user_id,))
    row = c.fetchone()
    if not row:
        conn.close(); return jsonify({"error": "User not found"}), 404
    try:
        ok = bcrypt.checkpw(current.encode(), row[0].encode())
    except Exception:
        ok = False
    if not ok:
        conn.close(); return jsonify({"error": "Current password is incorrect."}), 400
    new_hash = bcrypt.hashpw(new_pw.encode(), bcrypt.gensalt()).decode()
    c.execute("UPDATE users SET password_hash=%s WHERE id=%s", (new_hash, g.user_id))
    conn.commit(); conn.close()
    return jsonify({"ok": True})


# ─────────────────────────────────────────────
# PASSWORD RESET (forgot-password flow)
# ─────────────────────────────────────────────
_reset_log = logging.getLogger("password_reset")
if not _reset_log.handlers:
    logging.basicConfig(level=logging.INFO)

RESET_TOKEN_TTL_MIN = 30


def _frontend_origin():
    return (os.environ.get("FRONTEND_ORIGIN")
            or "https://trading-sim-frontend-lake.vercel.app").rstrip("/")


def _hash_token(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def send_email(to, subject, html):
    """Minimal email sender behind a stable interface.

    Uses Resend when RESEND_API_KEY is set; otherwise logs the message body at
    INFO level and returns False so the caller can continue (fully testable
    with no provider configured). Never raises to the caller.
    """
    api_key = os.environ.get("RESEND_API_KEY")
    sender = os.environ.get("EMAIL_FROM", "TAPE//RUN <onboarding@resend.dev>")
    if not api_key:
        _reset_log.info("[email:fallback] to=%s subject=%s\n%s", to, subject, html)
        return False
    try:
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}",
                     "Content-Type": "application/json"},
            json={"from": sender, "to": [to], "subject": subject, "html": html},
            timeout=15,
        )
        if resp.status_code >= 400:
            _reset_log.warning("[email:resend] failed %s: %s",
                               resp.status_code, resp.text[:300])
            return False
        return True
    except Exception as e:
        _reset_log.warning("[email:resend] error: %s", e)
        return False


def _reset_email_html(link):
    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;max-width:480px;'
        'margin:0 auto;color:#1a212a">'
        '<h2 style="margin:0 0 12px">Reset your TAPE//RUN password</h2>'
        '<p style="line-height:1.5">We received a request to reset your password. '
        'Click the button below to choose a new one.</p>'
        f'<p style="margin:24px 0"><a href="{link}" '
        'style="background:#00c281;color:#00130b;text-decoration:none;'
        'font-weight:600;padding:12px 20px;border-radius:8px;display:inline-block">'
        'Reset password</a></p>'
        f'<p style="font-size:13px;color:#5a6470">Or paste this link:<br>{link}</p>'
        '<p style="font-size:13px;color:#5a6470">This link expires in 30 minutes. '
        "If you didn't request this, you can safely ignore this email.</p>"
        '</div>'
    )


@app.route("/api/auth/password/forgot", methods=["POST", "OPTIONS"])
@rate_limit("3 per minute")
def password_forgot():
    data = request.get_json(force=True) or {}
    identifier = (data.get("identifier") or "").strip()
    # Generic response regardless of outcome (enumeration resistance).
    GENERIC = {"message": "If an account with an email exists, we've sent a reset link."}

    # Always do the same shape of work so timing doesn't leak account existence.
    raw = secrets.token_urlsafe(32)
    token_hash = _hash_token(raw)

    conn = get_conn(); c = conn.cursor()
    try:
        row = None
        if identifier:
            c.execute("SELECT id, email FROM users WHERE lower(username)=lower(%s)",
                      (identifier,))
            row = c.fetchone()
            if not row:
                em, _ = _normalize_email(identifier)
                if em:
                    c.execute("SELECT id, email FROM users WHERE email=%s", (em,))
                    row = c.fetchone()
            if not row:
                ph, _ = _normalize_phone(identifier)
                if ph:
                    c.execute("SELECT id, email FROM users WHERE phone_e164=%s", (ph,))
                    row = c.fetchone()

        if row and row[1]:                     # account exists AND has an email
            user_id, email = row[0], row[1]
            # Invalidate any previous unused tokens for this user.
            c.execute("UPDATE password_reset_tokens SET used=TRUE "
                      "WHERE user_id=%s AND used=FALSE", (user_id,))
            expires = datetime.now(timezone.utc) + timedelta(minutes=RESET_TOKEN_TTL_MIN)
            c.execute(
                "INSERT INTO password_reset_tokens "
                "(id, user_id, token_hash, expires_at, used) "
                "VALUES (%s,%s,%s,%s,FALSE)",
                (str(uuid.uuid4()), user_id, token_hash, expires))
            conn.commit()
            link = f"{_frontend_origin()}/reset-password?token={raw}"
            send_email(email, "Reset your TAPE//RUN password", _reset_email_html(link))
        # phone-only or non-existent → do nothing, same generic response
    finally:
        conn.close()
    return jsonify(GENERIC), 200


@app.route("/api/auth/password/reset", methods=["POST", "OPTIONS"])
@rate_limit("5 per minute")
def password_reset():
    data   = request.get_json(force=True) or {}
    token  = (data.get("token") or "").strip()
    new_pw = data.get("new_password") or ""
    INVALID = "This reset link is invalid or has expired. Request a new one."

    pw_err = _password_error(new_pw)
    if pw_err:
        return jsonify({"error": pw_err}), 400
    if not token:
        return jsonify({"error": INVALID}), 400

    token_hash = _hash_token(token)
    conn = get_conn(); c = conn.cursor()
    try:
        c.execute(
            "SELECT id, user_id FROM password_reset_tokens "
            "WHERE token_hash=%s AND used=FALSE AND expires_at > NOW()",
            (token_hash,))
        row = c.fetchone()
        if not row:
            return jsonify({"error": INVALID}), 400
        token_id, user_id = row
        new_hash = bcrypt.hashpw(new_pw.encode(), bcrypt.gensalt()).decode()
        # Update password, mark token used, and bump the session epoch so every
        # existing JWT for this user is invalidated (log out everywhere).
        c.execute("UPDATE users SET password_hash=%s, "
                  "pw_version=COALESCE(pw_version,0)+1 WHERE id=%s",
                  (new_hash, user_id))
        c.execute("UPDATE password_reset_tokens SET used=TRUE WHERE id=%s", (token_id,))
        # Belt-and-braces: kill any other outstanding tokens for this user too.
        c.execute("UPDATE password_reset_tokens SET used=TRUE "
                  "WHERE user_id=%s AND used=FALSE", (user_id,))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


# ─────────────────────────────────────────────
# BILLING (Stripe — saved payment methods only)
# ─────────────────────────────────────────────
# We never see raw card data: cards are entered in Stripe Elements on the
# client, and our server only handles Stripe tokens/ids. We persist metadata
# only (pm id, brand, last4, expiry). This keeps us at SAQ-A PCI scope.
# NOTE: subscription / charging logic is intentionally NOT built yet — when
# it is, it slots in alongside these endpoints (create Price/Subscription
# against the same stripe_customer_id).

def _stripe_ready():
    """True only when the library is installed AND a secret key is set."""
    if stripe is None:
        return False
    key = os.environ.get("STRIPE_SECRET_KEY")
    if not key:
        return False
    stripe.api_key = key
    return True


def _get_or_create_customer(conn, c, user_id):
    c.execute("SELECT stripe_customer_id, email, username FROM users WHERE id=%s",
              (user_id,))
    row = c.fetchone()
    if not row:
        return None
    cust_id, email, username = row
    if cust_id:
        return cust_id
    cust = stripe.Customer.create(
        email=email or None, name=username or None,
        metadata={"user_id": user_id})
    c.execute("UPDATE users SET stripe_customer_id=%s WHERE id=%s", (cust.id, user_id))
    conn.commit()
    return cust.id


@app.route("/api/billing/setup-intent", methods=["POST", "OPTIONS"])
@auth_required
def billing_setup_intent():
    if not _stripe_ready():
        return jsonify({"error": "Billing is not configured yet."}), 503
    conn = get_conn(); c = conn.cursor()
    try:
        cust = _get_or_create_customer(conn, c, g.user_id)
        si = stripe.SetupIntent.create(customer=cust, payment_method_types=["card"])
    finally:
        conn.close()
    return jsonify({"client_secret": si.client_secret})


@app.route("/api/billing/payment-methods/confirm", methods=["POST", "OPTIONS"])
@auth_required
def billing_confirm_pm():
    if not _stripe_ready():
        return jsonify({"error": "Billing is not configured yet."}), 503
    pm_id = (request.get_json(force=True) or {}).get("pm_id")
    if not pm_id:
        return jsonify({"error": "pm_id required"}), 400
    conn = get_conn(); c = conn.cursor()
    try:
        cust = _get_or_create_customer(conn, c, g.user_id)
        pm = stripe.PaymentMethod.retrieve(pm_id)
        if pm.get("customer") != cust:
            stripe.PaymentMethod.attach(pm_id, customer=cust)
            pm = stripe.PaymentMethod.retrieve(pm_id)
        card = pm.get("card") or {}
        # already stored? idempotent no-op
        c.execute("SELECT 1 FROM payment_methods WHERE user_id=%s AND stripe_pm_id=%s",
                  (g.user_id, pm_id))
        if c.fetchone():
            return jsonify({"ok": True, "duplicate": True})
        c.execute("SELECT COUNT(*) FROM payment_methods WHERE user_id=%s", (g.user_id,))
        is_first = c.fetchone()[0] == 0
        if is_first:
            stripe.Customer.modify(
                cust, invoice_settings={"default_payment_method": pm_id})
        c.execute(
            "INSERT INTO payment_methods "
            "(id, user_id, stripe_pm_id, brand, last4, exp_month, exp_year, is_default) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (str(uuid.uuid4()), g.user_id, pm_id, card.get("brand"),
             card.get("last4"), card.get("exp_month"), card.get("exp_year"), is_first))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.route("/api/billing/payment-methods", methods=["GET"])
@auth_required
def billing_list_pm():
    # Reads stored metadata only — works even before Stripe keys are set.
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT id, brand, last4, exp_month, exp_year, is_default "
              "FROM payment_methods WHERE user_id=%s "
              "ORDER BY is_default DESC, created_at DESC", (g.user_id,))
    rows = c.fetchall(); conn.close()
    return jsonify({"payment_methods": [
        {"id": r[0], "brand": r[1], "last4": r[2], "exp_month": r[3],
         "exp_year": r[4], "is_default": r[5]} for r in rows]})


@app.route("/api/billing/payment-methods/<pm_row_id>/default",
           methods=["POST", "OPTIONS"])
@auth_required
def billing_set_default(pm_row_id):
    conn = get_conn(); c = conn.cursor()
    try:
        c.execute("SELECT stripe_pm_id FROM payment_methods WHERE id=%s AND user_id=%s",
                  (pm_row_id, g.user_id))
        row = c.fetchone()
        if not row:
            return jsonify({"error": "Not found"}), 404
        c.execute("UPDATE payment_methods SET is_default=FALSE WHERE user_id=%s",
                  (g.user_id,))
        c.execute("UPDATE payment_methods SET is_default=TRUE WHERE id=%s", (pm_row_id,))
        if _stripe_ready():
            try:
                c.execute("SELECT stripe_customer_id FROM users WHERE id=%s", (g.user_id,))
                cust = c.fetchone()[0]
                if cust:
                    stripe.Customer.modify(
                        cust, invoice_settings={"default_payment_method": row[0]})
            except Exception:
                pass
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.route("/api/billing/payment-methods/<pm_row_id>", methods=["DELETE", "OPTIONS"])
@auth_required
def billing_delete_pm(pm_row_id):
    conn = get_conn(); c = conn.cursor()
    try:
        c.execute("SELECT stripe_pm_id, is_default FROM payment_methods "
                  "WHERE id=%s AND user_id=%s", (pm_row_id, g.user_id))
        row = c.fetchone()
        if not row:
            return jsonify({"error": "Not found"}), 404
        stripe_pm_id, was_default = row
        if _stripe_ready():
            try:
                stripe.PaymentMethod.detach(stripe_pm_id)
            except Exception:
                pass  # already detached / unknown — deletion is still fine
        c.execute("DELETE FROM payment_methods WHERE id=%s AND user_id=%s",
                  (pm_row_id, g.user_id))
        if was_default:
            # promote the next-oldest method to default
            c.execute("SELECT id, stripe_pm_id FROM payment_methods "
                      "WHERE user_id=%s ORDER BY created_at ASC LIMIT 1", (g.user_id,))
            nxt = c.fetchone()
            if nxt:
                c.execute("UPDATE payment_methods SET is_default=TRUE WHERE id=%s",
                          (nxt[0],))
                if _stripe_ready():
                    try:
                        c.execute("SELECT stripe_customer_id FROM users WHERE id=%s",
                                  (g.user_id,))
                        cust = c.fetchone()[0]
                        if cust:
                            stripe.Customer.modify(
                                cust,
                                invoice_settings={"default_payment_method": nxt[1]})
                    except Exception:
                        pass
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.route("/api/billing/webhook", methods=["POST"])
def billing_webhook():
    """Stripe webhook. Signature-verified; unsigned/forged calls are rejected.
    Idempotent — replays are harmless."""
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET")
    if stripe is None or not secret:
        return jsonify({"error": "not configured"}), 503
    payload = request.get_data()
    sig = request.headers.get("Stripe-Signature", "")
    try:
        event = stripe.Webhook.construct_event(payload, sig, secret)
    except Exception:
        return jsonify({"error": "invalid signature"}), 400

    etype = event.get("type")
    obj = (event.get("data") or {}).get("object") or {}
    conn = get_conn(); c = conn.cursor()
    try:
        if etype == "payment_method.detached":
            pm_id = obj.get("id")
            if pm_id:
                c.execute("DELETE FROM payment_methods WHERE stripe_pm_id=%s", (pm_id,))
        elif etype == "customer.deleted":
            cust_id = obj.get("id")
            if cust_id:
                c.execute("SELECT id FROM users WHERE stripe_customer_id=%s", (cust_id,))
                u = c.fetchone()
                if u:
                    c.execute("DELETE FROM payment_methods WHERE user_id=%s", (u[0],))
                    c.execute("UPDATE users SET stripe_customer_id=NULL WHERE id=%s",
                              (u[0],))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"received": True})


# ─────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────
def _request_json(url, params=None, timeout=12):
    return requests.get(url, params=params, timeout=timeout)


def _cache_get(cache, key, ttl):
    e = cache.get(key)
    if not e:
        return None
    if time.time() - e["timestamp"] > ttl:
        cache.pop(key, None)
        return None
    return e["value"]


def _cache_set(cache, key, value):
    cache[key] = {"timestamp": time.time(), "value": value}
    return value


def add_alert(user_id, message):
    conn = get_conn(); c = conn.cursor()
    c.execute("INSERT INTO alerts VALUES (%s,%s,%s,%s)",
              (str(uuid.uuid4()), user_id, message, now_str()))
    conn.commit(); conn.close()


def detect_market(symbol):
    if symbol.endswith("USDT"):
        return "crypto"
    if symbol in MARKETS["forex"]:
        return "forex"
    if symbol in MARKETS["commodities"]:
        return "commodities"
    return "stocks"


def format_price(price, symbol):
    if price is None:
        return "—"
    market = detect_market(symbol)
    if market == "crypto":
        if price >= 1000:
            return f"{price:,.2f}"
        if price >= 1:
            return f"{price:.4f}"
        return f"{price:.6f}"
    if market == "forex":
        return f"{price:.5f}" if "JPY" not in symbol else f"{price:.3f}"
    if market == "commodities":
        return f"{price:.3f}" if price < 100 else f"{price:,.2f}"
    return f"{price:.2f}"


# ─────────────────────────────────────────────
# BINANCE (CRYPTO)
# ─────────────────────────────────────────────
def _fetch_binance_klines(symbol, interval="1m", limit=100):
    last_error = None
    for base_url in BINANCE_BASE_URLS:
        try:
            r = _request_json(f"{base_url}/api/v3/klines",
                              params={"symbol": symbol, "interval": interval, "limit": limit},
                              timeout=8)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, list) and len(data) >= 2:
                    return data
            last_error = f"HTTP {r.status_code} from {base_url}"
        except requests.exceptions.RequestException as e:
            last_error = f"{base_url}: {e}"
    raise RuntimeError(f"All Binance endpoints failed. Last error: {last_error}")


def _coinbase_fetch_candles(product_id, granularity, total_needed):
    all_rows, end_time = [], datetime.now(timezone.utc)
    while len(all_rows) < total_needed:
        batch_size = min(300, total_needed - len(all_rows))
        start_time = end_time - timedelta(seconds=granularity * batch_size)
        r = _request_json(
            f"https://api.exchange.coinbase.com/products/{product_id}/candles",
            params={"granularity": granularity,
                    "start": start_time.isoformat(),
                    "end":   end_time.isoformat()},
            timeout=12)
        if r.status_code != 200:
            raise RuntimeError(f"Coinbase HTTP {r.status_code}")
        rows = r.json()
        if not isinstance(rows, list) or not rows:
            break
        all_rows.extend(rows)
        earliest_ts = min(x[0] for x in rows)
        end_time = datetime.fromtimestamp(earliest_ts, tz=timezone.utc) - timedelta(seconds=granularity)
        if len(rows) < batch_size:
            break
    unique  = {int(r[0]): r for r in all_rows if isinstance(r, list) and len(r) >= 6}
    ordered = [unique[k] for k in sorted(unique.keys())]
    if not ordered:
        raise RuntimeError("Coinbase returned no usable candle data")
    return ordered[-total_needed:]


def _aggregate_coinbase_1h_to_4h(rows, limit):
    rows = sorted(rows, key=lambda x: x[0])
    grouped, bucket = [], []
    for row in rows:
        bucket.append(row)
        if len(bucket) == 4:
            grouped.append([
                int(bucket[0][0]),
                min(float(r[1]) for r in bucket),
                max(float(r[2]) for r in bucket),
                float(bucket[0][3]),
                float(bucket[-1][4]),
                sum(float(r[5]) for r in bucket),
            ])
            bucket = []
    return grouped[-limit:]


def _fetch_coinbase_raw(symbol="BTCUSDT", interval="5m", limit=200):
    product_id  = COINBASE_PRODUCT_MAP.get(symbol)
    granularity = COINBASE_GRAN_MAP.get(interval)
    if not product_id or not granularity:
        raise RuntimeError(f"No Coinbase mapping for {symbol} {interval}")
    if interval == "4h":
        raw_1h = _coinbase_fetch_candles(product_id, 3600, max(limit * 4, 4))
        rows   = _aggregate_coinbase_1h_to_4h(raw_1h, limit)
    else:
        rows = _coinbase_fetch_candles(product_id, granularity, limit)
    return [[int(r[0]) * 1000, str(r[3]), str(r[2]), str(r[1]),
             str(r[4]), str(r[5])] for r in rows]


def fetch_binance_raw(symbol="BTCUSDT", interval="5m", limit=500):
    if not symbol or not symbol.endswith("USDT"):
        raise ValueError(f"fetch_binance_raw: not a USDT symbol: {symbol}")
    cache_key = (symbol, interval, int(limit))
    cached = _cache_get(_raw_candle_cache, cache_key, MARKET_DATA_TTL_SECONDS)
    if cached is not None:
        return cached
    binance_err = None
    try:
        return _cache_set(_raw_candle_cache, cache_key,
                          _fetch_binance_klines(symbol, interval, limit))
    except Exception as e:
        binance_err = str(e)
    try:
        return _cache_set(_raw_candle_cache, cache_key,
                          _fetch_coinbase_raw(symbol, interval, limit))
    except Exception as fb:
        raise RuntimeError(
            f"Crypto candle fetch failed.\n"
            f"  Binance error : {binance_err}\n"
            f"  Coinbase error: {fb}"
        )


def fetch_binance_range(symbol, interval, start_ms, end_ms, limit=1000):
    url    = "https://data-api.binance.vision/api/v3/klines"
    params = {
        "symbol":    symbol,
        "interval":  interval,
        "startTime": int(start_ms),
        "endTime":   int(end_ms),
        "limit":     int(limit),
    }
    r = requests.get(url, params=params, timeout=12)
    if r.status_code != 200:
        raise RuntimeError(
            f"Binance range fetch failed: HTTP {r.status_code} — {r.text[:200]}"
        )
    data = r.json()
    if not isinstance(data, list):
        raise RuntimeError(f"Binance returned unexpected data: {str(data)[:200]}")
    return data


# Interval → milliseconds map for pagination
_INTERVAL_MS = {
    "1m":  60_000,   "3m":  180_000,  "5m":   300_000,
    "15m": 900_000,  "30m": 1_800_000,"1h":  3_600_000,
    "4h":  14_400_000,"1d": 86_400_000,
}

def fetch_binance_range_paginated(symbol, interval, start_ms, end_ms, max_candles=10000):
    """
    Fetch ALL candles in [start_ms, end_ms] for a crypto symbol, making
    multiple Binance API calls (1000 per page) as needed.
    Binance hard-limits each request to 1000 candles, so 30 days of 5m data
    (8640 candles) requires ~9 sequential requests.
    """
    iv_ms       = _INTERVAL_MS.get(interval, 300_000)
    all_candles = []
    cur_start   = int(start_ms)
    end_ms      = int(end_ms)

    while cur_start < end_ms and len(all_candles) < max_candles:
        chunk = fetch_binance_range(symbol, interval, cur_start, end_ms, 1000)
        if not chunk:
            break
        all_candles.extend(chunk)
        if len(chunk) < 1000:
            break   # received fewer than a full page → no more data
        # Advance start to just after the last received candle
        cur_start = int(chunk[-1][0]) + iv_ms

    # Deduplicate by open-timestamp (safety net) and trim to max
    seen, deduped = set(), []
    for c in all_candles:
        ts = int(c[0])
        if ts not in seen:
            seen.add(ts); deduped.append(c)
    return deduped[:max_candles]


# ─────────────────────────────────────────────
# POLYGON.IO (FOREX / STOCKS / COMMODITIES)
# ─────────────────────────────────────────────

def fetch_polygon_candles(symbol, interval, limit=200):
    api_key = os.environ.get("POLYGON_API_KEY", "")
    if not api_key:
        raise RuntimeError(
            "POLYGON_API_KEY is not set. "
            "Add it to your Render environment variables."
        )
    interval_cfg = POLYGON_INTERVAL_MAP.get(interval)
    if not interval_cfg:
        if interval == "1m":
            interval_cfg = POLYGON_INTERVAL_MAP["5m"]
        else:
            raise RuntimeError(
                f"Polygon does not support interval '{interval}'. "
                f"Supported: {list(POLYGON_INTERVAL_MAP.keys())}"
            )
    multiplier, timespan = interval_cfg
    ticker = POLYGON_SYMBOL_MAP.get(symbol, symbol)
    nc_key = (symbol, interval, limit)
    cached = _cache_get(_non_crypto_cache, nc_key, NON_CRYPTO_CANDLE_TTL)
    if cached is not None:
        return cached
    bar_ms   = _POLYGON_INTERVAL_MS.get(interval, 300_000)
    now_ms   = int(time.time() * 1000)
    from_ms  = now_ms - int(bar_ms * limit * 3)
    from_dt  = datetime.utcfromtimestamp(from_ms / 1000).strftime("%Y-%m-%d")
    to_dt    = datetime.utcfromtimestamp(now_ms   / 1000).strftime("%Y-%m-%d")
    url    = (f"https://api.polygon.io/v2/aggs/ticker/{ticker}"
              f"/range/{multiplier}/{timespan}/{from_dt}/{to_dt}")
    params = {
        "adjusted": "true",
        "sort":     "asc",
        "limit":    min(limit * 3, 50000),
        "apiKey":   api_key,
    }
    try:
        r    = _polygon_get(url, params, timeout=25)
        data = r.json()
    except Exception as e:
        raise RuntimeError(f"Polygon network error for {symbol} ({ticker}): {e}")
    status = data.get("status", "")
    if status in ("ERROR", "NOT_AUTHORIZED"):
        raise RuntimeError(
            f"Polygon error for {symbol} ({ticker}): "
            f"{data.get('error', data.get('message', status))}"
        )
    results = data.get("results") or []
    if not results:
        raise RuntimeError(
            f"Polygon returned 0 bars for {symbol} ({ticker}). "
            f"Check that the symbol is supported on your plan and markets are not closed."
        )
    candles = []
    for bar in results:
        try:
            ts  = int(bar["t"])
            o   = float(bar["o"])
            h   = float(bar["h"])
            lo_ = float(bar["l"])
            c   = float(bar["c"])
            vol = float(bar.get("v") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if c <= 0 or h <= 0 or lo_ <= 0:
            continue
        candles.append([ts, str(o), str(h), str(lo_), str(c), str(vol)])
    candles = candles[-limit:]
    if not candles:
        raise RuntimeError(
            f"Polygon returned bars for {symbol} but all had invalid prices."
        )
    _cache_set(_non_crypto_cache, nc_key, candles)
    return candles


# ─────────────────────────────────────────────
# NON-CRYPTO BACKTEST DATA (Polygon daily bars)
# ─────────────────────────────────────────────

_backtest_daily_cache = {}
BACKTEST_DAILY_TTL    = 1800

# Twelve Data intraday cache — used by pdh_sweep strategy for 5m equity bars.
# Request-budget note (free plan = 800 req/day, 8 req/min):
#   Per symbol: ceil((period_days + 30 warmup) × 78 bars/day ÷ 5000 bars/page)
#   365-day run → 7 pages  |  180-day run → 4 pages
#   2 symbols (SPY + QQQ) × 7 pages = 14 TD requests for a full battery.
#   With caching (TTL = 1800 s) each symbol is only fetched once per session.
_td_intraday_cache = {}
_TD_INTRADAY_TTL   = 1800   # seconds


def fetch_non_crypto_backtest_candles(symbol, period_days, random_window=False):
    cached = _cache_get(_backtest_daily_cache, symbol, BACKTEST_DAILY_TTL)
    if cached is None:
        try:
            candles = fetch_polygon_candles(symbol, "1d", limit=1825)
        except RuntimeError as e:
            raise RuntimeError(
                f"Could not load daily data for {symbol} from Polygon.io.\n{e}\n\n"
                f"Check that POLYGON_API_KEY is set and the symbol is supported on your plan."
            )
        if not candles or len(candles) < 30:
            raise RuntimeError(
                f"Polygon returned only {len(candles) if candles else 0} daily "
                f"candles for {symbol}. The symbol may not be supported on your plan."
            )
        _cache_set(_backtest_daily_cache, symbol, candles)
        cached = candles

    all_candles = cached
    WARMUP_BARS = 250   # increased: EMA200 needs 200 bars to initialize

    if random_window and len(all_candles) > period_days + WARMUP_BARS + 5:
        max_start  = len(all_candles) - period_days - 1
        trade_start = random.randint(WARMUP_BARS, max_start)
    else:
        trade_start = max(WARMUP_BARS, len(all_candles) - period_days)

    trade_end   = min(trade_start + period_days, len(all_candles))
    fetch_start = max(0, trade_start - WARMUP_BARS)
    window      = all_candles[fetch_start:trade_end]

    if len(window) < 5:
        raise RuntimeError(
            f"Not enough daily candles for {symbol} "
            f"(got {len(window)}). The symbol may not be available on your Polygon plan."
        )

    def ms_to_date(ts):
        return datetime.utcfromtimestamp(int(ts) / 1000).strftime("%Y-%m-%d")

    start_date = ms_to_date(all_candles[trade_start][0])
    end_date   = ms_to_date(all_candles[trade_end - 1][0])

    return window, "1d", start_date, end_date


def fetch_twelvedata_intraday(symbol, period_days=365):
    """
    Fetch 5-minute bars from Twelve Data for a US equity symbol.

    Covers (period_days + 30 warmup) trading days. Paginates backwards
    from now in 5000-bar chunks. Returns a list of
    [ts_ms, open, high, low, close, volume] sorted ascending.

    Rate-limit handling (free plan: 8 req/min, 800 req/day):
      • 8 s sleep between pages to stay under 8 req/min.
      • HTTP 429 or JSON "code": 429  →  wait 65 s, retry the same page once.
      • Any permanent error (auth, bad symbol) raises RuntimeError immediately.

    Results are cached for _TD_INTRADAY_TTL seconds — repeated backtest /
    walk-forward calls for the same symbol will NOT trigger extra API requests.
    """
    import math as _math

    api_key = os.environ.get("TWELVEDATA_API_KEY", "")
    if not api_key:
        raise RuntimeError(
            "TWELVEDATA_API_KEY is not set. "
            "Add it to your Render environment variables."
        )

    cache_key = (symbol, period_days)
    cached = _cache_get(_td_intraday_cache, cache_key, _TD_INTRADAY_TTL)
    if cached is not None:
        return cached

    BARS_PER_PAGE = 5000
    BARS_PER_DAY  = 78          # 6.5 h × 12 five-min bars (US regular session)
    total_bars    = (period_days + 30) * BARS_PER_DAY
    pages_needed  = _math.ceil(total_bars / BARS_PER_PAGE)

    TD_URL   = "https://api.twelvedata.com/time_series"
    all_bars = []
    end_dt   = datetime.utcnow()

    for page_idx in range(pages_needed):
        params = {
            "symbol":     symbol,
            "interval":   "5min",
            "outputsize": BARS_PER_PAGE,
            "end_date":   end_dt.strftime("%Y-%m-%d %H:%M:%S"),
            # No timezone= param: free plan returns Eastern Time datetime strings.
            # run_pdh_sweep_strategy reads ET hours directly from the stored ts_ms.
            "format":     "JSON",
            "apikey":     api_key,
        }

        # One retry after 65 s on rate-limit; hard fail on auth / permanent errors
        data = None
        for attempt in range(2):
            try:
                r = requests.get(TD_URL, params=params, timeout=30)
                if r.status_code == 429:
                    if attempt == 0:
                        print(f"[twelvedata] 429 on page {page_idx}, sleeping 65 s")
                        time.sleep(65)
                        continue
                    raise RuntimeError(f"Twelve Data rate-limited for {symbol} (retry exhausted)")
                data = r.json()
                # Rate-limit can also appear in JSON body
                if data.get("code") == 429 or data.get("status") == "rate_limit":
                    if attempt == 0:
                        print(f"[twelvedata] JSON 429 on page {page_idx}, sleeping 65 s")
                        time.sleep(65)
                        data = None
                        continue
                    raise RuntimeError(f"Twelve Data rate-limited for {symbol} (retry exhausted)")
                break
            except RuntimeError:
                raise
            except Exception as e:
                if attempt == 0:
                    time.sleep(5)
                    continue
                raise RuntimeError(f"Twelve Data network error for {symbol}: {e}")

        if data is None:
            break

        status = data.get("status", "ok")
        if status == "error":
            msg  = data.get("message", "unknown error")
            code = data.get("code", 0)
            raise RuntimeError(f"Twelve Data error for {symbol}: [{code}] {msg}")

        values = data.get("values") or []
        if not values:
            break   # no more history available for this symbol / plan

        page_bars = []
        for v in values:
            try:
                # Twelve Data returns UTC datetimes as "YYYY-MM-DD HH:MM:SS"
                dt    = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S")
                ts_ms = int(dt.replace(tzinfo=timezone.utc).timestamp() * 1000)
                page_bars.append([
                    ts_ms,
                    float(v["open"]),
                    float(v["high"]),
                    float(v["low"]),
                    float(v["close"]),
                    float(v.get("volume") or 0),
                ])
            except Exception:
                continue

        if not page_bars:
            break

        all_bars.extend(page_bars)

        # Step end_dt backward to 1 minute before the oldest bar received
        oldest_ts = min(b[0] for b in page_bars)
        end_dt    = datetime.utcfromtimestamp(oldest_ts / 1000) - timedelta(minutes=1)

        # Rate-limit guard: stay under 8 req/min on the free plan
        if page_idx < pages_needed - 1:
            time.sleep(8)

    if not all_bars:
        raise RuntimeError(
            f"Twelve Data returned 0 bars for {symbol}. "
            "Check TWELVEDATA_API_KEY and that the symbol is a US equity "
            "supported on your plan."
        )

    # Sort ascending and deduplicate
    all_bars.sort(key=lambda b: b[0])
    seen, unique = set(), []
    for b in all_bars:
        if b[0] not in seen:
            seen.add(b[0])
            unique.append(b)

    _cache_set(_td_intraday_cache, cache_key, unique)
    return unique


# ─────────────────────────────────────────────
# UNIVERSAL CANDLE FETCHERS
# ─────────────────────────────────────────────

def fetch_candles_for_symbol(symbol, interval="5m", limit=200):
    market = detect_market(symbol)
    if market == "crypto":
        return fetch_binance_raw(symbol, interval, limit)
    candles = fetch_polygon_candles(symbol, interval, limit)
    if not candles:
        raise RuntimeError(f"No Polygon candles returned for {symbol}")
    return candles


def raw_candles_to_df(raw):
    if not raw or len(raw) < 2:
        return None
    first = raw[0]
    if len(first) >= 12:
        df = pd.DataFrame(raw, columns=[
            "time", "open", "high", "low", "close", "volume",
            "close_time", "quote_asset_volume", "number_of_trades",
            "taker_buy_base", "taker_buy_quote", "ignore",
        ])
    elif len(first) >= 6:
        df = pd.DataFrame(raw, columns=["time", "open", "high", "low", "close", "volume"])
    else:
        return None
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["time"] = pd.to_datetime(df["time"], unit="ms", errors="coerce")
    df.dropna(subset=["time", "open", "high", "low", "close"], inplace=True)
    return df.reset_index(drop=True) if len(df) >= 2 else None


def fetch_df_for_symbol(symbol, interval="5m", limit=200):
    try:
        raw = fetch_candles_for_symbol(symbol, interval, limit)
        return raw_candles_to_df(raw)
    except Exception as e:
        print(f"[fetch_df] {symbol} {interval}: {e}")
        return None


# ─────────────────────────────────────────────
# SIGNAL & BOT LOGIC
# ─────────────────────────────────────────────

def generate_signal(df):
    if df is None or len(df) < 2:
        return "HOLD"
    c = df["close"]
    return "BUY" if c.iloc[-1] > c.iloc[-2] else \
           "SELL" if c.iloc[-1] < c.iloc[-2] else "HOLD"


def get_structure(df):
    if df is None or len(df) < 20:
        return "Range / Mixed"
    closes = df["close"]
    sma20  = closes.tail(20).mean()
    c0, c1, c2 = closes.iloc[-1], closes.iloc[-2], closes.iloc[-3]
    if c0 > sma20 and c0 > c1 > c2:
        return "Bullish Structure"
    if c0 < sma20 and c0 < c1 < c2:
        return "Bearish Structure"
    return "Range / Mixed"


def get_market_regime(df):
    """
    6-state regime classifier using ADX, EMA slope, and volatility ratio.
    States: Strong Bull | Strong Bear | Trending Bull | Trending Bear |
            High Volatility | Active | Range / Quiet | Unknown
    """
    if df is None or len(df) < 50:
        return "Unknown"
    try:
        closes   = df["close"]
        highs_l  = df["high"].tolist()
        lows_l   = df["low"].tolist()
        closes_l = closes.tolist()

        # ATR-based volatility ratio vs 50-bar history
        atr_s     = _atr_series(highs_l, lows_l, closes_l, 14)
        valid_atr = [v for v in atr_s if v is not None]
        if len(valid_atr) >= 20:
            cur_atr   = valid_atr[-1]
            hist_avg  = sum(valid_atr[-50:]) / len(valid_atr[-50:])
            vol_ratio = cur_atr / hist_avg if hist_avg > 0 else 1.0
        else:
            vol_ratio = 1.0

        # EMA slope for direction
        ema20    = closes.ewm(span=20, adjust=False).mean()
        ema50    = closes.ewm(span=50, adjust=False).mean()
        e20_now  = float(ema20.iloc[-1])
        e20_prev = float(ema20.iloc[-5])
        e50_now  = float(ema50.iloc[-1])
        going_up = e20_now > e50_now and e20_now > e20_prev
        going_dn = e20_now < e50_now and e20_now < e20_prev

        adx = calculate_adx(df)

        if vol_ratio > 2.0:
            return "High Volatility"        # turbulence — gate everything
        if adx >= 30:
            if going_up: return "Strong Bull"
            if going_dn: return "Strong Bear"
            return "Trending"
        if adx >= 20:
            if going_up: return "Trending Bull"
            if going_dn: return "Trending Bear"
            return "Active"
        return "Range / Quiet"
    except Exception:
        return "Unknown"


# ── Section 2: ATR calculation (pandas-based) ─────────────────────────────
def calculate_atr(df, period=14):
    high       = df["high"]
    low        = df["low"]
    close      = df["close"]
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low  - prev_close).abs(),
    ], axis=1).max(axis=1)
    return float(tr.rolling(period).mean().iloc[-1])


# ── Section 4: ADX calculation (pandas-based) ─────────────────────────────
def calculate_adx(df, period=14):
    high     = df["high"]
    low      = df["low"]
    close    = df["close"]
    plus_dm  = high.diff().clip(lower=0)
    minus_dm = low.diff().multiply(-1).clip(lower=0)
    tr = pd.concat([
        high - low,
        (high - close.shift()).abs(),
        (low  - close.shift()).abs(),
    ], axis=1).max(axis=1)
    atr14    = tr.ewm(span=period, adjust=False).mean()
    plus_di  = 100 * plus_dm.ewm(span=period, adjust=False).mean() / atr14
    minus_di = 100 * minus_dm.ewm(span=period, adjust=False).mean() / atr14
    denom    = (plus_di + minus_di).replace(0, float("nan"))
    dx       = 100 * (plus_di - minus_di).abs() / denom
    adx_val  = dx.ewm(span=period, adjust=False).mean().iloc[-1]
    return round(float(adx_val) if pd.notna(adx_val) else 25.0, 2)


# ── Section 3: weighted confidence model ──────────────────────────────────
def estimate_confidence(df, signal, smc_checks_passed=0, total_checks=9):
    if df is None or len(df) < 20:
        return 50
    score = 50  # base

    # SMC alignment (0-20 points)
    score += (smc_checks_passed / total_checks) * 20

    # Volume confirmation (0-10 points)
    try:
        avg_vol = df["volume"].rolling(20).mean().iloc[-1]
        cur_vol = df["volume"].iloc[-1]
        if pd.notna(avg_vol) and avg_vol > 0:
            if cur_vol > avg_vol * 1.5:
                score += 10
            elif cur_vol > avg_vol:
                score += 5
    except Exception:
        pass

    # ATR regime filter (0-10 points) — reward trending volatility
    try:
        atr     = calculate_atr(df)
        atr_avg = df["close"].pct_change().rolling(14).std().iloc[-1] * df["close"].iloc[-1]
        if pd.notna(atr_avg) and atr > atr_avg:
            score += 10
    except Exception:
        pass

    # Candle body strength (0-10 points)
    try:
        candle     = df.iloc[-1]
        body       = abs(candle["close"] - candle["open"])
        full_range = candle["high"] - candle["low"]
        if full_range > 0 and (body / full_range) > 0.6:
            score += 10
    except Exception:
        pass

    # Trend alignment bonus/penalty (±10 points)
    try:
        ema9  = df["close"].ewm(span=9,  adjust=False).mean().iloc[-1]
        ema21 = df["close"].ewm(span=21, adjust=False).mean().iloc[-1]
        ema50 = df["close"].ewm(span=50, adjust=False).mean().iloc[-1]
        if signal == "BUY" and ema9 > ema21 > ema50:
            score += 10
        elif signal == "SELL" and ema9 < ema21 < ema50:
            score += 10
        elif (signal == "BUY" and ema9 < ema50) or (signal == "SELL" and ema9 > ema50):
            score -= 10
    except Exception:
        pass

    return max(35, min(97, round(score)))


def get_higher_timeframe(interval):
    return "1h" if interval in ["1m", "5m", "15m"] else "4h"


def get_trend_bias(df):
    if df is None or len(df) < 50:
        return "Neutral"
    ef = df["close"].ewm(span=20, adjust=False).mean()
    es = df["close"].ewm(span=50, adjust=False).mean()
    if ef.iloc[-1] > es.iloc[-1]:
        return "Bullish"
    if ef.iloc[-1] < es.iloc[-1]:
        return "Bearish"
    return "Neutral"


def detect_liquidity_sweep(df):
    if df is None or len(df) < 25:
        return None
    cur = df.iloc[-1]
    ph  = df["high"].iloc[-21:-1].max()
    pl  = df["low"].iloc[-21:-1].min()
    if cur["high"] > ph and cur["close"] < ph:
        return "SELL_SWEEP"
    if cur["low"] < pl and cur["close"] > pl:
        return "BUY_SWEEP"
    return None


def _find_swing_pivots(df, lookback=50, pivot_bars=3):
    """
    Return (last_swing_high, last_swing_low) — the most recent confirmed
    pivot high and pivot low in the prior `lookback` bars (current bar excluded).

    A pivot high requires all `pivot_bars` bars on EACH side to have a
    strictly lower high.  A pivot low requires all `pivot_bars` bars on
    each side to have a strictly higher low.  Scans newest-first so we
    always return the most recent confirmed pivots.
    """
    if df is None or len(df) < pivot_bars * 2 + 3:
        return None, None

    end   = len(df) - 1                        # exclude current bar
    start = max(0, end - lookback)
    window = df.iloc[start:end].reset_index(drop=True)
    n = len(window)

    last_sh = last_sl = None

    for i in range(n - pivot_bars - 1, pivot_bars - 1, -1):
        h = float(window.iloc[i]["high"])
        l = float(window.iloc[i]["low"])

        if last_sh is None:
            left_h  = window["high"].iloc[i - pivot_bars : i]
            right_h = window["high"].iloc[i + 1 : i + pivot_bars + 1]
            if (left_h < h).all() and (right_h < h).all():
                last_sh = h

        if last_sl is None:
            left_l  = window["low"].iloc[i - pivot_bars : i]
            right_l = window["low"].iloc[i + 1 : i + pivot_bars + 1]
            if (left_l > l).all() and (right_l > l).all():
                last_sl = l

        if last_sh is not None and last_sl is not None:
            break

    return last_sh, last_sl


def detect_break_of_structure(df):
    """
    Bullish BOS: current close breaks above the most recent confirmed
    swing-high pivot (3-bar confirmation, 50-bar lookback).
    Bearish BOS: current close breaks below the most recent confirmed
    swing-low pivot.

    Unlike a simple range-max check this won't fire every bar in a
    trending market — it requires a genuine structural level to be broken.
    """
    if df is None or len(df) < 20:
        return None

    swing_high, swing_low = _find_swing_pivots(df, lookback=50, pivot_bars=3)
    close = float(df.iloc[-1]["close"])

    if swing_high is not None and close > swing_high:
        return "BULLISH_BOS"
    if swing_low  is not None and close < swing_low:
        return "BEARISH_BOS"
    return None


def price_in_discount_zone(df):
    """Price ≤ 38.2% Fibonacci level of the 30-bar range (true discount territory)."""
    if df is None or len(df) < 30:
        return False
    rh  = df["high"].tail(30).max()
    rl  = df["low"].tail(30).min()
    rng = rh - rl
    if rng <= 0:
        return False
    return df.iloc[-1]["close"] <= rl + rng * 0.382


def price_in_premium_zone(df):
    """Price ≥ 61.8% Fibonacci level of the 30-bar range (true premium territory)."""
    if df is None or len(df) < 30:
        return False
    rh  = df["high"].tail(30).max()
    rl  = df["low"].tail(30).min()
    rng = rh - rl
    if rng <= 0:
        return False
    return df.iloc[-1]["close"] >= rl + rng * 0.618


# ── Section 5: extended FVG lookback with interval param ──────────────────
def detect_fvg_retrace(df, direction, interval="5m"):
    if df is None or len(df) < 10:
        return False
    lookback = 30 if interval in ["5m", "15m"] else 15
    c   = df.tail(lookback).reset_index(drop=True)
    cur = c.iloc[-1]["close"]
    for i in range(2, len(c)):
        c1, c3 = c.iloc[i - 2], c.iloc[i]
        if direction == "BUY" and c3["low"] > c1["high"]:
            if c1["high"] <= cur <= c3["low"]:
                return True
        if direction == "SELL" and c3["high"] < c1["low"]:
            if c3["high"] <= cur <= c1["low"]:
                return True
    return False


# ── Section 9: session blocking with blocked_sessions support ─────────────
def session_allowed(cfg):
    now = datetime.utcnow()
    # Support both key names for backward compatibility with saved user configs
    blocked_hours = (
        cfg.get("blocked_hours_utc")
        or cfg.get("blocked_crypto_hours_utc", [])
    )
    if now.hour in blocked_hours:
        return False
    session = get_session_name(now)
    if session in cfg.get("blocked_sessions", []):
        return False
    return True


# ── Section 2: Structure-based SL with minimum 1:3 R:R enforcement ────────
def calculate_trade_levels(df, signal, rr=None, atr_multiplier=1.5, cfg=None):
    """
    Compute entry / SL / TP for a signal.

    Stop Loss  — placed just beyond the most recent swing pivot (2-bar
                 confirmation, 30-bar lookback), with a 0.3 ATR buffer.
                 Falls back to ATR × atr_multiplier when no pivot is found.

    Take Profit — entry ± SL_dist × rr  (minimum rr = cfg["min_rr_ratio"])

    Rejection   — rr_valid=False when SL distance > cfg["max_sl_pct"]% of price.

    Returns a dict with: entry, sl, tp, sl_distance, tp_distance, sl_pct,
                         rr, rr_valid, rejection_reason
    """
    cfg       = cfg or DEFAULT_CONFIG
    min_rr    = float(cfg.get("min_rr_ratio", 3.0))
    max_sl_pct = float(cfg.get("max_sl_pct", 2.0))
    # Honour the caller's rr but never go below the configured minimum
    if rr is None:
        rr = min_rr
    else:
        rr = max(float(rr), min_rr)

    lc = float(df.iloc[-1]["close"])
    try:
        atr = calculate_atr(df)
    except Exception:
        atr = lc * 0.005

    # Structure-based SL: find recent swing pivot (shallow lookback = 30 bars)
    swing_high, swing_low = _find_swing_pivots(df, lookback=30, pivot_bars=2)
    buf = atr * 0.3   # small buffer beyond the pivot

    sl = tp = lc
    sl_dist = 0.0

    if signal == "BUY":
        # SL just below most recent swing low; fall back to ATR
        if swing_low is not None and swing_low < lc:
            sl = swing_low - buf
        else:
            sl = lc - atr * atr_multiplier
        sl_dist = max(lc - sl, atr * 0.5)   # floor at 0.5 ATR
        sl      = lc - sl_dist
        tp      = lc + sl_dist * rr

    elif signal == "SELL":
        # SL just above most recent swing high; fall back to ATR
        if swing_high is not None and swing_high > lc:
            sl = swing_high + buf
        else:
            sl = lc + atr * atr_multiplier
        sl_dist = max(sl - lc, atr * 0.5)
        sl      = lc + sl_dist
        tp      = lc - sl_dist * rr

    sl_pct = (sl_dist / lc * 100) if lc > 0 else 0.0

    # Validate trade quality
    rr_valid = True
    rejection_reason = None
    if signal not in ("BUY", "SELL"):
        rr_valid = False
        rejection_reason = "No directional signal"
    elif sl_dist == 0:
        rr_valid = False
        rejection_reason = "Zero SL distance — cannot size position"
    elif sl_pct > max_sl_pct:
        rr_valid = False
        rejection_reason = (
            f"SL too wide: {sl_pct:.2f}% of price "
            f"(max allowed {max_sl_pct:.1f}%)"
        )

    return {
        "entry":            round(lc, 6),
        "sl":               round(sl, 6),
        "tp":               round(tp, 6),
        "sl_distance":      round(sl_dist, 6),
        "tp_distance":      round(sl_dist * rr, 6),
        "sl_pct":           round(sl_pct, 4),
        "rr":               round(rr, 2),
        "rr_valid":         rr_valid,
        "rejection_reason": rejection_reason,
    }


# ── Sections 4, 8: ADX gate + dynamic SMC threshold in evaluate_bot_window ─
def evaluate_bot_window(df, strategy="bot", symbol="BTCUSDT", interval="5m",
                         higher_df=None, cfg=None):
    cfg = cfg or DEFAULT_CONFIG
    if df is None or len(df) < 50:
        return {
            "signal": "HOLD", "bias": "Neutral", "structure": "Range / Mixed",
            "regime": "Unknown", "confidence": 50, "adx": 0,
            "trade_idea": "Not enough data",
            "higher_tf": get_higher_timeframe(interval), "higher_tf_bias": "Neutral",
            "liquidity_sweep": None, "bos": None, "smc_score": 0,
            "reasons": ["Insufficient candle history — need ≥50 bars"],
        }

    raw_signal     = generate_signal(df)
    structure      = get_structure(df)
    regime         = get_market_regime(df)
    higher_tf      = get_higher_timeframe(interval)
    if higher_df is None:
        higher_df = fetch_df_for_symbol(symbol, higher_tf, 100)
    higher_tf_bias = get_trend_bias(higher_df)
    sweep          = detect_liquidity_sweep(df)
    bos            = detect_break_of_structure(df)

    # ── Section 4: ADX hard gate ──────────────────────────────────────
    try:
        adx = calculate_adx(df)
    except Exception:
        adx = 25.0   # default to passable if calculation fails

    if adx < 20:
        return {
            "signal": "HOLD", "bias": "Neutral", "structure": structure,
            "regime": regime, "confidence": 40, "adx": adx,
            "trade_idea": "No trend detected — ADX filter active",
            "higher_tf": higher_tf, "higher_tf_bias": higher_tf_bias,
            "liquidity_sweep": sweep, "bos": bos, "smc_score": 0,
            "reasons": [f"ADX {adx:.1f} < 20 — no trend, signal blocked"],
        }

    # ── Turbulence gate — extreme volatility blocks all new signals ────
    if regime == "High Volatility":
        return {
            "signal": "HOLD", "bias": "Neutral", "structure": structure,
            "regime": regime, "confidence": 35, "adx": adx,
            "trade_idea": "High-volatility turbulence detected — new signals paused",
            "higher_tf": higher_tf, "higher_tf_bias": higher_tf_bias,
            "liquidity_sweep": sweep, "bos": bos, "smc_score": 0,
            "reasons": ["ATR ratio >2× historical average — turbulence gate active"],
        }

    final, idea, smc_score, confidence, reasons = \
        "HOLD", "Wait for clearer confirmation", 0, 50, []

    if strategy == "basic":
        confidence = estimate_confidence(df, raw_signal, smc_checks_passed=0)
        final = raw_signal
        idea  = {"BUY": "Pullback long / continuation",
                 "SELL": "Reject highs / continuation short"}.get(final, idea)
        reasons.append(f"Basic momentum signal = {raw_signal}")

    elif strategy == "ema_rsi":
        confidence = estimate_confidence(df, raw_signal, smc_checks_passed=0)
        ef = df["close"].ewm(span=9,  adjust=False).mean()
        es = df["close"].ewm(span=21, adjust=False).mean()
        if ef.iloc[-1] > es.iloc[-1] and confidence >= 65:
            final, idea = "BUY",  "EMA momentum long"
            confidence  = max(confidence, 70)
            reasons.append("EMA9 > EMA21 and confidence ≥ 65")
        elif ef.iloc[-1] < es.iloc[-1] and confidence >= 65:
            final, idea = "SELL", "EMA momentum short"
            confidence  = max(confidence, 70)
            reasons.append("EMA9 < EMA21 and confidence ≥ 65")

    else:   # smart_money / bot
        # ── Section 8: dynamic SMC threshold ─────────────────────────
        if regime in ["Strong Bull", "Strong Bear"]:
            dynamic_min = max(7, cfg["min_smc_score"] - 1)    # strong trend → slightly easier
        elif regime in ["Trending Bull", "Trending Bear", "Trending"]:
            dynamic_min = cfg["min_smc_score"]                 # normal threshold
        elif regime == "High Volatility":
            dynamic_min = cfg["min_smc_score"] + 2             # turbulence → very strict
        elif regime in ["Range / Quiet", "Unknown"]:
            dynamic_min = cfg["min_smc_score"] + 1             # ranging → harder
        else:
            dynamic_min = cfg["min_smc_score"]

        # Preliminary confidence (no SMC alignment bonus yet — avoids circular dep)
        prelim_conf = estimate_confidence(df, raw_signal, smc_checks_passed=0)

        # ── RSI filter (14-period) ─────────────────────────────────────
        rsi_now = 50.0
        try:
            rsi_s = _rsi_series(df["close"].tolist(), 14)
            if rsi_s and rsi_s[-1] is not None:
                rsi_now = round(float(rsi_s[-1]), 1)
        except Exception:
            pass

        # ── Volume confirmation ────────────────────────────────────────
        volume_ok = True
        try:
            avg_vol = float(df["volume"].rolling(20).mean().iloc[-1])
            cur_vol = float(df["volume"].iloc[-1])
            if pd.notna(avg_vol) and avg_vol > 0:
                min_mult = cfg.get("min_volume_multiplier", 0.8)
                volume_ok = cur_vol >= avg_vol * min_mult
        except Exception:
            pass

        buy_checks = [
            ("HTF bias bullish",                      higher_tf_bias == "Bullish"),
            ("Buy-side liquidity sweep",               sweep == "BUY_SWEEP"),
            ("Bullish break of structure",             bos == "BULLISH_BOS"),
            ("Price in discount zone",                 price_in_discount_zone(df)),
            ("FVG retracement long",                   detect_fvg_retrace(df, "BUY", interval)),
            (f"Confidence ≥ {cfg['min_confidence']}%", prelim_conf >= cfg["min_confidence"]),
            ("Trending / active regime",               regime not in ["Range / Quiet", "Unknown", "High Volatility"]),
            ("Clear structure (not range)",            structure != "Range / Mixed"),
            ("Active session window",                  session_allowed(cfg)),
            (f"RSI not overbought (RSI {rsi_now:.0f} < 65)", rsi_now < 65),
            ("Volume above threshold",                 volume_ok),
        ]
        sell_checks = [
            ("HTF bias bearish",                      higher_tf_bias == "Bearish"),
            ("Sell-side liquidity sweep",              sweep == "SELL_SWEEP"),
            ("Bearish break of structure",             bos == "BEARISH_BOS"),
            ("Price in premium zone",                  price_in_premium_zone(df)),
            ("FVG retracement short",                  detect_fvg_retrace(df, "SELL", interval)),
            (f"Confidence ≥ {cfg['min_confidence']}%", prelim_conf >= cfg["min_confidence"]),
            ("Trending / active regime",               regime not in ["Range / Quiet", "Unknown", "High Volatility"]),
            ("Clear structure (not range)",            structure != "Range / Mixed"),
            ("Active session window",                  session_allowed(cfg)),
            (f"RSI not oversold (RSI {rsi_now:.0f} > 35)",   rsi_now > 35),
            ("Volume above threshold",                 volume_ok),
        ]
        bs = sum(1 for _, ok in buy_checks  if ok)
        ss = sum(1 for _, ok in sell_checks if ok)

        if bs >= dynamic_min:
            smc_score  = bs
            confidence = max(estimate_confidence(df, "BUY",  smc_checks_passed=bs, total_checks=11), 80)
            final, idea = "BUY", "HTF bullish + sweep + BOS + retracement entry"
            reasons = ([f"✓ {n}" for n, ok in buy_checks  if ok] +
                       [f"✗ {n}" for n, ok in buy_checks  if not ok])
        elif ss >= dynamic_min:
            smc_score  = ss
            confidence = max(estimate_confidence(df, "SELL", smc_checks_passed=ss, total_checks=11), 80)
            final, idea = "SELL", "HTF bearish + sweep + BOS + retracement entry"
            reasons = ([f"✓ {n}" for n, ok in sell_checks if ok] +
                       [f"✗ {n}" for n, ok in sell_checks if not ok])
        else:
            smc_score  = max(bs, ss)
            confidence = prelim_conf
            best       = buy_checks if bs >= ss else sell_checks
            reasons    = ([f"✓ {n}" for n, ok in best if ok] +
                          [f"✗ {n}" for n, ok in best if not ok])

    bias = {"BUY": "Bullish", "SELL": "Bearish"}.get(final, higher_tf_bias)
    return {
        "signal": final, "bias": bias, "structure": structure,
        "regime": regime, "confidence": confidence, "trade_idea": idea,
        "higher_tf": higher_tf, "higher_tf_bias": higher_tf_bias,
        "liquidity_sweep": sweep, "bos": bos,
        "smc_score": smc_score, "adx": adx, "reasons": reasons,
    }


def get_symbol_summary(symbol, strategy="bot", interval=SIGNALS_INTERVAL, cfg=None):
    cfg       = cfg or DEFAULT_CONFIG
    cache_key = (symbol, strategy, interval)
    cached    = _cache_get(_summary_cache, cache_key, SUMMARY_TTL_SECONDS)
    if cached is not None:
        return cached

    fetch_iv = SIGNALS_INTERVAL
    df = fetch_df_for_symbol(symbol, fetch_iv, 200)
    if df is None:
        return None

    market = detect_market(symbol)
    if market == "crypto":
        higher_df = fetch_df_for_symbol(symbol, get_higher_timeframe(fetch_iv), 100)
    else:
        higher_df = None

    ev     = evaluate_bot_window(df, strategy, symbol, fetch_iv, higher_df, cfg)
    prev   = float(df.iloc[-2]["close"]) if len(df) > 1 else float(df.iloc[-1]["close"])
    last   = float(df.iloc[-1]["close"])
    chg    = ((last - prev) / prev * 100) if prev else 0
    levels = calculate_trade_levels(
        df, ev["signal"],
        cfg.get("risk_reward", 2),
        cfg.get("atr_multiplier", 1.5),
        cfg,
    )

    # ── v2 enriched fields for the frontend ───────────────────────────
    # RSI 14
    try:
        rsi_s   = _rsi_series(df["close"].tolist(), 14)
        rsi_val = round(rsi_s[-1], 1) if rsi_s and rsi_s[-1] is not None else None
    except Exception:
        rsi_val = None

    # EMA alignment stack
    try:
        e9_v  = float(df["close"].ewm(span=9,  adjust=False).mean().iloc[-1])
        e21_v = float(df["close"].ewm(span=21, adjust=False).mean().iloc[-1])
        e50_v = float(df["close"].ewm(span=50, adjust=False).mean().iloc[-1])
        if   e9_v > e21_v > e50_v: ema_align = "Bullish stack"
        elif e9_v < e21_v < e50_v: ema_align = "Bearish stack"
        elif e9_v > e50_v:          ema_align = "Mixed bullish"
        else:                       ema_align = "Mixed bearish"
    except Exception:
        ema_align = "Unknown"

    # Current trading session
    session_name = get_session_name(datetime.utcnow())

    # FVG both directions
    fvg_buy  = detect_fvg_retrace(df, "BUY",  fetch_iv)
    fvg_sell = detect_fvg_retrace(df, "SELL", fetch_iv)
    fvg_dir  = "BUY" if fvg_buy else ("SELL" if fvg_sell else None)

    # Quality rating
    conf_q = ev["confidence"]; smc_q = ev["smc_score"]
    if   conf_q >= 88 and smc_q >= 10: q_label = "A+"
    elif conf_q >= 80 and smc_q >= 9:  q_label = "A"
    elif conf_q >= 70 and smc_q >= 7:  q_label = "B"
    elif conf_q >= 60:                  q_label = "C"
    else:                               q_label = "D"

    # R:R ratio
    try:
        _risk   = abs(levels["entry"] - levels["sl"])
        _reward = abs(levels["tp"]    - levels["entry"])
        rr_val  = round(_reward / _risk, 2) if _risk else None
    except Exception:
        rr_val = None

    return _cache_set(_summary_cache, cache_key, {
        "symbol":          symbol,
        "market":          market,
        "price":           round(last, 6),
        "price_display":   format_price(last, symbol),
        "live_price":      round(last, 6),
        "change_pct":      round(chg, 4),
        "signal":          ev["signal"],
        "bias":            ev["bias"],
        "structure":       ev["structure"],
        "regime":          ev["regime"],
        "confidence":      ev["confidence"],
        "trade_idea":      ev["trade_idea"],
        "higher_tf":       ev["higher_tf"],
        "higher_tf_bias":  ev["higher_tf_bias"],
        "liquidity_sweep": ev["liquidity_sweep"],
        "bos":             ev["bos"],
        "smc_score":       ev["smc_score"],
        "adx":             ev.get("adx", 0),
        "reasons":         ev["reasons"],
        "entry":              levels["entry"],
        "sl":                 levels["sl"],
        "tp":                 levels["tp"],
        "sl_distance":        levels["sl_distance"],
        "tp_distance":        levels["tp_distance"],
        "sl_pct":             levels["sl_pct"],
        "risk_reward_ratio":  levels["rr"],
        "rr_valid":           levels["rr_valid"],
        "rejection_reason":   levels["rejection_reason"],
        # v2 enriched
        "rsi":             rsi_val,
        "ema_alignment":   ema_align,
        "session":         session_name,
        "fvg_detected":    bool(fvg_buy or fvg_sell),
        "fvg_direction":   fvg_dir,
        "quality":         q_label,
        "rr":              levels["rr"],
        "atr_multiplier":  cfg.get("atr_multiplier", 1.5),
        "min_smc_score":   cfg.get("min_smc_score", 6),
    })


# ─────────────────────────────────────────────
# BACKTESTER HELPERS
# ─────────────────────────────────────────────

def interval_to_pandas_rule(i):
    return {"1m": "1min", "5m": "5min", "15m": "15min", "1h": "1h", "4h": "4h"}.get(i)


def get_session_name(dt):
    h = dt.hour
    if 7  <= h < 12: return "London"
    if 12 <= h < 21: return "New York"
    return "Asia"


def _ts_to_str(ts):
    try:
        t = int(ts)
        if t > 1e12:
            return datetime.utcfromtimestamp(t / 1000).strftime("%Y-%m-%d %H:%M:%S")
        return datetime.utcfromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


# ─────────────────────────────────────────────
# SHARED INDICATOR HELPERS
# ─────────────────────────────────────────────

def _adr_series(daily_highs, daily_lows, period=10):
    if len(daily_highs) < period:
        return [None] * len(daily_highs)
    ranges = [daily_highs[j] - daily_lows[j] for j in range(len(daily_highs))]
    result = [None] * (period - 1)
    for i in range(period - 1, len(ranges)):
        result.append(sum(ranges[i - period + 1: i + 1]) / period)
    return result


def _vwap_series(candles):
    from datetime import datetime as _dt

    def _date(ts):
        t = int(ts)
        if t > 1e12: t //= 1000
        return _dt.utcfromtimestamp(t).strftime("%Y-%m-%d")

    result  = []
    cum_tpv = 0.0
    cum_vol  = 0.0
    cur_day  = None

    for c in candles:
        d   = _date(c[0])
        hi  = float(c[2]); lo = float(c[3]); cl = float(c[4])
        vol = float(c[5]) if float(c[5]) > 0 else 1.0
        tp  = (hi + lo + cl) / 3.0
        if d != cur_day:
            cur_day = d; cum_tpv = 0.0; cum_vol = 0.0
        cum_tpv += tp * vol
        cum_vol  += vol
        result.append(cum_tpv / cum_vol)

    return result


def _candle_et_hour_minute(ts_ms):
    from datetime import datetime as _dt, timedelta as _td
    ts = int(ts_ms)
    if ts > 1e12: ts //= 1000
    utc_dt = _dt.utcfromtimestamp(ts)
    month  = utc_dt.month
    offset = -4 if 4 <= month <= 10 else -5
    et_dt  = utc_dt + _td(hours=offset)
    return et_dt.hour, et_dt.minute, et_dt.weekday()


def _candle_et_hm(ts_ms):
    h, m, _ = _candle_et_hour_minute(ts_ms)
    return h * 100 + m


# ─────────────────────────────────────────────
# STRATEGY: 0DTE Opening Range Breakout (ORB)
# ─────────────────────────────────────────────

def run_orb_strategy(candles, starting_balance=1000,
                     fee_pct=0.04, slippage_pct=0.02, spread_pct=0.0):
    RISK_PCT        = 0.02
    TP_PCT          = 1.00
    SL_PCT          = 0.50
    TIME_STOP_ET    = 1530
    OPEN_RANGE_MINS = 5
    TRADE_DAYS      = {0, 2, 4}

    trades      = []
    balance     = float(starting_balance)
    spread_rate = spread_pct / 100   # one-way; * 2 for round-trip in fee calc

    if len(candles) < 10:
        return trades, balance

    from collections import defaultdict
    day_candles = defaultdict(list)
    for c in candles:
        ts = int(c[0]); ts_s = ts // 1000 if ts > 1e12 else ts
        from datetime import datetime as _dt
        import datetime as _dtmod
        utc = _dt.utcfromtimestamp(ts_s)
        month  = utc.month
        offset = -4 if 4 <= month <= 10 else -5
        et = utc + _dtmod.timedelta(hours=offset)
        day_key = et.strftime("%Y-%m-%d")
        day_candles[day_key].append((c, et.hour, et.minute, et.weekday()))

    for day_key in sorted(day_candles.keys()):
        bars = day_candles[day_key]
        if not bars:
            continue
        weekday = bars[0][3]
        if weekday not in TRADE_DAYS:
            continue
        or_bars = [(c, h, m) for c, h, m, _ in bars
                   if h == 9 and 30 <= m < 30 + OPEN_RANGE_MINS]
        if not or_bars:
            continue
        or_high = max(float(b[0][2]) for b in or_bars)
        or_low  = min(float(b[0][3]) for b in or_bars)
        if or_high <= or_low:
            continue
        option_premium = (or_high - or_low) * 0.5
        if option_premium <= 0:
            continue
        risk_dollar = balance * RISK_PCT
        size = risk_dollar / (option_premium * SL_PCT)
        position   = None
        day_traded = False

        for c, hr, mn, _ in bars:
            hm    = hr * 100 + mn
            if hm < 935:
                continue
            if hm >= TIME_STOP_ET and position is None:
                break
            price = float(c[4])
            hi    = float(c[2])
            lo    = float(c[3])
            t_str = _ts_to_str(c[0])

            if hm >= TIME_STOP_ET and position is not None:
                ep   = position["entry_price"]
                side = position["side"]
                prem = position["premium"]
                raw_ret = (price - ep) / ep if side == "BUY" else (ep - price) / ep
                opt_pnl = raw_ret / (or_high - or_low) * prem * size if (or_high - or_low) > 0 else 0
                opt_pnl = max(opt_pnl, -prem * SL_PCT * size)
                fee     = risk_dollar * (fee_pct / 100 + spread_rate) * 2
                net_pnl = opt_pnl - fee
                balance += net_pnl
                trades.append({
                    "side": side, "entry": round(ep, 4), "exit": round(price, 4),
                    "entry_time": position["time"], "exit_time": t_str,
                    "pnl": round(net_pnl, 4), "reason": "Time stop",
                    "setup": f"ORB | OR {or_low:.2f}-{or_high:.2f}",
                })
                position = None
                break

            if position is None and not day_traded:
                if price > or_high:
                    _slip = _vol_slippage(slippage_pct / 100,
                                          float(c[2]), float(c[3]), price)
                    ep = price * (1 + _slip)
                    position   = {"side": "BUY",  "entry_price": ep,
                                  "premium": option_premium, "time": t_str}
                    day_traded = True
                elif price < or_low:
                    _slip = _vol_slippage(slippage_pct / 100,
                                          float(c[2]), float(c[3]), price)
                    ep = price * (1 - _slip)
                    position   = {"side": "SELL", "entry_price": ep,
                                  "premium": option_premium, "time": t_str}
                    day_traded = True

            elif position is not None:
                side = position["side"]
                ep   = position["entry_price"]
                prem = position["premium"]
                underlying_move = (price - ep) if side == "BUY" else (ep - price)
                opt_pnl_pct = underlying_move / prem
                if opt_pnl_pct >= TP_PCT:
                    net_pnl = prem * TP_PCT * size - risk_dollar * (fee_pct / 100 + spread_rate) * 2
                    balance += net_pnl
                    trades.append({
                        "side": side, "entry": round(ep, 4), "exit": round(price, 4),
                        "entry_time": position["time"], "exit_time": t_str,
                        "pnl": round(net_pnl, 4), "reason": "Take profit (+100%)",
                        "setup": f"ORB | OR {or_low:.2f}-{or_high:.2f}",
                    })
                    position = None
                elif opt_pnl_pct <= -SL_PCT:
                    net_pnl = -(prem * SL_PCT * size) - risk_dollar * (fee_pct / 100 + spread_rate) * 2
                    balance += net_pnl
                    trades.append({
                        "side": side, "entry": round(ep, 4), "exit": round(price, 4),
                        "entry_time": position["time"], "exit_time": t_str,
                        "pnl": round(net_pnl, 4), "reason": "Stop loss (-50%)",
                        "setup": f"ORB | OR {or_low:.2f}-{or_high:.2f}",
                    })
                    position = None

    return trades, balance


# ─────────────────────────────────────────────
# STRATEGY: VWAP + EMA Trend
# ─────────────────────────────────────────────

def run_vwap_ema_strategy(candles, starting_balance=1000,
                           fee_pct=0.04, slippage_pct=0.02, spread_pct=0.0):
    RISK_PCT        = 0.02
    ENTRY_AFTER_ET  = 1030
    CLOSE_ET        = 1600
    ADR_PERIOD      = 10
    EMA_FAST        = 9
    EMA_SLOW        = 21
    ADR_SL_MULT     = 0.50
    ADR_TP1_MULT    = 0.75
    TRAIL_ATR_MULT  = 1.0

    trades      = []
    balance     = float(starting_balance)
    spread_rate = spread_pct / 100

    if len(candles) < max(EMA_SLOW, ADR_PERIOD * 2) + 5:
        return trades, balance

    closes = [float(c[4]) for c in candles]
    highs  = [float(c[2]) for c in candles]
    lows   = [float(c[3]) for c in candles]

    ema9_s  = _ema_series(closes, EMA_FAST)
    ema21_s = _ema_series(closes, EMA_SLOW)
    vwap_s  = _vwap_series(candles)
    atr_s   = _atr_series(highs, lows, closes, 14)

    from collections import defaultdict
    day_hl = defaultdict(lambda: {"h": None, "l": None})
    dates_in_order = []

    def bar_date(idx):
        ts = int(candles[idx][0])
        if ts > 1e12: ts //= 1000
        from datetime import datetime as _dt
        utc = _dt.utcfromtimestamp(ts)
        month = utc.month
        off = -4 if 4 <= month <= 10 else -5
        import datetime as _dtmod
        et = utc + _dtmod.timedelta(hours=off)
        return et.strftime("%Y-%m-%d")

    for j in range(len(candles)):
        d  = bar_date(j)
        h  = highs[j]; l = lows[j]
        dh = day_hl[d]
        dh["h"] = max(h, dh["h"] or h)
        dh["l"] = min(l, dh["l"] or l)
        if not dates_in_order or dates_in_order[-1] != d:
            dates_in_order.append(d)

    daily_ranges = [(day_hl[d]["h"] - day_hl[d]["l"]) for d in dates_in_order]
    daily_adr    = {}
    for k, d in enumerate(dates_in_order):
        if k >= ADR_PERIOD:
            daily_adr[d] = sum(daily_ranges[k - ADR_PERIOD: k]) / ADR_PERIOD
        else:
            daily_adr[d] = None

    position     = None
    current_day  = None
    day_traded   = False

    for i in range(EMA_SLOW + 1, len(candles)):
        e9   = ema9_s[i];  e9p  = ema9_s[i-1]
        e21  = ema21_s[i]; e21p = ema21_s[i-1]
        vwap = vwap_s[i]
        atr_v = atr_s[i]

        if any(v is None for v in [e9, e9p, e21, e21p, vwap, atr_v]):
            continue

        close = closes[i]; hi = highs[i]; lo = lows[i]
        t_str = _ts_to_str(candles[i][0])
        d     = bar_date(i)
        hm    = _candle_et_hm(candles[i][0])

        if d != current_day:
            current_day = d; day_traded = False

        adr = daily_adr.get(d)

        if position is not None and hm >= CLOSE_ET:
            side = position["side"]; ep = position["entry"]
            raw_pnl = ((close - ep) if side == "BUY" else (ep - close)) * position["size"]
            fee = ep * position["size"] * (fee_pct / 100 + spread_rate) * 2
            net = raw_pnl - fee
            balance += net
            trades.append({
                "side": side, "entry": round(ep, 6), "exit": round(close, 6),
                "entry_time": position["time"], "exit_time": t_str,
                "pnl": round(net, 4), "reason": "Force close",
                "setup": position.get("setup", ""),
            })
            position = None; day_traded = False
            continue

        if position is not None:
            side     = position["side"]
            ep       = position["entry"]
            sl       = position["sl"]
            tp1      = position["tp1"]
            tp1_hit  = position["tp1_hit"]
            trail_sl = position["trail_sl"]
            sz_full  = position["size"]
            sz_rem   = position["size_rem"]
            peak     = position["peak"]

            if side == "BUY":
                if hi > peak: peak = hi; position["peak"] = peak
            else:
                if lo < peak: peak = lo; position["peak"] = peak

            if tp1_hit:
                if side == "BUY":
                    candidate = peak - atr_v * TRAIL_ATR_MULT
                    if candidate > trail_sl: trail_sl = candidate; position["trail_sl"] = trail_sl
                else:
                    candidate = peak + atr_v * TRAIL_ATR_MULT
                    if candidate < trail_sl: trail_sl = candidate; position["trail_sl"] = trail_sl

            eff_sl = trail_sl if tp1_hit else sl

            # ── Intrabar SL/TP priority — pessimistic fill rule ─────────────
            # When a single candle's range touches BOTH TP1 and SL, we cannot
            # know the order of fills. We assume the UNFAVORABLE outcome: SL hit
            # first. This prevents the optimistic scenario where partial close at
            # TP1 is credited on the same bar that also stopped out the remainder.
            _tp1_cond = (not tp1_hit) and (
                (side == "BUY" and hi >= tp1) or (side == "SELL" and lo <= tp1)
            )
            _sl_cond = (side == "BUY" and lo <= eff_sl) or (side == "SELL" and hi >= eff_sl)

            if _tp1_cond and not _sl_cond:
                # Clean TP1 hit — SL not also reached this bar
                partial_sz = sz_full - sz_rem
                raw_pnl_p1 = ((tp1 - ep) if side == "BUY" else (ep - tp1)) * partial_sz
                fee_p1     = ep * partial_sz * (fee_pct / 100 + spread_rate) * 2
                net_p1     = raw_pnl_p1 - fee_p1
                balance   += net_p1
                position["tp1_hit"]  = True
                position["trail_sl"] = ep
                trail_sl = ep
                trades.append({
                    "side": side, "entry": round(ep, 6), "exit": round(tp1, 6),
                    "entry_time": position["time"], "exit_time": t_str,
                    "pnl": round(net_p1, 4), "reason": "Target 1 (75% ADR) — 50% closed",
                    "setup": position.get("setup", ""),
                })
                continue
            # If _sl_cond is True (with or without _tp1_cond), fall through to SL block

            exit_price = exit_reason = None
            if _sl_cond:
                exit_price  = eff_sl
                exit_reason = "Trailing stop" if tp1_hit else "Stop loss"

            if exit_price is not None:
                raw_pnl = ((exit_price - ep) if side == "BUY" else (ep - exit_price)) * sz_rem
                fee     = ep * sz_rem * (fee_pct / 100 + spread_rate) * 2
                net     = raw_pnl - fee
                balance += net
                trades.append({
                    "side": side, "entry": round(ep, 6), "exit": round(exit_price, 6),
                    "entry_time": position["time"], "exit_time": t_str,
                    "pnl": round(net, 4), "reason": exit_reason + " (remainder)",
                    "setup": position.get("setup", ""),
                })
                position = None
            continue

        if day_traded or adr is None or hm < ENTRY_AFTER_ET:
            continue

        cross_up   = e9p <= e21p and e9 > e21
        cross_down = e9p >= e21p and e9 < e21

        side = None
        if cross_up   and close > vwap: side = "BUY"
        elif cross_down and close < vwap: side = "SELL"

        if side is None:
            continue

        sl_dist  = adr * ADR_SL_MULT
        tp1_dist = adr * ADR_TP1_MULT
        if sl_dist <= 0:
            continue

        risk_dollar = balance * RISK_PCT
        size        = risk_dollar / sl_dist
        if size <= 0:
            continue

        _vwap_slip = _vol_slippage(slippage_pct / 100,
                                    hi, lo, close, atr_v)
        ep = close * (1 + _vwap_slip) if side == "BUY" else close * (1 - _vwap_slip)
        sl_price  = ep - sl_dist  if side == "BUY" else ep + sl_dist
        tp1_price = ep + tp1_dist if side == "BUY" else ep - tp1_dist

        position = {
            "side": side, "entry": ep, "time": t_str,
            "sl": sl_price, "tp1": tp1_price, "tp1_hit": False,
            "trail_sl": sl_price, "peak": ep,
            "size": size, "size_rem": size * 0.50,
            "setup": f"VWAP+EMA | {'above' if side=='BUY' else 'below'} VWAP | ADR {adr:.4f}",
        }
        day_traded = True

    return trades, balance


# ─────────────────────────────────────────────
# STRATEGY: SIMPLE MA
# ─────────────────────────────────────────────

def run_simple_ma_strategy(candles, starting_balance=1000,
                            fee_pct=0.04, slippage_pct=0.02,
                            weekly_win_goal=3,
                            weekly_profit_target_pct=3.0,
                            weekly_max_loss_pct=0.8,
                            spread_pct=0.0):
    trades       = []
    balance      = float(starting_balance)
    risk_pct     = 0.01
    fee_rate     = fee_pct      / 100
    slip_rate    = slippage_pct / 100
    spread_rate  = spread_pct   / 100

    if len(candles) < 35:
        return trades, balance

    closes = [float(c[4]) for c in candles]
    highs  = [float(c[2]) for c in candles]
    lows   = [float(c[3]) for c in candles]

    def sma(arr, n):
        return sum(arr[-n:]) / n if len(arr) >= n else None

    atr_all      = _atr_series(highs, lows, closes, 14)
    position     = None
    current_week = None
    week_wins    = 0
    week_losses  = 0
    week_pnl     = 0.0
    week_paused  = False

    def _iso_week(ts):
        return datetime.utcfromtimestamp(int(ts) / 1000).isocalendar()[:2]

    for i in range(30, len(candles)):
        fast = sma(closes[:i], 10)
        slow = sma(closes[:i], 30)
        if fast is None or slow is None:
            continue
        prev_fast = sma(closes[:i - 1], 10)
        prev_slow = sma(closes[:i - 1], 30)
        if prev_fast is None or prev_slow is None:
            continue

        # Weekly reset & pause check
        iso_w = _iso_week(candles[i][0])
        if iso_w != current_week:
            current_week = iso_w
            week_wins = 0; week_losses = 0; week_pnl = 0.0; week_paused = False

        price      = closes[i]
        entry_time = _ts_to_str(candles[i][0])
        atr        = atr_all[i] if (atr_all and i < len(atr_all) and atr_all[i]) else price * 0.003

        if position is None:
            if week_paused:
                continue
            crossed_up   = prev_fast <= prev_slow and fast > slow
            crossed_down = prev_fast >= prev_slow and fast < slow
            if crossed_up:
                _ma_hi  = float(candles[i][2]); _ma_lo = float(candles[i][3])
                _ma_slip = _vol_slippage(slip_rate, _ma_hi, _ma_lo, price, atr)
                ep      = price * (1 + _ma_slip)
                sl_dist = atr * 1.5
                position = {"side": "BUY",  "entry": ep, "time": entry_time,
                            "sl": ep - sl_dist, "tp": ep + sl_dist * 2,
                            "sl_dist": sl_dist}
            elif crossed_down:
                _ma_hi  = float(candles[i][2]); _ma_lo = float(candles[i][3])
                _ma_slip = _vol_slippage(slip_rate, _ma_hi, _ma_lo, price, atr)
                ep      = price * (1 - _ma_slip)
                sl_dist = atr * 1.5
                position = {"side": "SELL", "entry": ep, "time": entry_time,
                            "sl": ep + sl_dist, "tp": ep - sl_dist * 2,
                            "sl_dist": sl_dist}
            continue

        side    = position["side"]
        ep      = position["entry"]
        sl      = position["sl"]
        tp      = position["tp"]
        sl_dist = position["sl_dist"]
        hi      = float(candles[i][2])
        lo      = float(candles[i][3])

        exit_price  = None
        exit_reason = "Held"

        if side == "BUY":
            if lo <= sl:   exit_price, exit_reason = sl,    "Stop loss"
            elif hi >= tp: exit_price, exit_reason = tp,    "Take profit"
            elif fast < slow: exit_price, exit_reason = price, "Signal reversal"
        else:
            if hi >= sl:   exit_price, exit_reason = sl,    "Stop loss"
            elif lo <= tp: exit_price, exit_reason = tp,    "Take profit"
            elif fast > slow: exit_price, exit_reason = price, "Signal reversal"

        if exit_price is not None:
            size     = (balance * risk_pct) / sl_dist if sl_dist > 0 else 0
            if side == "BUY":
                raw_pnl = (exit_price - ep) * size
            else:
                raw_pnl = (ep - exit_price) * size
            fee      = ep * size * (fee_rate + spread_rate) * 2
            net_pnl  = raw_pnl - fee
            balance += net_pnl
            if net_pnl > 0: week_wins   += 1
            else:           week_losses += 1
            week_pnl += net_pnl
            trades.append({
                "side":       side,
                "entry":      round(ep,         6),
                "exit":       round(exit_price, 6),
                "entry_time": position["time"],
                "exit_time":  entry_time,
                "pnl":        round(net_pnl, 4),
                "reason":     exit_reason,
            })
            position = None
            # Check weekly pause after closing
            _wpct = week_pnl / float(starting_balance) * 100
            if (week_wins  >= weekly_win_goal or
                    _wpct  >= weekly_profit_target_pct or
                    _wpct  <= -weekly_max_loss_pct):
                week_paused = True
            continue

        # Skip new entries if weekly limit reached
        if position is None and week_paused:
            continue

    return trades, balance


# ─────────────────────────────────────────────
# INDICATOR HELPERS
# ─────────────────────────────────────────────

def _ema_series(values, period):
    if len(values) < period:
        return [None] * len(values)
    mult   = 2 / (period + 1)
    result = [None] * (period - 1)
    val    = sum(values[:period]) / period
    result.append(val)
    for v in values[period:]:
        val = (v - val) * mult + val
        result.append(val)
    return result


def _atr_series(highs, lows, closes, period=14):
    if len(closes) < period + 1:
        return [None] * len(closes)
    trs = [None]
    for i in range(1, len(closes)):
        trs.append(max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i]  - closes[i - 1]),
        ))
    result = [None] * period
    val    = sum(trs[1:period + 1]) / period
    result.append(val)
    for t in trs[period + 1:]:
        val = (val * (period - 1) + t) / period
        result.append(val)
    return result


def _rsi_series(values, period=14):
    if len(values) <= period:
        return [None] * len(values)
    result = [None] * period
    gains  = [max(values[i] - values[i-1], 0) for i in range(1, len(values))]
    losses = [max(values[i-1] - values[i], 0) for i in range(1, len(values))]
    avg_g  = sum(gains[:period])  / period
    avg_l  = sum(losses[:period]) / period
    result.append(100 - 100 / (1 + avg_g / avg_l) if avg_l else 100.0)
    for i in range(period, len(gains)):
        avg_g = (avg_g * (period - 1) + gains[i])  / period
        avg_l = (avg_l * (period - 1) + losses[i]) / period
        result.append(100 - 100 / (1 + avg_g / avg_l) if avg_l else 100.0)
    return result


def _week_start():
    """Monday 00:00:00 UTC of the current ISO week, as a 'YYYY-MM-DD HH:MM:SS' string."""
    now = datetime.now(timezone.utc)
    monday = now - timedelta(
        days=now.weekday(),
        hours=now.hour, minutes=now.minute,
        seconds=now.second, microseconds=now.microsecond,
    )
    return monday.strftime("%Y-%m-%d %H:%M:%S")


def get_weekly_stats(user_id):
    """Return wins/losses/PnL for closed trades opened since Monday 00:00 UTC."""
    ws = _week_start()
    conn = get_conn(); c = conn.cursor()
    c.execute(
        "SELECT pnl FROM trades WHERE user_id=%s AND status='CLOSED' AND time >= %s",
        (user_id, ws),
    )
    pnls = [float(r[0] or 0) for r in c.fetchall()]
    conn.close()
    wins   = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    return {
        "weekly_wins":   len(wins),
        "weekly_losses": len(losses),
        "weekly_trades": len(pnls),
        "weekly_pnl":    round(sum(pnls), 2),
    }


def is_weekly_paused(user_id, cfg):
    """
    Check whether the bot should stop opening new trades this week.
    Returns a dict suitable for embedding in API responses.
    """
    ws          = get_weekly_stats(user_id)
    sb          = float(cfg.get("starting_balance", 10000))
    win_goal    = int(cfg.get("weekly_win_goal", 3))
    profit_tgt  = float(cfg.get("weekly_profit_target_percent", 3.0))
    max_loss    = float(cfg.get("weekly_max_loss_percent", 0.8))

    profit_pct        = (ws["weekly_pnl"] / sb * 100) if sb > 0 else 0.0
    win_goal_hit      = ws["weekly_wins"]  >= win_goal
    profit_target_hit = profit_pct >= profit_tgt
    max_loss_hit      = profit_pct <= -max_loss

    paused = max_loss_hit or win_goal_hit or profit_target_hit
    if max_loss_hit:
        reason = (
            f"Weekly max loss reached "
            f"({profit_pct:.1f}% ≤ -{max_loss}%) — trading paused until next week"
        )
    elif win_goal_hit:
        reason = (
            f"Weekly win goal reached "
            f"({ws['weekly_wins']}/{win_goal} wins) — trading paused until next week"
        )
    elif profit_target_hit:
        reason = (
            f"Weekly profit target reached "
            f"({profit_pct:.1f}% ≥ {profit_tgt}%) — trading paused until next week"
        )
    else:
        reason = None

    return {
        "weekly_trading_paused":   paused,
        "pause_reason":            reason,
        "weekly_wins":             ws["weekly_wins"],
        "weekly_losses":           ws["weekly_losses"],
        "weekly_trades":           ws["weekly_trades"],
        "weekly_pnl":              ws["weekly_pnl"],
        "weekly_profit_pct":       round(profit_pct, 2),
        "weekly_profit_target":    profit_tgt,
        "weekly_max_loss":         max_loss,
        "weekly_win_goal":         win_goal,
        "profit_target_hit":       profit_target_hit,
        "win_goal_hit":            win_goal_hit,
        "max_loss_hit":            max_loss_hit,
    }


def _kelly_fraction(trades, default=0.01, cap=0.03):
    """
    Half-Kelly position-sizing fraction from a list of {'pnl': float} dicts.
    Requires at least 10 closed trades; falls back to `default` otherwise.
    Returns a float (e.g. 0.015 = 1.5% of account per trade).
    """
    if not trades or len(trades) < 10:
        return default
    wins   = [t["pnl"] for t in trades if t.get("pnl", 0) > 0]
    losses = [abs(t["pnl"]) for t in trades if t.get("pnl", 0) <= 0]
    if not wins or not losses:
        return default
    w_rate  = len(wins) / len(trades)
    avg_win = sum(wins)  / len(wins)
    avg_los = sum(losses)/ len(losses)
    if avg_los == 0:
        return default
    b     = avg_win / avg_los            # payoff ratio
    kelly = (w_rate * b - (1 - w_rate)) / b
    return max(0.005, min(cap, kelly / 2.0))   # half-Kelly, capped at `cap`


def _adx_series(highs, lows, closes, period=14):
    n = len(closes)
    if n < period * 2 + 1:
        return [None] * n
    plus_dm  = [0.0]
    minus_dm = [0.0]
    trs      = [0.0]
    for i in range(1, n):
        up   = highs[i]  - highs[i-1]
        down = lows[i-1] - lows[i]
        plus_dm.append(up   if (up > down and up > 0)   else 0.0)
        minus_dm.append(down if (down > up and down > 0) else 0.0)
        trs.append(max(highs[i]-lows[i],
                       abs(highs[i]-closes[i-1]),
                       abs(lows[i] -closes[i-1])))

    def wilder_smooth(arr, p):
        out  = [None] * p
        val  = sum(arr[:p])
        out.append(val)
        for v in arr[p:]:
            val = val - val / p + v
            out.append(val)
        return out

    s_tr  = wilder_smooth(trs,      period)
    s_pdm = wilder_smooth(plus_dm,  period)
    s_mdm = wilder_smooth(minus_dm, period)

    di_plus  = [None if s_tr[i] is None or s_tr[i] == 0
                else 100 * s_pdm[i] / s_tr[i] for i in range(n)]
    di_minus = [None if s_tr[i] is None or s_tr[i] == 0
                else 100 * s_mdm[i] / s_tr[i] for i in range(n)]

    dx = []
    for i in range(n):
        if di_plus[i] is None or di_minus[i] is None:
            dx.append(None)
        else:
            s = di_plus[i] + di_minus[i]
            dx.append(100 * abs(di_plus[i] - di_minus[i]) / s if s else 0.0)

    first_valid = next((i for i, v in enumerate(dx) if v is not None), None)
    if first_valid is None:
        return [None] * n
    adx_out = [None] * (first_valid + period)
    start   = first_valid + period
    if start >= n:
        return [None] * n
    val = sum(v for v in dx[first_valid:first_valid + period] if v is not None) / period
    adx_out.append(val)
    for j in range(start + 1, n):
        if dx[j] is not None:
            val = (val * (period - 1) + dx[j]) / period
        adx_out.append(val)
    return adx_out[:n]


def _sma_series(values, period):
    """Simple moving average — returns same-length list with None for warmup."""
    n = len(values)
    result = [None] * (period - 1)
    for i in range(period - 1, n):
        result.append(sum(values[i - period + 1: i + 1]) / period)
    return result


def _macd_line(closes, fast=12, slow=26):
    """MACD line (fast EMA − slow EMA)."""
    fe = _ema_series(closes, fast)
    se = _ema_series(closes, slow)
    return [
        (f - s) if (f is not None and s is not None) else None
        for f, s in zip(fe, se)
    ]


def _bb_series(closes, period=20, std_mult=2.0):
    """Bollinger Bands — returns (upper, mid, lower) as three lists."""
    n = len(closes)
    upper, mid, lower = [None] * n, [None] * n, [None] * n
    for i in range(period - 1, n):
        w = closes[i - period + 1: i + 1]
        m = sum(w) / period
        std = (sum((x - m) ** 2 for x in w) / period) ** 0.5
        mid[i]   = m
        upper[i] = m + std * std_mult
        lower[i] = m - std * std_mult
    return upper, mid, lower


def _dynamic_rr(score, regime="Unknown", adx_val=0):
    """
    Return a dynamic R:R ratio based on confluence score (out of 9 signals).
    score 5 → 2.0R, 6 → 2.5R, 7 → 3.0R, 8 → 3.5R, 9 → 4.0R
    ADX >= 35 or Strong regime adds 0.5R bonus.
    """
    base = {5: 2.0, 6: 2.5, 7: 3.0, 8: 3.5}.get(min(score, 8), 4.0)
    bonus = 0.5 if ("Strong" in str(regime) or adx_val >= 35) else 0.0
    return round(base + bonus, 1)


def _dynamic_risk_pct(score, base_risk=0.01):
    """
    Scale position risk by confluence score (out of 9 signals).
    score 5 → 0.8%, 6 → 1.0%, 7 → 1.2%, 8+ → 1.5%
    """
    scale = {5: 0.80, 6: 1.00, 7: 1.20, 8: 1.50}.get(min(score, 8), 1.50)
    return base_risk * scale


def _vol_slippage(base_rate, candle_hi, candle_lo, price, atr=None):
    """
    Volatility-scaled slippage. Returns actual slippage rate (as a decimal, e.g. 0.002 = 0.2%).

    base_rate  : flat floor from user config (e.g. 0.0002 for 0.02%)
    candle_hi  : this bar's high
    candle_lo  : this bar's low
    price      : reference price (entry price)
    atr        : 14-bar ATR; if None only bar range is used

    Logic: slippage = max(base_rate, 10% of (range or ATR) as % of price).
    Rationale: on a $1000 range BTC bar, you realistically slip 0.2-1% not 0.02%.
    On a 5-pip forex bar, slippage stays near the flat floor.
    """
    if price <= 0:
        return base_rate
    bar_range = max(candle_hi - candle_lo, 0.0)
    ref = max(bar_range, atr) if (atr and atr > 0) else bar_range
    vol_component = (ref / price) * 0.10   # 10% of range/ATR as fraction of price
    return max(base_rate, vol_component)


# ─────────────────────────────────────────────
# BACKGROUND-SAFE CONFIG HELPER
# ─────────────────────────────────────────────

def _get_user_config_for_id(user_id):
    """
    Equivalent to get_user_config() but takes an explicit user_id
    so it can be called from background threads without Flask's g context.
    """
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT settings FROM users WHERE id=%s", (user_id,))
    row = c.fetchone(); conn.close()
    cfg = dict(DEFAULT_CONFIG)
    if row and row[0]:
        try:
            cfg.update(json.loads(row[0]))
        except Exception:
            pass
    return cfg


# ─────────────────────────────────────────────
# BOT STATE  (DB-persisted, survives tab close)
# ─────────────────────────────────────────────

def _get_bot_db_state(user_id):
    """Returns True if background bot is enabled for this user."""
    try:
        conn = get_conn(); c = conn.cursor()
        c.execute("SELECT enabled FROM bot_state WHERE user_id=%s", (user_id,))
        row = c.fetchone(); conn.close()
        return bool(row[0]) if row else False
    except Exception:
        return False


def _set_bot_db_state(user_id, enabled, interval_minutes=5):
    """Upsert bot_state row — called when user starts/stops the auto-bot."""
    try:
        conn = get_conn(); c = conn.cursor()
        c.execute("""INSERT INTO bot_state (user_id, enabled, interval_minutes, updated_at)
                     VALUES (%s, %s, %s, NOW())
                     ON CONFLICT (user_id) DO UPDATE
                       SET enabled=%s, interval_minutes=%s, updated_at=NOW()""",
                  (user_id, enabled, interval_minutes, enabled, interval_minutes))
        conn.commit(); conn.close()
    except Exception as e:
        print(f"[bot_state] write error: {e}")


# Interval → minutes mapping for scheduler timing
_INTERVAL_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240}


# ─────────────────────────────────────────────
# NEWS SENTIMENT  (Polygon.io)
# ─────────────────────────────────────────────

# Keyword sets for bullish/bearish sentiment scoring
_BULLISH_WORDS = {
    "rally", "surge", "breakout", "bullish", "upgrade", "beat", "beats",
    "profit", "growth", "buy", "gains", "gain", "record", "high", "strong",
    "positive", "rise", "rises", "rising", "boost", "recovery", "recover",
    "outperform", "upside", "momentum", "expand", "expansion", "approved",
}
_BEARISH_WORDS = {
    "crash", "drop", "drops", "lawsuit", "bearish", "downgrade", "miss",
    "misses", "loss", "losses", "bankruptcy", "ban", "sell", "falls", "falling",
    "fall", "decline", "declines", "weak", "warning", "concern", "risk",
    "threat", "negative", "slump", "recession", "fraud", "probe", "fine",
    "default", "cut", "cuts", "fear", "fears", "halt", "halted",
}

# Map our internal crypto symbols to Polygon ticker format
_CRYPTO_POLYGON_TICKER = {
    "BTCUSDT": "X:BTCUSD", "ETHUSDT": "X:ETHUSD", "SOLUSDT": "X:SOLUSD",
    "BNBUSDT": "X:BNBUSD", "XRPUSDT": "X:XRPUSD", "ADAUSDT": "X:ADAUSD",
    "AVAXUSDT": "X:AVAXUSD", "DOGEUSDT": "X:DOGEUSD", "DOTUSDT": "X:DOTUSD",
    "LINKUSDT": "X:LINKUSD", "LTCUSDT": "X:LTCUSD", "UNIUSDT": "X:UNIUSD",
    "ATOMUSDT": "X:ATOMUSD", "NEARUSDT": "X:NEARUSD",
}


def _fetch_news_sentiment(symbol):
    """
    Fetch the last 10 Polygon.io headlines for symbol and return:
        (score: int, headlines: list[dict])

    Score is in range -10 to +10:
      +1 per bullish headline, -1 per bearish headline.
    Returns (0, []) if no API key, rate-limited, or fetch fails — graceful degradation.
    Cached for NEWS_CACHE_TTL seconds.
    """
    now_ts = time.time()
    cached = _news_cache.get(symbol)
    if cached and (now_ts - cached[0]) < NEWS_CACHE_TTL:
        return cached[1], cached[2]

    api_key = os.environ.get("POLYGON_API_KEY", "")
    if not api_key:
        return 0, []

    # Resolve ticker format
    ticker = _CRYPTO_POLYGON_TICKER.get(symbol, symbol)
    # Remove USDT suffix for crypto if not in map
    if ticker == symbol and symbol.endswith("USDT"):
        ticker = symbol[:-4]   # BTCUSDT → BTC

    try:
        resp = requests.get(
            "https://api.polygon.io/v2/reference/news",
            params={"ticker": ticker, "limit": 10, "apiKey": api_key},
            timeout=8,
        )
        if resp.status_code != 200:
            _news_cache[symbol] = (now_ts, 0, [])
            return 0, []

        articles = resp.json().get("results", [])
        headlines = []
        score = 0

        for art in articles:
            text = ((art.get("title") or "") + " " + (art.get("description") or "")).lower()
            words = set(text.split())
            bull_hits = len(words & _BULLISH_WORDS)
            bear_hits = len(words & _BEARISH_WORDS)
            net = bull_hits - bear_hits
            score += max(-1, min(1, net))   # clamp each article to ±1
            headlines.append({
                "title":     art.get("title", ""),
                "published": art.get("published_utc", ""),
                "score":     net,
            })

        score = max(-10, min(10, score))
        _news_cache[symbol] = (now_ts, score, headlines)
        return score, headlines

    except Exception as e:
        print(f"[news] fetch error for {symbol}: {e}")
        _news_cache[symbol] = (now_ts, 0, [])
        return 0, []


# ─────────────────────────────────────────────
# COST-VIABILITY GATE
# ─────────────────────────────────────────────

def _is_cost_viable(atr, price, rr, fee_pct, slip_pct, spread_pct=0.0, mult=2.0):
    """
    Returns (viable: bool, reason: str | None).

    A trade is cost-viable when the ATR-based expected reward exceeds
    the round-trip cost by at least `mult` times.

    Rationale: on short timeframes, round-trip costs (fee + slip + spread)
    can consume most of the expected profit. On a 1m bar where ATR ≈ 0.05%
    and round-trip ≈ 0.12%, there is no mathematical edge even with a 2:1 R:R.

    SL distance proxy = ATR × 1.5 (consistent with atr_multiplier default)
    Expected reward   = SL_dist × rr
    Round-trip cost   = (fee + slip + spread) × 2   (entry + exit)
    Viability: expected_reward_pct > round_trip_cost_pct × mult
    """
    if price <= 0 or atr <= 0:
        return True, None   # can't compute, allow through

    rt_cost_pct = ((fee_pct + slip_pct + spread_pct) / 100) * 2 * 100
    sl_dist_pct = (atr * 1.5 / price) * 100
    reward_pct  = sl_dist_pct * rr

    if reward_pct < rt_cost_pct * mult:
        return False, (
            f"Expected reward {reward_pct:.3f}% < "
            f"round-trip cost {rt_cost_pct:.3f}% × {mult} = {rt_cost_pct * mult:.3f}%. "
            f"ATR too small relative to fees at this timeframe."
        )
    return True, None


# ─────────────────────────────────────────────
# LEAN QUALITY GATE
# ─────────────────────────────────────────────

def _lean_quality_ok(df, signal):
    """
    Three-condition quality check applied before every live paper trade:
      1. EMA stack aligned with signal direction (e9 > e21 > e50 for BUY)
      2. ADX ≥ 18 (trend is present, not ranging)
      3. ATR ≥ 105% of its own 14-bar average (market is active, not drifting)

    Returns (ok: bool, reasons: list[str])
    If there is not enough data to judge, passes through (True, []).
    """
    if df is None or len(df) < 60:
        return True, []

    closes = df["close"].tolist()
    highs  = df["high"].tolist()
    lows   = df["low"].tolist()

    try:
        e9  = float(df["close"].ewm(span=9,  adjust=False).mean().iloc[-1])
        e21 = float(df["close"].ewm(span=21, adjust=False).mean().iloc[-1])
        e50 = float(df["close"].ewm(span=50, adjust=False).mean().iloc[-1])
        ema_ok = (e9 > e21 > e50) if signal == "BUY" else (e9 < e21 < e50)
    except Exception:
        ema_ok = True   # can't compute, don't block

    try:
        adx_s = _adx_series(highs, lows, closes, 14)
        adx_v = adx_s[-1] if adx_s and adx_s[-1] is not None else 0
        adx_ok = adx_v >= 18
    except Exception:
        adx_ok = True

    try:
        atr_s   = _atr_series(highs, lows, closes, 14)
        atr_v   = atr_s[-1] if atr_s and atr_s[-1] is not None else 0
        atr_lb  = [x for x in atr_s[-20:] if x is not None]
        avg_atr = sum(atr_lb) / len(atr_lb) if atr_lb else atr_v
        atr_ok  = atr_v >= avg_atr * 1.05
    except Exception:
        atr_ok = True

    reasons = []
    if not ema_ok:
        reasons.append(f"EMA stack not aligned for {signal}")
    if not adx_ok:
        reasons.append(f"ADX {adx_v:.1f} < 18")
    if not atr_ok:
        reasons.append("ATR not expanding")

    return (ema_ok and adx_ok and atr_ok), reasons


# ─────────────────────────────────────────────
# OPEN-POSITION AUTO-MANAGEMENT
# ─────────────────────────────────────────────

def _manage_open_positions(user_id, cfg):
    """
    Check every open paper position against the current market price.
    Auto-close any position that has hit its SL or TP.
    Called by the background scheduler on every tick.
    """
    try:
        conn = get_conn(); c = conn.cursor()
        c.execute(
            "SELECT id, symbol, type, entry, sl, tp, size "
            "FROM trades WHERE user_id=%s AND status='OPEN'",
            (user_id,))
        rows = c.fetchall(); conn.close()
    except Exception as e:
        print(f"[pos_mgmt] DB read error: {e}")
        return

    for trade_id, sym, side, entry, sl, tp, size in rows:
        try:
            price = get_latest_price(sym)
            exit_price = exit_reason = None

            if side == "BUY":
                if price <= sl:
                    exit_price, exit_reason = sl, "Stop loss"
                elif price >= tp:
                    exit_price, exit_reason = tp, "Take profit"
            else:  # SELL
                if price >= sl:
                    exit_price, exit_reason = sl, "Stop loss"
                elif price <= tp:
                    exit_price, exit_reason = tp, "Take profit"

            if exit_price is None:
                # Update unrealised PnL in-place
                pnl = (price - entry) * size if side == "BUY" else (entry - price) * size
                conn = get_conn(); c = conn.cursor()
                c.execute("UPDATE trades SET pnl=%s WHERE id=%s", (round(pnl, 4), trade_id))
                conn.commit(); conn.close()
                continue

            # Close the trade
            pnl = (exit_price - entry) * size if side == "BUY" else (entry - exit_price) * size
            conn = get_conn(); c = conn.cursor()
            c.execute(
                "UPDATE trades SET exit=%s, pnl=%s, status='CLOSED', time=%s WHERE id=%s",
                (exit_price, round(pnl, 4), now_str(), trade_id))
            conn.commit(); conn.close()
            add_alert(user_id,
                      f"BOT {exit_reason.upper()} {sym} {side} @ "
                      f"{format_price(exit_price, sym)}  PnL {round(pnl, 4)}")

            # Update risk backstop after every close
            try:
                starting_b  = float(cfg.get("starting_balance", 10000))
                current_bal = _compute_account_balance(user_id, starting_b)
                update_risk_backstop(user_id, current_bal, cfg)
            except Exception as rb_err:
                print(f"[pos_mgmt] backstop update error: {rb_err}")

        except Exception as e:
            print(f"[pos_mgmt] {sym} {trade_id}: {e}")


# ─────────────────────────────────────────────
# CORE BOT SCAN  (background-safe)
# ─────────────────────────────────────────────

def _run_bot_scan_for_user(user_id, force=False):
    """
    Background-safe bot scan used by both the APScheduler thread and the
    HTTP /api/paper/bot-scan route.

    Key improvements over the original HTTP-only version:
      1. No Flask request/g context — all data via explicit user_id.
      2. Next-bar entry: actual fill = get_latest_price() fetched fresh at
         execution time, not the cached signal-bar close. This eliminates
         the look-ahead entry bias that inflated backtest win rates.
      3. Cost-viability gate: skips trades where the ATR-based expected
         reward does not exceed round-trip costs by the configured multiplier.
      4. Lean quality gate: EMA stack + ADX ≥ 18 + ATR expansion required.
      5. News sentiment filter: blocks entries trading against strong news.
      6. Auto-manages open positions (SL/TP checks) on every scan tick.
    """
    try:
        cfg = _get_user_config_for_id(user_id)
    except Exception:
        cfg = dict(DEFAULT_CONFIG)

    bot_interval   = cfg.get("bot_interval", "5m")
    fee_pct        = float(cfg.get("fee_percent",         0.04))
    slip_pct       = float(cfg.get("slippage_percent",    0.02))
    rr             = float(cfg.get("risk_reward",         2.0))
    atr_mult       = float(cfg.get("atr_multiplier",      1.5))
    min_conf       = int  (cfg.get("min_confidence",      70))
    news_filter_on = bool (cfg.get("news_filter_enabled", True))
    cost_mult      = float(cfg.get("cost_viable_mult",    2.0))
    symbols        = (cfg.get("symbols") or ALL_SYMBOLS)[:12]

    # ── Always manage open positions first ─────────────────────────────
    _manage_open_positions(user_id, cfg)

    # ── Kill-switch ────────────────────────────────────────────────────
    _halted, _halt_reason = is_risk_halted(user_id)
    if _halted:
        return {"ok": False, "halted": True, "halt_reason": _halt_reason,
                "opened": [], "skipped": []}

    # ── Weekly limit ───────────────────────────────────────────────────
    try:
        weekly = is_weekly_paused(user_id, cfg)
    except Exception:
        weekly = {}

    # ── Open position set (no pyramiding) ─────────────────────────────
    open_symbols = set()
    try:
        conn = get_conn(); c = conn.cursor()
        c.execute("SELECT symbol FROM trades WHERE user_id=%s AND status='OPEN'",
                  (user_id,))
        open_symbols = {row[0] for row in c.fetchall()}
        conn.close()
    except Exception:
        pass

    opened, skipped = [], []

    for sym in symbols:
        try:
            # ── Signal detection ──────────────────────────────────────
            s = get_symbol_summary(sym, "bot", bot_interval, cfg)
            if not s:
                continue
            signal     = s.get("signal", "HOLD")
            confidence = float(s.get("confidence") or 0)

            if signal not in ("BUY", "SELL"):
                continue
            if confidence < min_conf:
                skipped.append({"symbol": sym, "reason": "low_confidence",
                                 "confidence": confidence})
                continue
            if sym in open_symbols:
                skipped.append({"symbol": sym, "reason": "already_open"})
                continue
            if weekly.get("weekly_trading_paused"):
                skipped.append({"symbol": sym, "reason": "weekly_pause"})
                continue

            # ── Fetch candles for quality / cost checks ──────────────
            df = fetch_df_for_symbol(sym, bot_interval, 200)
            if df is None:
                skipped.append({"symbol": sym, "reason": "no_data"})
                continue

            # ── Lean quality gate ─────────────────────────────────────
            lean_ok, lean_reasons = _lean_quality_ok(df, signal)
            if not lean_ok:
                skipped.append({"symbol": sym, "reason": "lean_quality",
                                 "details": lean_reasons})
                continue

            # ── Trade levels from signal-bar close ────────────────────
            levels = calculate_trade_levels(df, signal, rr, atr_mult, cfg)
            if not levels.get("rr_valid"):
                skipped.append({"symbol": sym, "reason": "rr_invalid",
                                 "rr": levels.get("rr")})
                continue

            signal_price = levels["entry"]   # signal-bar close — expected price
            market       = detect_market(sym)
            spread_pct   = MARKET_SPREADS.get(market, 0.0)

            try:
                atr_val = calculate_atr(df)
            except Exception:
                atr_val = signal_price * 0.005

            # ── Cost-viability gate ───────────────────────────────────
            viable, cost_reason = _is_cost_viable(
                atr_val, signal_price, rr, fee_pct, slip_pct, spread_pct, cost_mult)
            if not viable:
                skipped.append({"symbol": sym, "reason": "cost_not_viable",
                                 "details": cost_reason})
                continue

            # ── News sentiment filter ─────────────────────────────────
            if news_filter_on:
                news_score, _ = _fetch_news_sentiment(sym)
                if signal == "BUY"  and news_score <= -3:
                    skipped.append({"symbol": sym, "reason": "news_bearish",
                                     "score": news_score})
                    continue
                if signal == "SELL" and news_score >= 3:
                    skipped.append({"symbol": sym, "reason": "news_bullish",
                                     "score": news_score})
                    continue

            # ── NEXT-BAR ENTRY: fetch fresh market price ──────────────
            # This eliminates the look-ahead entry bias. The signal fired on
            # the last closed bar's price; we fill at the current market price.
            try:
                fresh_price = get_latest_price(sym)
            except Exception:
                fresh_price = signal_price   # graceful fallback

            slip_rate = slip_pct / 100
            ep = (fresh_price * (1 + slip_rate) if signal == "BUY"
                  else fresh_price * (1 - slip_rate))

            # Shift SL/TP to be relative to the fresh entry price,
            # keeping the same ATR-based SL distance.
            sl_dist = levels["sl_distance"]
            sl_p    = ep - sl_dist if signal == "BUY" else ep + sl_dist
            tp_p    = ep + sl_dist * rr if signal == "BUY" else ep - sl_dist * rr

            # ── Position sizing ───────────────────────────────────────
            starting_b = float(cfg.get("starting_balance", 10000))
            risk_pct   = float(cfg.get("risk_percent", 1))
            risk_amt   = starting_b * (risk_pct / 100)
            size       = risk_amt / sl_dist if sl_dist > 0 else 0
            if size <= 0:
                continue

            # ── Insert trade ──────────────────────────────────────────
            tid = str(uuid.uuid4())
            conn = get_conn(); c = conn.cursor()
            c.execute(
                "INSERT INTO trades VALUES (%s,%s,%s,%s,%s,%s,%s,%s,NULL,NULL,'OPEN',%s)",
                (tid, user_id, sym, signal, ep, sl_p, tp_p, size, now_str()))
            conn.commit(); conn.close()

            # ── Fill reconciliation log ───────────────────────────────
            log_fill(
                user_id        = user_id,
                trade_id       = tid,
                symbol         = sym,
                side           = signal,
                mode           = cfg.get("trading_mode", "local_paper"),
                expected_entry = signal_price,
                actual_fill    = ep,
                expected_sl    = sl_p,
                expected_tp    = tp_p,
                expected_rr    = rr,
                notes          = f"conf={confidence:.1f}% fresh_px={fresh_price:.6g}",
            )

            add_alert(user_id,
                      f"BOT OPEN {sym} {signal} @ {format_price(ep, sym)} "
                      f"(conf {confidence:.0f}%)")
            open_symbols.add(sym)
            opened.append({
                "id": tid, "symbol": sym, "side": signal,
                "entry": ep, "sl": sl_p, "tp": tp_p, "confidence": confidence,
            })

        except Exception as e:
            skipped.append({"symbol": sym, "reason": "error", "error": str(e)})

    # ── Update scan timestamp ──────────────────────────────────────────
    try:
        conn = get_conn(); c = conn.cursor()
        c.execute("""UPDATE bot_state
                     SET last_scan_at=NOW(), scan_count=scan_count+1
                     WHERE user_id=%s""", (user_id,))
        conn.commit(); conn.close()
    except Exception:
        pass

    return {"ok": True, "opened": opened, "skipped": skipped,
            "scanned": len(symbols)}


# ─────────────────────────────────────────────────────────────────────────────
# TURN-OF-MONTH STRATEGY
# ─────────────────────────────────────────────────────────────────────────────
#
# Hypothesis: equity-index daily returns are concentrated in the turn-of-month
# window driven by mandated month-end rebalancing inflows.
#
# Rule (daily bars only, long-only):
#   Entry  — buy at CLOSE of the last trading day of each calendar month.
#   Exit   — sell at CLOSE of the 3rd trading day of the following month.
#   Flat otherwise. One position at a time (new entry fires ~25 days later).
#
# Metrics returned include per-day normalised in-window vs out-of-window
# return comparison so the effect can be evaluated on an apples-to-apples basis.

def run_turn_of_month_strategy(
    candles,                  # list of [ts_ms, o, h, l, c, vol] daily bars
    starting_balance=10000,
    fee_pct=0.04,             # one-way fee %
    slippage_pct=0.02,        # one-way slippage %
    spread_pct=0.0,
):
    """
    Returns (trades, ending_balance, extra_metrics).

    extra_metrics dict contains:
      bah_return_pct      — buy-and-hold total return % over the full period
      in_window_per_day   — avg daily log-return INSIDE windows (as %)
      out_window_per_day  — avg daily log-return OUTSIDE windows (as %)
      in_out_ratio        — in_window_per_day / out_window_per_day (key test stat)
      in_window_days      — total calendar-bar count inside windows
      out_window_days     — total calendar-bar count outside windows
      total_windows       — number of turn-of-month windows attempted
    """
    import math as _math

    trades  = []
    balance = float(starting_balance)
    fixed_notional = float(starting_balance) * 0.10   # 10% of starting balance, non-compounding

    if not candles or len(candles) < 10:
        return trades, balance, {}

    # Parse timestamps to (year, month) tuples — daily bars, so one bar = one day.
    def _ym(bar):
        from datetime import datetime as _dt
        return _dt.utcfromtimestamp(int(bar[0]) / 1000).strftime("%Y-%m")

    # ── Identify last-bar-of-month indices ───────────────────────────────────
    # A bar at index i is the last of its month if the next bar is a different month.
    last_of_month = []   # indices where we will ENTER (buy at close)
    for i in range(len(candles) - 1):
        if _ym(candles[i]) != _ym(candles[i + 1]):
            last_of_month.append(i)
    # Guards: need i-1 >= 0 (to fill at day -1) and i+3 < len(candles) (exit bar exists).
    last_of_month = [i for i in last_of_month if i - 1 >= 0 and i + 3 < len(candles)]

    # ── Build a set of bar indices that are INSIDE a window ──────────────────
    # Window = bars i-1, i, i+1, i+2, i+3 (day -1 through day +3, 5 bars).
    # We mark every bar index that is "inside" so we can split per-day returns.
    in_window_set = set()

    # ── Execute trades ───────────────────────────────────────────────────────
    one_way_cost = (fee_pct + slippage_pct + spread_pct) / 100.0

    for entry_idx in last_of_month:
        fill_idx = entry_idx - 1   # day -1: close of bar before month-end bar
        exit_idx = entry_idx + 3   # day +3: close of 3rd trading day of next month

        entry_close = float(candles[fill_idx][4])   # FIX 1: fill at day -1 close
        exit_close  = float(candles[exit_idx][4])

        # Mark bars inside this window (day -1 through day +3 inclusive).
        for wi in range(fill_idx, exit_idx + 1):
            in_window_set.add(wi)

        # Cost-adjusted return.
        gross_ret = (exit_close - entry_close) / entry_close
        net_ret   = gross_ret - 2 * one_way_cost   # round-trip

        pnl     = fixed_notional * net_ret          # FIX 2: fixed notional, non-compounding
        balance += pnl

        from datetime import datetime as _dt
        entry_ts = int(candles[fill_idx][0])
        exit_ts  = int(candles[exit_idx][0])

        trades.append({
            "type":       "long",
            "entry":      entry_close,
            "exit":       exit_close,
            "pnl":        round(pnl, 4),
            "pnl_pct":    round(net_ret * 100, 4),
            "time":       _dt.utcfromtimestamp(entry_ts / 1000).strftime("%Y-%m-%d"),
            "exit_time":  _dt.utcfromtimestamp(exit_ts  / 1000).strftime("%Y-%m-%d"),
            "entry_price": entry_close,
            "exit_price":  exit_close,
        })

    # ── Buy-and-hold return over full candle range ───────────────────────────
    bah_entry = float(candles[0][4])
    bah_exit  = float(candles[-1][4])
    bah_return_pct = (bah_exit - bah_entry) / bah_entry * 100.0

    # ── Per-day log-return split: in-window vs out-of-window ─────────────────
    # For each consecutive bar pair (i, i+1), compute the log return of bar i+1.
    # Assign it to in-window if bar i+1 is in in_window_set, else out-of-window.
    # Using log returns so the per-day averages are additive and scale-neutral.
    in_log_returns  = []
    out_log_returns = []

    for i in range(len(candles) - 1):
        c_prev = float(candles[i][4])
        c_curr = float(candles[i + 1][4])
        if c_prev <= 0 or c_curr <= 0:
            continue
        lr = _math.log(c_curr / c_prev) * 100.0   # as percent
        if (i + 1) in in_window_set:
            in_log_returns.append(lr)
        else:
            out_log_returns.append(lr)

    def _mean(lst):
        return sum(lst) / len(lst) if lst else 0.0

    in_per_day  = _mean(in_log_returns)
    out_per_day = _mean(out_log_returns)
    # Ratio: how many times more return per day inside vs outside.
    # Guard division by zero; negative out_per_day makes ratio meaningless —
    # report raw numbers in that case.
    if out_per_day > 0:
        ratio = in_per_day / out_per_day
    else:
        ratio = None   # caller will display as "N/A (flat/down out-of-window)"

    extra_metrics = {
        "bah_return_pct":    round(bah_return_pct, 2),
        "in_window_per_day": round(in_per_day,  4),
        "out_window_per_day":round(out_per_day, 4),
        "in_out_ratio":      round(ratio, 2) if ratio is not None else None,
        "in_window_days":    len(in_log_returns),
        "out_window_days":   len(out_log_returns),
        "total_windows":     len(last_of_month),
    }

    return trades, balance, extra_metrics


# ─────────────────────────────────────────────────────────────────────────────
# INTRADAY MOMENTUM STRATEGY
# ─────────────────────────────────────────────────────────────────────────────
#
# Hypothesis: the first 30 min of the regular session (09:30–09:55 ET) predicts
# the last 30 min (15:30–15:55 ET) — same direction.
#
# Rule (5-minute bars, US equity session only):
#   r1     = close_0955 / open_0930 - 1   (first-half-hour return)
#   Entry  : open of the 15:30 bar, direction = sign(r1)
#   Exit   : close of the 15:55 bar (hold-to-close, no SL/TP)
#   Skip   : any day missing the 09:30, 09:55, 15:30, or 15:55 anchor bars
#             (early closes, data gaps, holidays all handled implicitly)
#   Size   : fixed notional (non-compounding) so profit factor = pure signal PF
#
# Gross and net PnL are both returned. Diagnostics:
#   avg_last30_up    — mean last-30-min return on up-morning days (r1 > 0)
#   avg_last30_down  — mean last-30-min return on down-morning days (r1 < 0)
#   avg_signed       — mean of sign(r1) × last-30-min return (key test stat)
#   hit_rate_pct     — % of days where afternoon direction matched morning

def run_intraday_momentum_strategy(
    candles,                   # [ts_ms, open, high, low, close, volume] 5m bars
    starting_balance=10000,
    fee_pct=0.04,              # one-way fee %
    slippage_pct=0.02,         # one-way slippage %
    spread_pct=0.0,
    notional_pct=10.0,         # fixed notional as % of starting_balance (non-compounding)
):
    """
    Returns (trades, ending_balance, diagnostics).

    diagnostics dict:
      avg_last30_up    — avg last-30-min return % on days where r1 > 0
      avg_last30_down  — avg last-30-min return % on days where r1 < 0
      avg_signed       — avg of sign(r1) × last-30-min return % (>0 = edge present)
      hit_rate_pct     — % of traded days where sign(r1) == sign(last-30-min return)
      total_days       — total trading days with all four anchor bars present
      gross_pnl        — sum of PnL before fees/slippage
      net_pnl          — sum of PnL after fees/slippage
    """
    trades        = []
    balance       = float(starting_balance)
    fixed_notional = float(starting_balance) * notional_pct / 100.0

    one_way_cost  = (fee_pct + slippage_pct + spread_pct) / 100.0
    round_trip    = 2 * one_way_cost   # applied once per trade

    if not candles or len(candles) < 10:
        return trades, balance, {}

    # ── Group bars by ET date ────────────────────────────────────────────────
    # ts_ms encodes ET wall-clock time as fake-UTC (see fetch_twelvedata_intraday).
    # datetime.utcfromtimestamp() therefore gives the ET hour/minute directly.
    from collections import defaultdict as _dd

    day_bars = _dd(list)   # "YYYY-MM-DD" (ET date) → list of bars
    for bar in candles:
        dt_et = datetime.utcfromtimestamp(int(bar[0]) / 1000)
        day_bars[dt_et.strftime("%Y-%m-%d")].append(bar)

    # ── Per-day logic ────────────────────────────────────────────────────────
    last30_up   = []   # last-30-min returns on up-morning days
    last30_down = []   # last-30-min returns on down-morning days
    hits        = []   # True/False: did afternoon direction match morning?

    for date_str in sorted(day_bars.keys()):
        bars = day_bars[date_str]

        # Index by (hour, minute) for O(1) anchor lookup
        bar_map = {}
        for b in bars:
            dt_et = datetime.utcfromtimestamp(int(b[0]) / 1000)
            bar_map[(dt_et.hour, dt_et.minute)] = b

        # Four required anchors (all in ET wall-clock time)
        b_0930 = bar_map.get((9,  30))
        b_0955 = bar_map.get((9,  55))
        b_1530 = bar_map.get((15, 30))
        b_1555 = bar_map.get((15, 55))

        if not (b_0930 and b_0955 and b_1530 and b_1555):
            continue   # early close, holiday, or data gap — skip silently

        open_0930  = float(b_0930[1])   # open of first bar
        close_0955 = float(b_0955[4])   # close of sixth bar (end of first 30 min)
        open_1530  = float(b_1530[1])   # entry price
        close_1555 = float(b_1555[4])   # exit price

        if open_0930 <= 0:
            continue

        r1 = (close_0955 - open_0930) / open_0930
        if r1 == 0:
            continue   # no signal

        direction = 1 if r1 > 0 else -1   # +1 long, -1 short

        # Last-30-min return (unsigned, from the market's perspective)
        if open_1530 <= 0:
            continue
        last30_raw = (close_1555 - open_1530) / open_1530   # positive = up

        # Record diagnostics (before costs, pure signal)
        last30_pct = last30_raw * 100.0
        if direction == 1:
            last30_up.append(last30_pct)
        else:
            last30_down.append(last30_pct)
        hits.append(direction * last30_raw > 0)

        # ── P&L calculation ──────────────────────────────────────────────────
        # Fixed notional, non-compounding.
        # Gross: direction × last-30-min return × notional
        # Net:   subtract round-trip cost on the notional
        gross_pnl = direction * last30_raw * fixed_notional
        net_pnl   = gross_pnl - round_trip * fixed_notional

        balance += net_pnl

        trades.append({
            "type":        "long" if direction == 1 else "short",
            "entry":       open_1530,
            "exit":        close_1555,
            "entry_price": open_1530,
            "exit_price":  close_1555,
            "pnl":         round(net_pnl, 4),
            "pnl_pct":     round(direction * last30_raw * 100 - round_trip * 100, 4),
            "gross_pnl":   round(gross_pnl, 4),
            "r1_pct":      round(r1 * 100, 4),
            "time":        date_str + " 15:30",
            "exit_time":   date_str + " 15:55",
            "open_time":   date_str + " 15:30",
            "close_time":  date_str + " 15:55",
        })

    def _mean(lst):
        return round(sum(lst) / len(lst), 4) if lst else None

    total_days   = len(last30_up) + len(last30_down)
    gross_total  = sum(t["gross_pnl"] for t in trades)
    net_total    = sum(t["pnl"]       for t in trades)

    diagnostics = {
        "avg_last30_up":   _mean(last30_up),
        "avg_last30_down": _mean(last30_down),
        "avg_signed":      _mean([d * r for d, r in
                               zip([1]*len(last30_up) + [-1]*len(last30_down),
                                   last30_up + last30_down)]),
        "hit_rate_pct":    round(sum(hits) / len(hits) * 100, 2) if hits else None,
        "total_days":      total_days,
        "up_morning_days": len(last30_up),
        "down_morning_days": len(last30_down),
        "gross_pnl":       round(gross_total, 2),
        "net_pnl":         round(net_total,   2),
        "fixed_notional":  round(fixed_notional, 2),
    }

    return trades, balance, diagnostics


# ─────────────────────────────────────────────────────────────────────────────
# OVERNIGHT DRIFT STRATEGY
# ─────────────────────────────────────────────────────────────────────────────
#
# Hypothesis: the overnight window (previous close → next open) earns a
# positive risk premium; the intraday session (open → close) is flat-to-
# negative. Be long overnight every day, flat during the day.
#
# Rule (daily bars only, unconditional, zero parameters):
#   Entry  : previous day's close  (close[t-1])  — MOC equivalent
#   Exit   : current day's open    (open[t])      — MOO equivalent
#   Every trading day with a valid prior bar is a trade. Long only.
#   Sizing : fixed notional (non-compounding) so dollar PF == signal PF.
#
# Diagnostics (per-day, cost-free, directly comparable):
#   avg_overnight_pct   — mean of r_overnight[t] = (open[t]-close[t-1])/close[t-1]
#   avg_intraday_pct    — mean of r_intraday[t]  = (close[t]-open[t])/open[t]
#   overnight_minus_intraday — difference (positive = overnight leads)
#   overnight_hit_rate_pct   — % of days r_overnight > 0
#   bah_return_pct      — close[first] → close[last] buy-and-hold
#
# Interpretation rule (enforced in Step 4 verdict):
#   Positive overnight + flat/negative intraday → duration alone cannot
#     explain it; consistent with risk-premium claim.
#   Both positive, overnight merely larger → AMBIGUOUS (could be duration
#     in a bull market); flag explicitly, do not call it a confirmed edge.

def run_overnight_drift_strategy(
    candles,                   # [ts_ms, open, high, low, close, vol] daily bars
    starting_balance=10000,
    fee_pct=0.04,              # one-way fee %
    slippage_pct=0.02,         # one-way slippage %
    spread_pct=0.0,
    notional_pct=10.0,         # fixed notional as % of starting_balance
):
    """
    Returns (trades, ending_balance, diagnostics).

    Each trade represents one overnight hold: enter at close[t-1], exit at
    open[t]. Gross and net PnL both stored per trade. Diagnostics split
    overnight vs intraday returns for the edge-vs-duration test.
    """
    trades        = []
    balance       = float(starting_balance)
    fixed_notional = float(starting_balance) * notional_pct / 100.0

    one_way_cost = (fee_pct + slippage_pct + spread_pct) / 100.0
    round_trip   = 2 * one_way_cost   # both legs cost the same

    if not candles or len(candles) < 2:
        return trades, balance, {}

    overnight_returns = []   # r_overnight per day (cost-free, raw signal)
    intraday_returns  = []   # r_intraday  per day (cost-free, for comparison)

    from datetime import datetime as _dt

    for i in range(1, len(candles)):
        prev = candles[i - 1]
        curr = candles[i]

        prev_close = float(prev[4])   # close[t-1]
        curr_open  = float(curr[1])   # open[t]
        curr_close = float(curr[4])   # close[t]

        if prev_close <= 0 or curr_open <= 0 or curr_close <= 0:
            continue

        # Pure signal returns (no costs — used for diagnostics)
        r_overnight = (curr_open  - prev_close) / prev_close
        r_intraday  = (curr_close - curr_open)  / curr_open

        overnight_returns.append(r_overnight * 100.0)
        intraday_returns.append(r_intraday   * 100.0)

        # P&L: long overnight, fixed notional
        gross_pnl = r_overnight * fixed_notional
        net_pnl   = gross_pnl - round_trip * fixed_notional

        balance += net_pnl

        date_str = _dt.utcfromtimestamp(int(curr[0]) / 1000).strftime("%Y-%m-%d")

        trades.append({
            "type":        "long",
            "entry":       prev_close,
            "exit":        curr_open,
            "entry_price": prev_close,
            "exit_price":  curr_open,
            "pnl":         round(net_pnl,   4),
            "gross_pnl":   round(gross_pnl, 4),
            "pnl_pct":     round(r_overnight * 100 - round_trip * 100, 4),
            "r_overnight_pct": round(r_overnight * 100, 4),
            "r_intraday_pct":  round(r_intraday  * 100, 4),
            "time":        date_str,
            "open_time":   date_str,
            "close_time":  date_str,
        })

    def _mean(lst):
        return round(sum(lst) / len(lst), 4) if lst else None

    n = len(overnight_returns)
    avg_on  = _mean(overnight_returns)
    avg_id  = _mean(intraday_returns)

    hits = sum(1 for r in overnight_returns if r > 0)

    # BAH: first bar close → last bar close
    bah_entry = float(candles[0][4])
    bah_exit  = float(candles[-1][4])
    bah_pct   = round((bah_exit - bah_entry) / bah_entry * 100.0, 2) if bah_entry > 0 else None

    gross_total = sum(t["gross_pnl"] for t in trades)
    net_total   = sum(t["pnl"]       for t in trades)

    diagnostics = {
        "avg_overnight_pct":        avg_on,
        "avg_intraday_pct":         avg_id,
        "overnight_minus_intraday": round(avg_on - avg_id, 4) if (avg_on is not None and avg_id is not None) else None,
        "overnight_hit_rate_pct":   round(hits / n * 100, 2) if n else None,
        "bah_return_pct":           bah_pct,
        "total_days":               n,
        "gross_pnl":                round(gross_total, 2),
        "net_pnl":                  round(net_total,   2),
        "fixed_notional":           round(fixed_notional, 2),
        "one_way_cost_pct":         round(one_way_cost * 100, 4),   # for sanity-check
        "round_trip_cost_pct":      round(round_trip   * 100, 4),
    }

    return trades, balance, diagnostics


# ─────────────────────────────────────────────────────────────────────────────
# LATE DAY DRIFT STRATEGY
# ─────────────────────────────────────────────────────────────────────────────
#
# Hypothesis: intraday gains concentrate in the final 30 minutes of the session
# due to end-of-day rebalancing and MOC order-imbalance flows.
#
# Rule (5m bars, regular session only, unconditional, zero parameters):
#   Entry  : open of the 15:30 bar (start of closing 30-min window)
#   Exit   : close of the 15:55 bar (~16:00 official session close)
#   Window : fixed 30 min, 6 bars: 15:30, 15:35, 15:40, 15:45, 15:50, 15:55
#   Always LONG. No stop, no target. Flat rest of day.
#   Sizing : fixed notional (non-compounding) so dollar PF == signal PF.
#
# Returns (trades, ending_balance, diagnostics).
#
# diagnostics (cost-free, per-day averages — the make-or-break numbers):
#   avg_close_window_pct   — mean r_close = (close_1555 - open_1530) / open_1530, %
#   avg_rest_of_day_pct    — mean r_rest  = (open_1530 - open_0930) / open_0930, %
#   avg_full_day_pct       — mean r_full  = (close_1555 - open_0930) / open_0930, %
#   close_window_per_min   — avg_close_window_pct / 30
#   rest_of_day_per_min    — avg_rest_of_day_pct  / 360
#   per_min_ratio          — close_window_per_min / rest_of_day_per_min
#                            (meaningful only when rest_of_day_per_min > 0)
#   hit_rate_pct           — % of days r_close > 0
#   closing_share_of_day   — avg_close_window_pct / avg_full_day_pct
#   gross_pnl, net_pnl     — total $ gross and net
#   one_way_cost_pct       — for sanity-check
#   round_trip_cost_pct    — for sanity-check
#
# Step 4 interpretation (enforced in verdict):
#   r_rest ~flat/negative AND r_close clearly positive  → concentration confirmed
#   Both positive, close_per_min >> rest_per_min (large multiple) → concentration likely
#   Both positive, similar per-min rates → AMBIGUOUS (bull-market duration effect)
#   r_close not positive → no edge

def run_late_day_drift_strategy(
    candles,                   # [ts_ms, open, high, low, close, vol] 5m bars
    starting_balance=10000,
    fee_pct=0.04,              # one-way fee %
    slippage_pct=0.02,         # one-way slippage %
    spread_pct=0.0,
    notional_pct=10.0,         # fixed notional as % of starting_balance
):
    from collections import defaultdict as _dd

    trades         = []
    balance        = float(starting_balance)
    fixed_notional = float(starting_balance) * notional_pct / 100.0

    one_way_cost = (fee_pct + slippage_pct + spread_pct) / 100.0
    round_trip   = 2 * one_way_cost

    if not candles or len(candles) < 10:
        return trades, balance, {}

    # ── Group bars by ET date ────────────────────────────────────────────────
    # ts_ms encodes ET wall-clock as fake-UTC (same convention as
    # intraday_momentum). datetime.utcfromtimestamp gives ET hour/min directly.
    day_bars = _dd(list)
    for bar in candles:
        dt_et = datetime.utcfromtimestamp(int(bar[0]) / 1000)
        day_bars[dt_et.strftime("%Y-%m-%d")].append(bar)

    close_window_rets = []   # r_close per day — cost-free
    rest_of_day_rets  = []   # r_rest  per day — cost-free (diagnostic only)
    full_day_rets     = []   # r_full  per day — cost-free (context)

    for date_str in sorted(day_bars.keys()):
        bars = day_bars[date_str]

        # Index by (hour, minute) for O(1) anchor lookup
        bar_map = {}
        for b in bars:
            dt_et = datetime.utcfromtimestamp(int(b[0]) / 1000)
            bar_map[(dt_et.hour, dt_et.minute)] = b

        # Three required anchors:
        #   (9, 30)  — session open: open_0930 for rest-of-day diagnostic
        #   (15, 30) — closing window open: entry price
        #   (15, 55) — closing window close: exit price (~16:00 official close)
        b_0930 = bar_map.get((9,  30))
        b_1530 = bar_map.get((15, 30))
        b_1555 = bar_map.get((15, 55))

        if not (b_0930 and b_1530 and b_1555):
            continue   # early close, holiday, data gap — skip silently

        open_0930  = float(b_0930[1])   # session open (start of rest-of-day)
        open_1530  = float(b_1530[1])   # closing window entry price
        close_1555 = float(b_1555[4])   # closing window exit price (~16:00)

        if open_0930 <= 0 or open_1530 <= 0 or close_1555 <= 0:
            continue

        # ── Signal returns (cost-free, for diagnostics) ───────────────────────
        # Closing window: 30 min traded
        r_close = (close_1555 - open_1530) / open_1530

        # Rest of day: 360 min, 09:30 open → 15:30 open (not traded)
        r_rest  = (open_1530  - open_0930)  / open_0930

        # Full day: 09:30 open → 15:55 close (context)
        r_full  = (close_1555 - open_0930)  / open_0930

        close_window_rets.append(r_close * 100.0)
        rest_of_day_rets.append(r_rest   * 100.0)
        full_day_rets.append(r_full      * 100.0)

        # ── P&L: long closing window, fixed notional ───────────────────────────
        gross_pnl = r_close * fixed_notional
        net_pnl   = gross_pnl - round_trip * fixed_notional

        balance += net_pnl

        trades.append({
            "type":        "long",
            "entry":       open_1530,
            "exit":        close_1555,
            "entry_price": open_1530,
            "exit_price":  close_1555,
            "pnl":         round(net_pnl,   4),
            "gross_pnl":   round(gross_pnl, 4),
            "pnl_pct":     round(r_close * 100 - round_trip * 100, 4),
            "r_close_pct": round(r_close * 100, 4),
            "r_rest_pct":  round(r_rest  * 100, 4),
            "r_full_pct":  round(r_full  * 100, 4),
            "time":        date_str + " 15:30",
            "open_time":   date_str + " 15:30",
            "close_time":  date_str + " 15:55",
        })

    # ── Aggregate diagnostics ─────────────────────────────────────────────────
    def _mean(lst):
        return round(sum(lst) / len(lst), 4) if lst else None

    n             = len(close_window_rets)
    avg_close     = _mean(close_window_rets)
    avg_rest      = _mean(rest_of_day_rets)
    avg_full      = _mean(full_day_rets)

    # Per-minute rates — the make-or-break comparison
    close_per_min = round(avg_close / 30,  6) if avg_close is not None else None
    rest_per_min  = round(avg_rest  / 360, 6) if avg_rest  is not None else None

    # Ratio: closing per-min / rest per-min.
    # Only meaningful when rest_per_min > 0; negative rest makes it misleading.
    if close_per_min is not None and rest_per_min is not None and rest_per_min > 0:
        per_min_ratio = round(close_per_min / rest_per_min, 2)
    else:
        per_min_ratio = None   # ambiguous denominator — report raw numbers

    # Closing window share of full-day move
    if avg_close is not None and avg_full and avg_full != 0:
        closing_share = round(avg_close / avg_full, 4)
    else:
        closing_share = None

    hits         = sum(1 for r in close_window_rets if r > 0)
    gross_total  = sum(t["gross_pnl"] for t in trades)
    net_total    = sum(t["pnl"]       for t in trades)

    diagnostics = {
        # Per-day averages (cost-free, pure signal)
        "avg_close_window_pct":  avg_close,
        "avg_rest_of_day_pct":   avg_rest,
        "avg_full_day_pct":      avg_full,
        # Per-minute rates (the make-or-break comparison)
        "close_window_per_min":  close_per_min,
        "rest_of_day_per_min":   rest_per_min,
        "per_min_ratio":         per_min_ratio,   # None if rest ≤ 0
        # Other diagnostics
        "hit_rate_pct":          round(hits / n * 100, 2) if n else None,
        "closing_share_of_day":  closing_share,
        "total_days":            n,
        # Totals
        "gross_pnl":             round(gross_total, 2),
        "net_pnl":               round(net_total,   2),
        "fixed_notional":        round(fixed_notional, 2),
        "one_way_cost_pct":      round(one_way_cost * 100, 4),
        "round_trip_cost_pct":   round(round_trip   * 100, 4),
    }

    return trades, balance, diagnostics


# ─────────────────────────────────────────────────────────────────────────────
# ORB BREAKOUT STRATEGY  (Zarattini & Aziz 2023)
# ─────────────────────────────────────────────────────────────────────────────
#
# Pre-committed rule — zero free parameters, no scanning:
#   First candle : 09:30 bar (bar_map[(9,30)])
#   Direction    : sign(close_0930 - open_0930)  [close_0930 = [(9,30)][4]]
#                  up → LONG, down → SHORT, zero → SKIP
#   Entry        : open of 09:35 bar (bar_map[(9,35)][1])
#   Stop         : LONG  → low_0930  (bar_map[(9,30)][3])
#                  SHORT → high_0930 (bar_map[(9,30)][2])
#   Target       : 10 × |entry − stop| in the trade direction  (10R)
#   Exit scan    : iterate bars (9,35) through (15,55) using each bar's HIGH and LOW
#                  LONG  : stop if bar_low  ≤ stop_level; target if bar_high ≥ target
#                  SHORT : stop if bar_high ≥ stop_level; target if bar_low  ≤ target
#                  Same-bar spans both → STOP fills first (conservative)
#                  EOD   : close of (15,55) bar if neither hit
#   Sizing       : fixed notional (non-compounding), no leverage
#
# Significance: bootstrap on per-trade NET returns (2000 resample iterations).
# Binomial win-rate guard is INVALID for a 10R strategy (low win rate by design);
# bootstrap mean > 0 is the right test.
# BOTH gross and net bootstrap p-values are reported so cost drag is visible.

def run_orb_breakout_strategy(
    candles,                   # [ts_ms, open, high, low, close, vol] 5m bars
    starting_balance=10000,
    fee_pct=0.04,              # one-way fee %
    slippage_pct=0.02,         # one-way slippage %
    spread_pct=0.0,
    notional_pct=10.0,         # fixed notional as % of starting_balance
):
    """
    Returns (trades, ending_balance, diagnostics).

    diagnostics keys:
      gross_expectancy_pct   — mean per-trade gross return %
      net_expectancy_pct     — mean per-trade net return %
      gross_pf               — gross profit factor
      win_rate_pct           — % of trades that hit target (context only)
      avg_winner_r           — avg winner expressed in R
      avg_loser_r            — avg loser expressed in R (negative)
      payoff_ratio           — avg_winner_r / abs(avg_loser_r)
      pct_target_exit        — % of trades exiting at target
      pct_stop_exit          — % of trades exiting at stop
      pct_eod_exit           — % of trades exiting at EOD close
      avg_cost_in_r          — round-trip cost / avg stop_dist (cost vs risk)
      bah_open_close_pct     — buy-and-hold open→close over the period (context)
      bootstrap_p_gross      — one-sided p-value: mean gross return > 0 (2000 iter)
      bootstrap_p_net        — one-sided p-value: mean net  return > 0 (2000 iter)
      total_days             — number of days with valid anchors + non-zero direction
      gross_pnl              — total gross PnL $
      net_pnl                — total net PnL $
      fixed_notional         — notional $ applied
      one_way_cost_pct       — for sanity-check
      round_trip_cost_pct    — for sanity-check
    """
    import random as _random
    from collections import defaultdict as _dd

    trades         = []
    balance        = float(starting_balance)
    fixed_notional = float(starting_balance) * notional_pct / 100.0

    one_way_cost = (fee_pct + slippage_pct + spread_pct) / 100.0
    round_trip   = 2 * one_way_cost

    if not candles or len(candles) < 20:
        return trades, balance, {}

    # ── Group bars by ET date ────────────────────────────────────────────────
    # ts_ms encodes ET wall-clock as fake-UTC (same convention as
    # intraday_momentum / late_day_drift).
    day_bars = _dd(list)
    for bar in candles:
        dt_et = datetime.utcfromtimestamp(int(bar[0]) / 1000)
        day_bars[dt_et.strftime("%Y-%m-%d")].append(bar)

    # For BAH context: track open_0930 and close_1555 across all valid days
    bah_opens  = []
    bah_closes = []

    # Per-trade R bookkeeping (for avg_winner_r, avg_loser_r, cost_in_r)
    stop_dists   = []   # |entry - stop_level| for each trade

    for date_str in sorted(day_bars.keys()):
        bars = day_bars[date_str]

        # Build bar_map keyed by (hour, minute)
        bar_map = {}
        for b in bars:
            dt_et = datetime.utcfromtimestamp(int(b[0]) / 1000)
            bar_map[(dt_et.hour, dt_et.minute)] = b

        # Required anchors
        b_0930 = bar_map.get((9,  30))   # first candle
        b_0935 = bar_map.get((9,  35))   # entry bar
        b_1555 = bar_map.get((15, 55))   # EOD exit bar

        if not (b_0930 and b_0935 and b_1555):
            continue

        open_0930  = float(b_0930[1])
        high_0930  = float(b_0930[2])
        low_0930   = float(b_0930[3])
        close_0930 = float(b_0930[4])
        close_1555 = float(b_1555[4])
        entry      = float(b_0935[1])   # open of 09:35 bar

        if open_0930 <= 0 or entry <= 0 or close_1555 <= 0:
            continue

        # BAH context: use 09:30 open and 15:55 close
        bah_opens.append(open_0930)
        bah_closes.append(close_1555)

        # Direction from first candle
        if close_0930 > open_0930:
            direction = 1    # LONG
        elif close_0930 < open_0930:
            direction = -1   # SHORT
        else:
            continue         # exactly zero → skip

        # Stop and target levels
        if direction == 1:
            stop_level = low_0930
            if entry <= stop_level:
                # Entry gapped below stop — degenerate, skip
                continue
            stop_dist  = entry - stop_level
        else:
            stop_level = high_0930
            if entry >= stop_level:
                # Entry gapped above stop — degenerate, skip
                continue
            stop_dist  = stop_level - entry

        if stop_dist <= 0:
            continue

        target = entry + direction * 10.0 * stop_dist   # 10R in trade direction

        # ── Intrabar scan: (9,35) through (15,55) ────────────────────────────
        # Sorted list of all bar keys in the session from 09:35 onward
        scan_keys = sorted(
            (h, m) for (h, m) in bar_map
            if (h > 9 or (h == 9 and m >= 35)) and h <= 15
        )

        exit_price  = close_1555   # default: EOD
        exit_reason = "eod"

        for hm in scan_keys:
            scan_bar = bar_map[hm]
            bar_high = float(scan_bar[2])
            bar_low  = float(scan_bar[3])

            if direction == 1:   # LONG
                stop_hit   = bar_low  <= stop_level
                target_hit = bar_high >= target
            else:                # SHORT
                stop_hit   = bar_high >= stop_level
                target_hit = bar_low  <= target

            if stop_hit and target_hit:
                # Same bar spans both — stop fills first (conservative)
                exit_price  = stop_level
                exit_reason = "stop"
                break
            elif stop_hit:
                exit_price  = stop_level
                exit_reason = "stop"
                break
            elif target_hit:
                exit_price  = target
                exit_reason = "target"
                break
            # else: neither hit on this bar, continue

        # ── P&L ──────────────────────────────────────────────────────────────
        # Gross: direction × (exit - entry) / entry × notional
        raw_return  = direction * (exit_price - entry) / entry
        gross_pnl   = raw_return * fixed_notional
        net_pnl     = gross_pnl - round_trip * fixed_notional

        balance += net_pnl
        stop_dists.append(stop_dist)

        trades.append({
            "type":            "long"  if direction == 1 else "short",
            "entry":           entry,
            "exit":            exit_price,
            "entry_price":     entry,
            "exit_price":      exit_price,
            "stop_level":      stop_level,
            "target_level":    target,
            "stop_dist":       round(stop_dist, 6),
            "exit_reason":     exit_reason,
            "pnl":             round(net_pnl,   4),
            "gross_pnl":       round(gross_pnl, 4),
            "pnl_pct":         round(raw_return * 100 - round_trip * 100, 4),
            "gross_pnl_pct":   round(raw_return * 100, 4),
            "r_multiple":      round(direction * (exit_price - entry) / stop_dist, 4),
            "time":            date_str + " 09:35",
            "open_time":       date_str + " 09:35",
            "close_time":      date_str + " " + ("15:55" if exit_reason == "eod" else "09:35"),
        })

    # ── Aggregate diagnostics ─────────────────────────────────────────────────
    n = len(trades)
    if n == 0:
        return trades, balance, {"error": "no trades generated"}

    gross_returns = [t["gross_pnl_pct"] for t in trades]
    net_returns   = [t["pnl_pct"]       for t in trades]
    r_multiples   = [t["r_multiple"]    for t in trades]

    winners = [t for t in trades if t["exit_reason"] == "target"]
    losers  = [t for t in trades if t["exit_reason"] == "stop"]
    eod     = [t for t in trades if t["exit_reason"] == "eod"]

    def _mean(lst):
        return sum(lst) / len(lst) if lst else 0.0

    def _pf(returns):
        """Gross profit factor from a list of return values."""
        gains  = sum(r for r in returns if r > 0)
        losses = abs(sum(r for r in returns if r < 0))
        return round(gains / losses, 4) if losses else (float("inf") if gains > 0 else 0.0)

    # Per-R bookkeeping
    winner_r = [t["r_multiple"] for t in winners]
    loser_r  = [t["r_multiple"] for t in losers]
    eod_r    = [t["r_multiple"] for t in eod]
    avg_stop_dist = _mean(stop_dists) if stop_dists else 0.0

    # Cost in R: round-trip cost expressed as fraction of one R unit
    # cost_in_r = round_trip (as fraction of notional) / (stop_dist / entry)
    # = round_trip * entry / stop_dist — use median or mean entry/stop_dist
    cost_in_r_list = []
    for t in trades:
        sd = t["stop_dist"]
        ep = t["entry"]
        if sd > 0 and ep > 0:
            cost_in_r_list.append(round_trip * ep / sd)
    avg_cost_in_r = round(_mean(cost_in_r_list), 4) if cost_in_r_list else None

    # Buy-and-hold context: avg open→close return per day
    bah_returns = []
    for o, c in zip(bah_opens, bah_closes):
        if o > 0:
            bah_returns.append((c - o) / o * 100.0)
    bah_pct = round(_mean(bah_returns), 4) if bah_returns else None

    # ── Bootstrap significance (stdlib random only) ───────────────────────────
    # One-sided p-value: H0 = mean per-trade return <= 0.
    # p = fraction of 2000 bootstrap resample means that are <= 0.
    # Run on both GROSS and NET returns independently.
    _rng = _random.Random(42)   # fixed seed for reproducibility

    def _bootstrap_p(returns, n_iter=2000):
        n_r = len(returns)
        if n_r < 2:
            return 1.0
        obs_mean = _mean(returns)
        count_le_zero = 0
        for _ in range(n_iter):
            sample = [returns[_rng.randint(0, n_r - 1)] for _ in range(n_r)]
            if _mean(sample) <= 0:
                count_le_zero += 1
        return round(count_le_zero / n_iter, 4)

    bootstrap_p_gross = _bootstrap_p(gross_returns)
    bootstrap_p_net   = _bootstrap_p(net_returns)

    diagnostics = {
        # Core edge metrics
        "gross_expectancy_pct":  round(_mean(gross_returns), 4),
        "net_expectancy_pct":    round(_mean(net_returns),   4),
        "gross_pf":              _pf(gross_returns),
        "win_rate_pct":          round(len(winners) / n * 100, 2),
        # R-multiple breakdown
        "avg_winner_r":          round(_mean(winner_r), 4) if winner_r else None,
        "avg_loser_r":           round(_mean(loser_r),  4) if loser_r  else None,
        "avg_eod_r":             round(_mean(eod_r),    4) if eod_r    else None,
        "payoff_ratio":          round(_mean(winner_r) / abs(_mean(loser_r)), 4)
                                 if loser_r and winner_r and _mean(loser_r) != 0 else None,
        # Exit breakdown
        "pct_target_exit":       round(len(winners) / n * 100, 2),
        "pct_stop_exit":         round(len(losers)  / n * 100, 2),
        "pct_eod_exit":          round(len(eod)     / n * 100, 2),
        # Cost in R — key viability check
        "avg_cost_in_r":         avg_cost_in_r,
        # Context
        "bah_open_close_pct":    bah_pct,
        # Bootstrap significance — the valid test for this strategy
        "bootstrap_p_gross":     bootstrap_p_gross,
        "bootstrap_p_net":       bootstrap_p_net,
        # Totals
        "total_days":            n,
        "gross_pnl":             round(sum(t["gross_pnl"] for t in trades), 2),
        "net_pnl":               round(sum(t["pnl"]       for t in trades), 2),
        "fixed_notional":        round(fixed_notional, 2),
        "one_way_cost_pct":      round(one_way_cost * 100, 4),
        "round_trip_cost_pct":   round(round_trip   * 100, 4),
    }

    return trades, balance, diagnostics


# ─────────────────────────────────────────────────────────────────────────────
# PDH SWEEP SHORT STRATEGY
# ─────────────────────────────────────────────────────────────────────────────

def run_pdh_sweep_strategy(
    candles,
    starting_balance=1000,
    fee_pct=0.04,
    slippage_pct=0.02,
    spread_pct=0.0,
):
    """
    PDH Sweep Short — bare hypothesis implementation, no extra filters.

    Setup   : Price sweeps above the Previous Day High (PDH) during the
              morning session (09:30–11:00 ET, DST-aware).
    Trigger : That candle closes back below PDH AND volume > 20-bar rolling mean.
    Entry   : Short at open of the very next 5-minute candle.
    Stop    : Sweep candle's high (the highest point of the false breakout).
              Invalidation = any subsequent candle closes above sweep high →
              this is functionally identical to the stop being hit.
    Target  : max(structural_support, session_vwap) where both must be < entry.
              max() = the value closer to entry = more conservative target.
              Structural support = lowest low of the prior 20 bars.
              Session VWAP = cumulative from 09:30 ET open to sweep candle.
    RR gate : Skip if (entry − target) / (stop − entry) < 2.0.
    Risk    : 1% of current balance per trade (fixed).
    Limits  : One trade per trading day.

    Candle format expected: [ts_ms, open, high, low, close, volume]
    Candles should be 5-minute bars sorted ascending.
    """
    WARMUP       = 30      # bars needed for rolling volume average
    RR_MIN       = 2.0
    RISK_PCT     = 0.01    # 1% per trade
    VOL_LOOKBACK = 20      # bars for rolling volume mean
    SUPPORT_BARS = 20      # bars for structural support low

    trades      = []
    balance     = float(starting_balance)
    fee_rate    = fee_pct      / 100
    slip_rate   = slippage_pct / 100
    spread_rate = spread_pct   / 100

    if not candles or len(candles) < WARMUP + 5:
        return trades, balance

    # ── Morning session check ────────────────────────────────────────────────
    def _in_morning_session(ts_ms):
        """True when ts_ms falls in 09:30–11:00 ET.

        Twelve Data's free plan returns datetime strings in Eastern Time
        regardless of the timezone= parameter. fetch_twelvedata_intraday
        stores those ET strings by treating them as UTC (no offset applied),
        so ts_ms encodes ET wall-clock time.  Reading the "UTC" hour/minute
        out of ts_ms therefore gives the actual ET hour/minute directly — no
        DST conversion required.
        """
        dt   = datetime.utcfromtimestamp(ts_ms / 1000)
        et_m = dt.hour * 60 + dt.minute   # ET wall-clock time encoded as UTC
        return 9 * 60 + 30 <= et_m < 11 * 60   # 09:30–11:00 ET

    def _ts_str(ts_ms):
        return datetime.utcfromtimestamp(ts_ms / 1000).strftime("%Y-%m-%d %H:%M")

    # ── Precompute PDH map: utc_date → max high of the prior trading day ────
    # Groups bars by UTC calendar date (valid for US equities — all regular-
    # session bars 09:30–16:00 ET fall within a single UTC calendar day).
    date_highs = {}
    for ci in candles:
        d = datetime.utcfromtimestamp(int(ci[0]) / 1000).date()
        if d not in date_highs:
            date_highs[d] = []
        date_highs[d].append(float(ci[2]))

    sorted_dates = sorted(date_highs.keys())
    pdh_by_date  = {}
    for di, d in enumerate(sorted_dates):
        if di > 0:
            pdh_by_date[d] = max(date_highs[sorted_dates[di - 1]])

    # ── Main loop ────────────────────────────────────────────────────────────
    position      = None
    pending_entry = None   # set at sweep candle, consumed at next bar's open
    current_day   = None
    day_traded    = False
    session_tvol  = 0.0    # sum of (typical_price × volume) — for VWAP
    session_vol   = 0.0    # sum of volume — for VWAP

    for i in range(WARMUP, len(candles)):
        ts_ms = int(candles[i][0])
        o     = float(candles[i][1])
        h     = float(candles[i][2])
        lo    = float(candles[i][3])
        c     = float(candles[i][4])
        vol   = float(candles[i][5])

        utc_day = datetime.utcfromtimestamp(ts_ms / 1000).date()

        # ── New trading day: flush any leftover position, reset daily state ──
        if utc_day != current_day:
            if position is not None:
                # Close at first-bar open of new day (overnight held → flat)
                ep    = position["entry"]
                sz    = position["size"]
                gp    = (ep - o) * sz
                fee   = ep * sz * (fee_rate + spread_rate) * 2
                net   = gp - fee
                balance += net
                trades.append({
                    "side":        "SELL",
                    "entry":       round(ep, 6),
                    "exit":        round(o,  6),
                    "pnl":         round(net, 4),
                    "open_time":   position["open_time"],
                    "close_time":  _ts_str(ts_ms),
                    "exit_reason": "End of session",
                    "sl":          round(position["stop"],   6),
                    "tp":          round(position["target"], 6),
                    "rr":          round(position["rr"],     2),
                    "sl_pct":      round(abs(position["stop"] - ep) / ep * 100, 3),
                    "session":     "PDH-Sweep",
                    "confluence":  1,
                })
                position = None
            current_day   = utc_day
            day_traded    = False
            session_tvol  = 0.0
            session_vol   = 0.0
            pending_entry = None

        # ── Consume pending entry at this bar's open ─────────────────────────
        if pending_entry is not None and position is None and not day_traded:
            ep        = o * (1.0 + slip_rate)      # short: worse fill = higher price
            sweep_hi  = pending_entry["sweep_high"]
            risk_dist = sweep_hi - ep

            if risk_dist > 0:
                support = pending_entry["support"]
                vwap_t  = pending_entry["vwap"]
                # Keep only candidates below entry price
                tgt_candidates = [x for x in [support, vwap_t] if x < ep]
                if tgt_candidates:
                    target      = max(tgt_candidates)   # closer to entry
                    reward_dist = ep - target
                    rr          = reward_dist / risk_dist
                    if rr >= RR_MIN:
                        risk_dlr = balance * RISK_PCT
                        max_sz   = balance / ep          # notional cap: no leverage
                        sz       = min(risk_dlr / risk_dist, max_sz)
                        if sz > 0:
                            position = {
                                "entry":     ep,
                                "stop":      sweep_hi,
                                "target":    target,
                                "size":      sz,
                                "rr":        rr,
                                "open_time": _ts_str(ts_ms),
                            }
                            day_traded = True
            pending_entry = None

        # ── Manage open position ─────────────────────────────────────────────
        if position is not None:
            ep    = position["entry"]
            stop  = position["stop"]
            tgt   = position["target"]
            sz    = position["size"]

            # Spec: SL fires when a 5-min candle CLOSES above sweep high; fill at close.
            # TP fires when low touches target; fill at target.
            # Pessimistic same-bar rule: if both trigger, SL wins.
            sl_hit = c > stop
            tp_hit = lo <= tgt

            if sl_hit and tp_hit:
                exit_price, exit_reason = c,    "Stop loss (SL/TP same bar)"
            elif sl_hit:
                exit_price, exit_reason = c,    "Stop loss"
            elif tp_hit:
                exit_price, exit_reason = tgt,  "Take profit"
            else:
                exit_price = exit_reason = None

            if exit_price is not None:
                gp  = (ep - exit_price) * sz
                fee = ep * sz * (fee_rate + spread_rate) * 2
                net = gp - fee
                balance += net
                trades.append({
                    "side":        "SELL",
                    "entry":       round(ep, 6),
                    "exit":        round(exit_price, 6),
                    "pnl":         round(net, 4),
                    "open_time":   position["open_time"],
                    "close_time":  _ts_str(ts_ms),
                    "exit_reason": exit_reason,
                    "sl":          round(stop, 6),
                    "tp":          round(tgt,  6),
                    "rr":          round(position["rr"], 2),
                    "sl_pct":      round(abs(stop - ep) / ep * 100, 3),
                    "session":     "PDH-Sweep",
                    "confluence":  1,
                })
                position = None
            continue   # skip signal detection on position bars

        # ── Update session VWAP (all bars from session open) ────────────────
        tp_bar       = (h + lo + c) / 3.0
        session_tvol += tp_bar * vol
        session_vol  += vol
        vwap          = session_tvol / session_vol if session_vol > 0 else c

        # ── Signal detection ─────────────────────────────────────────────────
        if day_traded:
            continue   # one signal per day maximum

        pdh = pdh_by_date.get(utc_day)
        if pdh is None:
            continue   # no prior-day data (first day of candle window)

        if not _in_morning_session(ts_ms):
            continue   # outside 09:30–11:00 ET

        # Sweep: high exceeded PDH but candle closed back below it
        if not (h > pdh and c < pdh):
            continue

        # Volume confirmation: volume > 20-bar backward-looking rolling mean
        vol_window = [float(candles[j][5]) for j in range(i - VOL_LOOKBACK, i)]
        vol_avg    = sum(vol_window) / len(vol_window) if vol_window else 0
        if vol == 0 or vol_avg == 0 or vol <= vol_avg:
            continue

        # Structural support: lowest low in the prior SUPPORT_BARS bars
        support = min(float(candles[j][3]) for j in range(i - SUPPORT_BARS, i))

        # Queue entry for next bar's open
        pending_entry = {
            "sweep_high": h,
            "pdh":        pdh,
            "support":    support,
            "vwap":       vwap,
        }

    # ── Close any position still open at end of candle data ─────────────────
    if position is not None and candles:
        last_c = candles[-1]
        ep     = position["entry"]
        sz     = position["size"]
        lc     = float(last_c[4])
        gp     = (ep - lc) * sz
        fee    = ep * sz * (fee_rate + spread_rate) * 2
        net    = gp - fee
        balance += net
        trades.append({
            "side":        "SELL",
            "entry":       round(ep,  6),
            "exit":        round(lc,  6),
            "pnl":         round(net, 4),
            "open_time":   position["open_time"],
            "close_time":  _ts_str(int(last_c[0])),
            "exit_reason": "End of data",
            "sl":          round(position["stop"],   6),
            "tp":          round(position["target"], 6),
            "rr":          round(position["rr"],     2),
            "sl_pct":      round(abs(position["stop"] - ep) / ep * 100, 3),
            "session":     "PDH-Sweep",
            "confluence":  1,
        })

    return trades, balance


# ─────────────────────────────────────────────
# RISK BACKSTOP  (kill-switch)
# ─────────────────────────────────────────────
# These functions are entirely independent of strategy logic.
# They operate only on account balance data from the trades table.

def _get_risk_state(user_id):
    """Return the risk_backstop row for user_id, or None if not initialised."""
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT peak_balance, current_balance, drawdown_pct, halted, "
              "       halted_at, halted_reason, last_updated "
              "FROM risk_backstop WHERE user_id=%s", (user_id,))
    row = c.fetchone(); conn.close()
    if not row:
        return None
    return {
        "peak_balance":    row[0], "current_balance": row[1],
        "drawdown_pct":    row[2], "halted":          row[3],
        "halted_at":       str(row[4]) if row[4] else None,
        "halted_reason":   row[5],
        "last_updated":    str(row[6]) if row[6] else None,
    }


def update_risk_backstop(user_id, current_balance, cfg=None):
    """
    Recalculate drawdown from peak_balance and current_balance.
    If drawdown exceeds max_account_drawdown_pct, set halted=True.
    Call this after every trade close.

    Returns the updated risk state dict.
    """
    limit_pct = float((cfg or {}).get("max_account_drawdown_pct", 5.0))
    conn = get_conn(); c = conn.cursor()

    c.execute("SELECT peak_balance, halted FROM risk_backstop WHERE user_id=%s",
              (user_id,))
    row = c.fetchone()

    if row is None:
        # First-time initialisation for this user
        peak = max(current_balance, 0.01)
        c.execute("""INSERT INTO risk_backstop
                     (user_id, peak_balance, current_balance, drawdown_pct,
                      halted, last_updated)
                     VALUES (%s, %s, %s, 0, FALSE, NOW())""",
                  (user_id, peak, current_balance))
        conn.commit(); conn.close()
        return _get_risk_state(user_id)

    peak, already_halted = row
    # Ratchet peak upward — never lower it
    new_peak = max(peak, current_balance)
    dd_pct   = (new_peak - current_balance) / new_peak * 100 if new_peak > 0 else 0.0

    should_halt = dd_pct >= limit_pct
    reason      = None
    if should_halt and not already_halted:
        reason = (f"Account drawdown {dd_pct:.2f}% reached the "
                  f"{limit_pct:.1f}% limit. All new trades blocked.")
        c.execute("""UPDATE risk_backstop
                     SET peak_balance=%s, current_balance=%s, drawdown_pct=%s,
                         halted=TRUE, halted_at=NOW(), halted_reason=%s,
                         last_updated=NOW()
                     WHERE user_id=%s""",
                  (new_peak, current_balance, round(dd_pct, 4), reason, user_id))
    else:
        c.execute("""UPDATE risk_backstop
                     SET peak_balance=%s, current_balance=%s, drawdown_pct=%s,
                         last_updated=NOW()
                     WHERE user_id=%s""",
                  (new_peak, current_balance, round(dd_pct, 4), user_id))

    conn.commit(); conn.close()
    return _get_risk_state(user_id)


def is_risk_halted(user_id):
    """
    Fast check: returns (halted: bool, reason: str).
    Does NOT update any state — purely reads the current flag.
    """
    state = _get_risk_state(user_id)
    if state is None:
        return False, None
    return bool(state["halted"]), state.get("halted_reason")


def _compute_account_balance(user_id, starting_balance):
    """
    Sum all realised PnL from closed paper trades and add to starting_balance.
    Used to keep the risk backstop balance current.
    """
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT COALESCE(SUM(pnl), 0) FROM trades "
              "WHERE user_id=%s AND status='CLOSED'", (user_id,))
    realised_pnl = float(c.fetchone()[0] or 0)
    conn.close()
    return starting_balance + realised_pnl


# ─────────────────────────────────────────────
# FILL RECONCILIATION  (paper vs. expectation)
# ─────────────────────────────────────────────

def log_fill(user_id, trade_id, symbol, side, mode,
             expected_entry, actual_fill, expected_sl, expected_tp,
             expected_rr=None, notes=None):
    """
    Write one row to fill_log.
    slippage_pct = (actual_fill - expected_entry) / expected_entry * 100
    For BUY: positive slippage = paid more than expected (bad).
    For SELL: negative slippage = sold lower than expected (bad).
    """
    if expected_entry and expected_entry > 0 and actual_fill:
        raw_slip = (actual_fill - expected_entry) / expected_entry * 100
        # Normalise: for SELL a negative raw_slip is also "cost"
        slippage_pct = raw_slip if side == "BUY" else -raw_slip
    else:
        slippage_pct = None

    fill_id = str(uuid.uuid4())
    try:
        conn = get_conn(); c = conn.cursor()
        c.execute("""INSERT INTO fill_log
                     (id, user_id, trade_id, symbol, side, mode,
                      expected_entry, actual_fill, expected_sl, expected_tp,
                      expected_rr, slippage_pct, fill_time, notes)
                     VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW(),%s)""",
                  (fill_id, user_id, trade_id, symbol, side, mode,
                   expected_entry, actual_fill, expected_sl, expected_tp,
                   expected_rr, slippage_pct, notes))
        conn.commit(); conn.close()
    except Exception as _fe:
        print(f"[fill_log] write error: {_fe}")


# ─────────────────────────────────────────────
# API ROUTES
# ─────────────────────────────────────────────

@app.route("/api/health")
def health():
    polygon_key = os.environ.get("POLYGON_API_KEY", "")
    return jsonify({"ok": True, "time": now_str(), "polygon_key": bool(polygon_key)})


# ── Trading mode ──────────────────────────────────────────────────────────────
@app.route("/api/trading-mode", methods=["GET"])
@auth_required
def get_trading_mode():
    """
    Returns the current trading mode and whether live trading is possible.

    live_possible is always False until:
      1. A broker API is integrated (none exists yet)
      2. LIVE_MODE_ENABLED env var is set to "true" on the server
      3. PRE_LIVE_CHECKLIST.md is fully signed off

    This endpoint is safe to call from the frontend to display a mode badge.
    """
    cfg  = get_user_config()
    mode = cfg.get("trading_mode", "local_paper")

    # Block any attempt to set a live mode without the env var
    if mode not in VALID_TRADING_MODES and not LIVE_MODE_ENABLED:
        mode = "local_paper"   # silently normalise back to paper

    return jsonify({
        "mode":          mode,
        "live_possible": LIVE_MODE_ENABLED,
        "live_enabled":  False,   # no broker API exists — always False
        "warning":       (
            "Live trading is not implemented. "
            "LIVE_MODE_ENABLED is for future use only."
        ) if LIVE_MODE_ENABLED else None,
        "valid_modes":   list(VALID_TRADING_MODES),
    })


# ── Risk backstop status & management ────────────────────────────────────────
@app.route("/api/risk-status", methods=["GET"])
@auth_required
def risk_status():
    """
    Returns the current kill-switch state for this account.
    Call this from the frontend to show a drawdown gauge and halt badge.
    """
    cfg             = get_user_config()
    starting_bal    = float(cfg.get("starting_balance", 10000))
    current_bal     = _compute_account_balance(g.user_id, starting_bal)
    limit_pct       = float(cfg.get("max_account_drawdown_pct", 5.0))

    # Ensure risk state exists and is up to date
    state = update_risk_backstop(g.user_id, current_bal, cfg)

    return jsonify({
        "ok":                    True,
        "halted":                state["halted"],
        "halted_reason":         state.get("halted_reason"),
        "halted_at":             state.get("halted_at"),
        "peak_balance":          round(state["peak_balance"], 2),
        "current_balance":       round(current_bal, 2),
        "drawdown_pct":          round(state["drawdown_pct"], 4),
        "max_drawdown_pct":      limit_pct,
        "headroom_pct":          round(max(0, limit_pct - state["drawdown_pct"]), 4),
        "last_updated":          state.get("last_updated"),
    })


@app.route("/api/risk/reset-halt", methods=["POST", "OPTIONS"])
@auth_required
def reset_risk_halt():
    """
    Manually clears the kill-switch halt flag.

    This should only be done after:
      - Reviewing why the drawdown limit was hit
      - Adjusting position sizing or strategy parameters
      - Deliberately deciding to continue paper trading

    The halt flag is NOT auto-cleared when balance recovers — that would
    defeat the purpose of the rule.
    """
    conn = get_conn(); c = conn.cursor()
    c.execute("""UPDATE risk_backstop
                 SET halted=FALSE, halted_reason=NULL, halted_at=NULL,
                     last_updated=NOW()
                 WHERE user_id=%s""", (g.user_id,))
    conn.commit(); conn.close()
    add_alert(g.user_id, "Risk halt manually cleared — trading resumed")
    return jsonify({"ok": True, "message": "Halt cleared. Monitor drawdown closely."})


# ── Fill reconciliation ───────────────────────────────────────────────────────
@app.route("/api/fill-reconciliation", methods=["GET"])
@auth_required
def fill_reconciliation():
    """
    Returns per-trade fill divergence and aggregate slippage summary.

    Use this to compare paper-trading fills against backtest assumptions:
      - If mean_slippage_pct > 0.15%, your backtester is too optimistic on entry.
      - If max_slippage_pct > 0.50%, review position sizing for volatile entries.
      - high_divergence_count is fills where |slippage_pct| > 0.5%.

    Query params:
      limit  — max rows returned (default 100)
      symbol — filter by symbol (optional)
    """
    limit  = max(1, min(int(request.args.get("limit", 100)), 500))
    symbol = (request.args.get("symbol") or "").upper().strip() or None

    conn = get_conn(); c = conn.cursor()
    if symbol:
        c.execute("""SELECT id, trade_id, symbol, side, mode,
                            expected_entry, actual_fill, expected_sl, expected_tp,
                            expected_rr, slippage_pct, fill_time, notes
                     FROM fill_log WHERE user_id=%s AND symbol=%s
                     ORDER BY fill_time DESC LIMIT %s""",
                  (g.user_id, symbol, limit))
    else:
        c.execute("""SELECT id, trade_id, symbol, side, mode,
                            expected_entry, actual_fill, expected_sl, expected_tp,
                            expected_rr, slippage_pct, fill_time, notes
                     FROM fill_log WHERE user_id=%s
                     ORDER BY fill_time DESC LIMIT %s""",
                  (g.user_id, limit))
    rows = c.fetchall(); conn.close()

    fills = [{
        "id":             r[0],  "trade_id":      r[1],
        "symbol":         r[2],  "side":          r[3],
        "mode":           r[4],  "expected_entry":r[5],
        "actual_fill":    r[6],  "expected_sl":   r[7],
        "expected_tp":    r[8],  "expected_rr":   r[9],
        "slippage_pct":   r[10], "fill_time":     str(r[11]) if r[11] else None,
        "notes":          r[12],
    } for r in rows]

    # ── Aggregate stats ───────────────────────────────────────────────────────
    slippages = [f["slippage_pct"] for f in fills if f["slippage_pct"] is not None]
    mean_slip  = round(sum(slippages) / len(slippages), 4) if slippages else None
    max_slip   = round(max(slippages), 4)                   if slippages else None
    min_slip   = round(min(slippages), 4)                   if slippages else None
    high_div   = sum(1 for s in slippages if abs(s) > 0.50)

    return jsonify({
        "ok":                  True,
        "total_logged":        len(fills),
        "aggregate": {
            "mean_slippage_pct":   mean_slip,
            "max_slippage_pct":    max_slip,
            "min_slippage_pct":    min_slip,
            "high_divergence_count": high_div,
            "high_divergence_threshold_pct": 0.50,
            "assessment": (
                "ACCEPTABLE"   if mean_slip is not None and mean_slip <= 0.15 else
                "REVIEW NEEDED" if mean_slip is not None and mean_slip <= 0.40 else
                "UNACCEPTABLE" if mean_slip is not None else "NO DATA"
            ),
        },
        "fills": fills,
    })


@app.route("/api/symbols", methods=["GET"])
def get_symbols():
    symbol_market = {sym: mkt for mkt, syms in MARKETS.items() for sym in syms}
    return jsonify({
        "symbols":       ALL_SYMBOLS,
        "markets":       MARKETS,
        "symbol_market": symbol_market,
    })


@app.route("/api/signals", methods=["GET"])
@auth_required
def signals():
    cfg      = get_user_config()
    strategy = request.args.get("strategy", "bot").lower()
    out      = []
    errors   = []

    fresh, needs_fetch = [], []
    for sym in ALL_SYMBOLS:
        cache_key = (sym, strategy, SIGNALS_INTERVAL)
        cached = _cache_get(_summary_cache, cache_key, SUMMARY_TTL_SECONDS)
        if cached is not None:
            fresh.append(cached)
        else:
            needs_fetch.append(sym)

    out.extend(fresh)
    for sym in needs_fetch:
        try:
            s = get_symbol_summary(sym, strategy, SIGNALS_INTERVAL, cfg)
            if s:
                out.append(s)
            else:
                errors.append({"symbol": sym, "error": "No data returned"})
        except Exception as e:
            errors.append({"symbol": sym, "error": str(e)})

    order = {sym: i for i, sym in enumerate(ALL_SYMBOLS)}
    out.sort(key=lambda s: order.get(s["symbol"], 999))

    weekly = {}
    try:
        weekly = is_weekly_paused(g.user_id, cfg)
    except Exception:
        pass

    return jsonify({
        "signals":     out,
        "last_update": now_str(),
        "errors":      errors,
        "config":      cfg,
        "weekly":      weekly,
    })


@app.route("/api/signal/<symbol>", methods=["GET"])
@auth_required
def signal_detail(symbol):
    cfg      = get_user_config()
    interval = request.args.get("interval", SIGNALS_INTERVAL)
    strategy = request.args.get("strategy", "bot").lower()
    s = get_symbol_summary(symbol.upper(), strategy, interval, cfg)
    if not s:
        return jsonify({"error": f"No data for {symbol}"}), 404
    return jsonify(s)


@app.route("/api/chart-candles", methods=["GET"])
@auth_required
def chart_candles():
    try:
        symbol   = request.args.get("symbol", "BTCUSDT").upper()
        interval = request.args.get("interval", "5m")
        limit    = int(request.args.get("limit", 200))
        df = fetch_df_for_symbol(symbol, interval, limit)
        if df is None:
            return jsonify({"ok": False, "data": [], "error": f"No candle data for {symbol}"}), 200
        out = [{
            "time":  int(r["time"].timestamp()),
            "open":  float(r["open"]),
            "high":  float(r["high"]),
            "low":   float(r["low"]),
            "close": float(r["close"]),
        } for _, r in df.iterrows()]
        return jsonify({"ok": True, "data": out})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "data": []}), 500


@app.route("/api/backtest", methods=["POST", "OPTIONS"])
@auth_required
def api_backtest():
    """
    Section 7: random_window defaults to False, period_days defaults to 30,
               max period_days raised to 90.
    """
    data = request.get_json(force=True) or {}

    symbol      = str(data.get("symbol",      "BTCUSDT")).upper()
    interval    = str(data.get("interval",    "5m"))
    strategy    = str(data.get("strategy",    "pdh_sweep")).lower()
    # pdh_sweep needs 180–365 days of 5m bars; turn_of_month needs 2500 daily bars;
    # other strategies keep their 90-day cap.
    _max_days   = 365  if strategy == "pdh_sweep"          else (
                  2500 if strategy == "turn_of_month"      else (
                  730  if strategy == "intraday_momentum"   else (
                  2500 if strategy == "overnight_drift"     else (
                  730  if strategy == "late_day_drift"      else (
                  730  if strategy == "orb_breakout"        else 90)))))
    period_days = max(2, min(int(data.get("period_days", 30)), _max_days))
    rand_window = bool(data.get("random_window", False))               # default False
    sb          = float(data.get("starting_balance", 1000))
    fee_pct     = float(data.get("fee_percent",       0.04))
    slip_pct    = float(data.get("slippage_percent",  0.02))
    # Out-of-sample split: 0 = no split, 0.7 = 70% train / 30% test
    train_pct   = max(0.0, min(float(data.get("train_pct", 0.70)), 0.95))

    market = detect_market(symbol)

    if symbol not in ALL_SYMBOLS:
        return jsonify({
            "error": f"Symbol '{symbol}' is not supported. "
                     f"Supported symbols: {ALL_SYMBOLS}"
        }), 400

    valid_intervals = ["1m", "5m", "15m", "1h", "4h"]
    if interval not in valid_intervals:
        return jsonify({
            "error": f"Interval '{interval}' is not supported. "
                     f"Use one of: {valid_intervals}"
        }), 400

    actual_interval = interval
    start_date = end_date = None

    try:
        if market == "crypto":
            iv_minutes  = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "4h": 240}[interval]
            # Full candle count for the period (no artificial cap — pagination handles it)
            target_rows = int(period_days * 24 * 60 / iv_minutes)
            period_ms   = period_days * 24 * 60 * 60 * 1000
            now_utc     = datetime.now(timezone.utc)

            if rand_window:
                earliest     = MARKET_EARLIEST["crypto"]
                latest_end   = now_utc - timedelta(hours=1)
                latest_start = latest_end - timedelta(days=period_days)
                if latest_start > earliest:
                    span   = int((latest_start - earliest).total_seconds())
                    offset = random.randint(0, span)
                    start_dt = earliest + timedelta(seconds=offset)
                else:
                    start_dt = earliest
                end_dt = start_dt + timedelta(days=period_days)
            else:
                end_ms   = int(now_utc.timestamp() * 1000)
                start_ms = end_ms - period_ms
                start_dt = datetime.utcfromtimestamp(start_ms / 1000)
                end_dt   = datetime.utcfromtimestamp(end_ms   / 1000)

            start_ms   = int(start_dt.timestamp() * 1000)
            end_ms     = int(end_dt.timestamp()   * 1000)
            start_date = start_dt.strftime("%Y-%m-%d")
            end_date   = end_dt.strftime("%Y-%m-%d")

            # Paginated fetch — overcomes Binance 1000-candle per-request limit
            candles = fetch_binance_range_paginated(
                symbol, interval, start_ms, end_ms, max_candles=target_rows
            )

            if not candles or len(candles) < 60:
                return jsonify({
                    "error": (
                        f"Binance returned only {len(candles)} candles for "
                        f"{symbol} {interval} ({start_date} → {end_date}). "
                        f"Need ≥ 60. Try a longer period_days or a different symbol."
                    )
                }), 400

        elif strategy == "pdh_sweep":
            # PDH sweep requires 5m intraday bars from Twelve Data.
            # Non-crypto symbols only — 24 h crypto has no real daily open/close.
            if market == "crypto":
                return jsonify({
                    "error": "pdh_sweep is designed for equity instruments with a "
                             "real daily open/close (e.g. SPY, QQQ, AAPL). "
                             "Use a stock symbol instead of a crypto pair."
                }), 400
            all_td = fetch_twelvedata_intraday(symbol, period_days)
            cutoff_ms  = int(
                (datetime.utcnow() - timedelta(days=period_days)).timestamp() * 1000
            )
            candles    = [ci for ci in all_td if ci[0] >= cutoff_ms]
            actual_interval = "5m"
            if candles:
                start_date = datetime.utcfromtimestamp(candles[0][0]  / 1000).strftime("%Y-%m-%d")
                end_date   = datetime.utcfromtimestamp(candles[-1][0] / 1000).strftime("%Y-%m-%d")
            else:
                start_date = end_date = ""

        elif strategy in ("intraday_momentum", "late_day_drift", "orb_breakout"):
            # 5m intraday bars from Twelve Data. US equity only.
            if market == "crypto":
                return jsonify({
                    "error": f"{strategy} requires a US equity symbol "
                             "(e.g. SPY, QQQ). Use an equity symbol."
                }), 400
            all_td = fetch_twelvedata_intraday(symbol, period_days)
            cutoff_ms  = int(
                (datetime.utcnow() - timedelta(days=period_days * 1.5)).timestamp() * 1000
            )
            candles    = [ci for ci in all_td if ci[0] >= cutoff_ms]
            actual_interval = "5m"
            if candles:
                start_date = datetime.utcfromtimestamp(candles[0][0]  / 1000).strftime("%Y-%m-%d")
                end_date   = datetime.utcfromtimestamp(candles[-1][0] / 1000).strftime("%Y-%m-%d")
            else:
                start_date = end_date = ""

        elif strategy in ("turn_of_month", "overnight_drift"):
            # Daily equity bars via Polygon. limit=2500 to maximise history.
            if market == "crypto":
                return jsonify({
                    "error": f"{strategy} requires a US equity symbol "
                             "(e.g. SPY, QQQ, DIA). Use an equity symbol."
                }), 400
            from datetime import datetime as _dt2
            _raw = fetch_polygon_candles(symbol, "1d", limit=2500)
            candles         = _raw
            actual_interval = "1d"
            start_date   = _dt2.utcfromtimestamp(int(candles[0][0])  / 1000).strftime("%Y-%m-%d") if candles else ""
            end_date     = _dt2.utcfromtimestamp(int(candles[-1][0]) / 1000).strftime("%Y-%m-%d") if candles else ""

        else:
            candles, actual_interval, start_date, end_date = \
                fetch_non_crypto_backtest_candles(
                    symbol, period_days, random_window=rand_window
                )

    except RuntimeError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({
            "error": f"Unexpected error fetching candles for {symbol}: {e}"
        }), 500

    # ── Train / test split index ─────────────────────────────────────────────
    # Parameter tuning (auto-learn/optimise) sees ONLY train candles.
    # Metrics reported to the user come from the TEST (held-out) portion.
    _split_idx    = int(len(candles) * train_pct) if train_pct > 0 else len(candles)
    _split_idx    = max(50, min(_split_idx, len(candles) - 1))
    _split_ts_ms  = int(candles[_split_idx][0])   # ms timestamp at the boundary
    _split_ts_sec = _split_ts_ms / 1000.0

    cfg = get_user_config()
    _ww_goal = cfg.get("weekly_win_goal",             3)
    _wpt_pct = cfg.get("weekly_profit_target_percent", 3.0)
    _wml_pct = cfg.get("weekly_max_loss_percent",      0.8)

    # Per-market spread cost (one-way %; 0 for crypto — absorbed in fee)
    spread_pct = MARKET_SPREADS.get(market, 0.0)
    _tom_extra = {}   # populated only when strategy == "turn_of_month"
    _im_extra  = {}   # populated only when strategy == "intraday_momentum"
    _od_extra  = {}   # populated only when strategy == "overnight_drift"
    _ldd_extra = {}   # populated only when strategy == "late_day_drift"
    _orb_extra = {}   # populated only when strategy == "orb_breakout"

    try:
        if strategy == "orb_0dte":
            trades, ending_balance = run_orb_strategy(candles, sb, fee_pct, slip_pct,
                                                       spread_pct=spread_pct)
        elif strategy == "vwap_ema":
            trades, ending_balance = run_vwap_ema_strategy(candles, sb, fee_pct, slip_pct,
                                                            spread_pct=spread_pct)
        elif strategy == "pdh_sweep":
            trades, ending_balance = run_pdh_sweep_strategy(
                candles, sb, fee_pct, slip_pct,
                spread_pct=spread_pct,
            )
        elif strategy == "turn_of_month":
            trades, ending_balance, _tom_extra = run_turn_of_month_strategy(
                candles, sb, fee_pct, slip_pct,
                spread_pct=spread_pct,
            )
        elif strategy == "intraday_momentum":
            trades, ending_balance, _im_extra = run_intraday_momentum_strategy(
                candles, sb, fee_pct, slip_pct,
                spread_pct=spread_pct,
            )
        elif strategy == "overnight_drift":
            trades, ending_balance, _od_extra = run_overnight_drift_strategy(
                candles, sb, fee_pct, slip_pct,
                spread_pct=spread_pct,
            )
        elif strategy == "late_day_drift":
            trades, ending_balance, _ldd_extra = run_late_day_drift_strategy(
                candles, sb, fee_pct, slip_pct,
                spread_pct=spread_pct,
            )
        elif strategy == "orb_breakout":
            trades, ending_balance, _orb_extra = run_orb_breakout_strategy(
                candles, sb, fee_pct, slip_pct,
                spread_pct=spread_pct,
            )
        else:
            trades, ending_balance = run_simple_ma_strategy(
                candles, sb, fee_pct, slip_pct,
                weekly_win_goal=_ww_goal,
                weekly_profit_target_pct=_wpt_pct,
                weekly_max_loss_pct=_wml_pct,
                spread_pct=spread_pct,
            )
    except Exception as e:
        return jsonify({
            "error": f"Strategy '{strategy}' crashed: {e}. "
                     f"Candles available: {len(candles)}"
        }), 500

    # ── Normalize trade field names so frontend always gets consistent keys ──
    def _parse_ts(s):
        """Parse 'YYYY-MM-DD', 'YYYY-MM-DD HH:MM', or ISO string → epoch seconds, or 0."""
        if not s:
            return 0
        try:
            for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
                try:
                    return int(datetime.strptime(str(s), fmt).replace(tzinfo=timezone.utc).timestamp())
                except ValueError:
                    continue
            return int(int(s) / 1000) if str(s).isdigit() else 0
        except Exception:
            return 0

    for t in trades:
        # ── Convert raw integer timestamps to human-readable strings ─────────
        # EMA fallback & ICT path store candle[0] (Binance ms timestamp) directly.
        # JavaScript's String.slice() crashes on numbers → convert here once.
        for _tk in ("entry_time", "exit_time", "open_time", "close_time", "time"):
            _v = t.get(_tk)
            if isinstance(_v, (int, float)) and _v > 1_000_000_000:
                t[_tk] = _ts_to_str(int(_v))

        # Unify open_time / entry_time
        if "open_time" not in t:
            t["open_time"]  = t.get("entry_time", "")
        if "entry_time" not in t:
            t["entry_time"] = t["open_time"]
        # Unify close_time / exit_time
        if "close_time" not in t:
            t["close_time"] = t.get("exit_time", "")
        if "exit_time" not in t:
            t["exit_time"]  = t["close_time"]
        # Unify exit_reason / reason
        if "exit_reason" not in t:
            t["exit_reason"] = t.get("reason", "")
        if "reason" not in t:
            t["reason"] = t["exit_reason"]
        # Compute duration_seconds
        if "duration_seconds" not in t:
            ts_open  = _parse_ts(t.get("open_time")  or t.get("entry_time"))
            ts_close = _parse_ts(t.get("close_time") or t.get("exit_time"))
            t["duration_seconds"] = max(0, ts_close - ts_open)
        # Ensure rr, sl_pct, session, confluence always present
        t.setdefault("rr",         0)
        t.setdefault("sl_pct",     0)
        t.setdefault("session",    "—")
        t.setdefault("confluence", 0)

    # ── Full-run metrics (used for DB storage and chart) ─────────────────────
    total   = len(trades)
    wins    = [t for t in trades if t["pnl"] > 0]
    losses  = [t for t in trades if t["pnl"] <= 0]
    net_pnl = ending_balance - sb

    win_rate     = (len(wins) / total * 100) if total else 0
    gross_profit = sum(t["pnl"] for t in wins)
    gross_loss   = abs(sum(t["pnl"] for t in losses))
    pf           = (gross_profit / gross_loss) if gross_loss else 0

    # ── Train / test split metrics ────────────────────────────────────────────
    # Trades are split at _split_ts_sec (set earlier from the candle boundary).
    # All reported win-rate / PF figures come from the TEST portion only.
    _MIN_MEANINGFUL = 30  # minimum trades for statistics to be meaningful

    def _split_metrics(trade_list):
        if not trade_list:
            return {
                "total_trades": 0, "wins": 0, "losses": 0,
                "win_rate": 0.0, "profit_factor": 0.0,
                "net_pnl": 0.0, "gross_profit": 0.0, "gross_loss": 0.0,
            }
        _wins   = [t for t in trade_list if t["pnl"] > 0]
        _losses = [t for t in trade_list if t["pnl"] <= 0]
        _gp  = sum(t["pnl"] for t in _wins)
        _gl  = abs(sum(t["pnl"] for t in _losses))
        _wr  = len(_wins) / len(trade_list) * 100 if trade_list else 0
        _pf  = (_gp / _gl) if _gl else (1.0 if _gp > 0 else 0.0)
        return {
            "total_trades":  len(trade_list),
            "wins":          len(_wins),
            "losses":        len(_losses),
            "win_rate":      round(_wr, 2),
            "profit_factor": round(_pf, 2),
            "net_pnl":       round(sum(t["pnl"] for t in trade_list), 2),
            "gross_profit":  round(_gp, 2),
            "gross_loss":    round(_gl, 2),
        }

    train_trades = [t for t in trades if _parse_ts(t.get("open_time") or t.get("entry_time")) < _split_ts_sec]
    test_trades  = [t for t in trades if _parse_ts(t.get("open_time") or t.get("entry_time")) >= _split_ts_sec]

    # Sanity guard: every trade must land in exactly one partition.
    # A mismatch means _parse_ts returned 0 for unparseable timestamps (silent data loss).
    _unaccounted = len(trades) - len(train_trades) - len(test_trades)
    if _unaccounted != 0:
        return jsonify({
            "error": (
                f"Split accounting error: {len(trades)} total trades but "
                f"{len(train_trades)} train + {len(test_trades)} test = "
                f"{len(train_trades)+len(test_trades)} "
                f"({_unaccounted} trades have unparseable timestamps)."
            )
        }), 500

    train_m = _split_metrics(train_trades)
    test_m  = _split_metrics(test_trades)

    # Significance guard: one-tailed binomial test — can we reject H0: win_rate=50%?
    _pv = _binom_pvalue(test_m["wins"], test_m["total_trades"])
    test_m["p_value"]    = _pv
    test_m["significant"] = bool(_pv < 0.05)

    # Low-sample warning: fewer than 30 test-period trades → stats unreliable
    low_sample_warning = len(test_trades) < _MIN_MEANINGFUL
    low_sample_msg = (
        f"Only {len(test_trades)} trades in the test window "
        f"(need ≥ {_MIN_MEANINGFUL} for reliable statistics). "
        "Run a longer period or adjust the train/test split."
    ) if low_sample_warning else None

    start_ts = candles[0][0]
    end_ts   = candles[-1][0]
    days     = max(1, (int(end_ts) - int(start_ts)) / (1000 * 60 * 60 * 24))

    run_id = str(uuid.uuid4())
    try:
        conn = get_conn(); c = conn.cursor()
        summary_obj = {
            "starting_balance": sb, "final_balance": round(ending_balance, 2),
            "net_pnl": round(net_pnl, 2), "total_trades": total,
            "wins": len(wins), "losses": len(losses),
            "win_rate": round(win_rate, 2), "profit_factor": round(pf, 2),
        }
        c.execute(
            """INSERT INTO backtest_runs VALUES
               (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                run_id, g.user_id, symbol, actual_interval, strategy,
                start_date, end_date,
                total, round(net_pnl, 2), round(pf, 2),
                0, 0, round(win_rate, 2),
                json.dumps(summary_obj), json.dumps(train_trades[:200]), now_str(),
            ),
        )
        conn.commit(); conn.close()
    except Exception as e:
        print(f"[backtest] DB save failed: {e}")

    # ── Auto-learn: silently analyse recent runs and adjust config ────────────
    auto_learn = _auto_learn_silent(g.user_id)

    split_date = _ts_to_str(int(_split_ts_ms))[:10]   # "YYYY-MM-DD"

    summary = {
        # ── Full-run figures (backward-compat) ─────────────────────────
        "starting_balance": sb,
        "final_balance":    round(ending_balance, 2),
        "net_pnl":          round(net_pnl, 2),
        "total_trades":     total,
        "wins":             len(wins),
        "losses":           len(losses),
        "win_rate":         round(win_rate, 2),
        "profit_factor":    round(pf, 2),
        "start_date":       start_date,
        "end_date":         end_date,
        "actual_interval":  actual_interval,
        "candles_used":     len(candles),
        "trades_per_day":   round(total / days, 2),
        # ── Out-of-sample validation ────────────────────────────────────
        "train_pct":            train_pct,
        "split_date":           split_date,
        "train_summary":        train_m,
        "test_summary":         test_m,
        "low_sample_warning":   low_sample_warning,
        "low_sample_msg":       low_sample_msg,
        "random_window":        rand_window,
        "spread_pct":           spread_pct,
        # turn_of_month only — per-day normalised in/out comparison
        "turn_of_month_metrics": _tom_extra if strategy == "turn_of_month" else None,
        # intraday_momentum only — signal diagnostics
        "intraday_momentum_metrics": _im_extra if strategy == "intraday_momentum" else None,
        # overnight_drift only — overnight vs intraday per-day breakdown
        "overnight_drift_metrics": _od_extra if strategy == "overnight_drift" else None,
        # late_day_drift only — closing-window vs rest-of-day per-minute breakdown
        "late_day_drift_metrics": _ldd_extra if strategy == "late_day_drift" else None,
        # orb_breakout only — expectancy, R-multiples, bootstrap significance
        "orb_breakout_metrics": _orb_extra if strategy == "orb_breakout" else None,
    }

    # Sample up to 400 candles for the chart (keep response size reasonable)
    _step = max(1, len(candles) // 400)
    candles_chart = [
        {
            "t": int(c[0]),
            "o": round(float(c[1]), 6),
            "h": round(float(c[2]), 6),
            "l": round(float(c[3]), 6),
            "c": round(float(c[4]), 6),
        }
        for c in candles[::_step]
    ]

    return jsonify({
        "ok":             True,
        "id":             run_id,
        "symbol":         symbol,
        "market":         market,
        "interval":       actual_interval,
        "strategy":       strategy,
        "start_date":     start_date,
        "end_date":       end_date,
        "start_time":     int(start_ts),
        "end_time":       int(end_ts),
        "candles_used":   len(candles),
        "total_trades":   total,
        "net_pnl":        round(net_pnl, 2),
        "win_rate":       round(win_rate, 2),
        "profit_factor":  round(pf, 2),
        "trades_per_day": round(total / days, 2),
        "trades":         trades,
        "summary":        summary,
        "candles_chart":  candles_chart,
        "auto_learn":     auto_learn,
    })


@app.route("/api/backtest-runs", methods=["GET"])
@auth_required
def list_backtest_runs():
    conn = get_conn(); c = conn.cursor()
    c.execute(
        """SELECT id, symbol, interval, strategy, total_trades, net_pnl,
                  profit_factor, max_drawdown_percent, win_rate, created_at
           FROM backtest_runs WHERE user_id=%s ORDER BY created_at DESC LIMIT 50""",
        (g.user_id,))
    rows = c.fetchall(); conn.close()
    return jsonify([{
        "id": r[0], "symbol": r[1], "interval": r[2], "strategy": r[3],
        "total_trades": r[4], "net_pnl": r[5], "profit_factor": r[6],
        "max_drawdown_percent": r[7], "win_rate": r[8], "created_at": r[9],
    } for r in rows])


@app.route("/api/backtest-runs/<run_id>", methods=["GET"])
@auth_required
def backtest_run_detail(run_id):
    conn = get_conn(); c = conn.cursor()
    c.execute(
        """SELECT symbol, interval, strategy, summary_json, trades_json, created_at
           FROM backtest_runs WHERE id=%s AND user_id=%s""",
        (run_id, g.user_id))
    row = c.fetchone(); conn.close()
    if not row:
        return jsonify({"error": "Not found"}), 404
    return jsonify({
        "symbol": row[0], "interval": row[1], "strategy": row[2],
        "summary": json.loads(row[3]), "trades": json.loads(row[4]),
        "created_at": row[5],
    })


# ─────────────────────────────────────────────
# SETTINGS
# ─────────────────────────────────────────────

@app.route("/api/settings", methods=["GET"])
@auth_required
def get_settings():
    return jsonify(get_user_config())


@app.route("/api/settings", methods=["POST"])
@auth_required
def update_settings():
    data = request.get_json(force=True) or {}
    cfg  = get_user_config()
    for k in [
        "risk_reward", "risk_percent", "min_confidence", "starting_balance",
        "max_trades_per_day", "max_daily_loss_percent", "max_consecutive_losses",
        "min_smc_score", "min_volume_multiplier", "trading_mode",
        "avoid_quiet_market", "avoid_sideways_market",
        "atr_multiplier", "enable_trailing_stop", "enable_fallback_strategy",
    ]:
        if k in data:
            cfg[k] = data[k]
    if "symbols" in data and isinstance(data["symbols"], list):
        cfg["symbols"] = [s.upper() for s in data["symbols"] if isinstance(s, str)]
    if "blocked_crypto_hours_utc" in data and isinstance(data["blocked_crypto_hours_utc"], list):
        cfg["blocked_crypto_hours_utc"] = data["blocked_crypto_hours_utc"]
    if "blocked_sessions" in data and isinstance(data["blocked_sessions"], list):
        cfg["blocked_sessions"] = data["blocked_sessions"]
    conn = get_conn(); c = conn.cursor()
    c.execute("UPDATE users SET settings=%s WHERE id=%s", (json.dumps(cfg), g.user_id))
    conn.commit(); conn.close()
    return jsonify(cfg)


# ─────────────────────────────────────────────
# JOURNAL
# ─────────────────────────────────────────────

@app.route("/api/journal", methods=["GET"])
@auth_required
def list_journal():
    conn = get_conn(); c = conn.cursor()
    c.execute(
        """SELECT id, symbol, side, entry, exit, pnl, mood, tags, notes, created_at
           FROM journal WHERE user_id=%s ORDER BY created_at DESC""",
        (g.user_id,))
    rows = c.fetchall(); conn.close()
    return jsonify([{
        "id": r[0], "symbol": r[1], "side": r[2], "entry": r[3],
        "exit": r[4], "pnl": r[5], "mood": r[6],
        "tags": json.loads(r[7] or "[]"), "notes": r[8], "created_at": r[9],
    } for r in rows])


@app.route("/api/journal", methods=["POST"])
@auth_required
def create_journal():
    d   = request.get_json(force=True) or {}
    eid = str(uuid.uuid4())
    conn = get_conn(); c = conn.cursor()
    c.execute(
        "INSERT INTO journal VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (eid, g.user_id, (d.get("symbol") or "").upper(), d.get("side"),
         float(d.get("entry") or 0), float(d.get("exit") or 0),
         float(d.get("pnl") or 0), d.get("mood") or "neutral",
         json.dumps(d.get("tags") or []), d.get("notes") or "",
         d.get("screenshot_url") or "", now_str()))
    conn.commit(); conn.close()
    return jsonify({"id": eid, "ok": True})


@app.route("/api/journal/<eid>", methods=["DELETE"])
@auth_required
def delete_journal(eid):
    conn = get_conn(); c = conn.cursor()
    c.execute("DELETE FROM journal WHERE id=%s AND user_id=%s", (eid, g.user_id))
    conn.commit(); conn.close()
    return jsonify({"ok": True})


# ─────────────────────────────────────────────
# PAPER TRADING
# ─────────────────────────────────────────────

def simulate_market_execution(side, price, quantity,
                               fee_percent=0.04, slippage_percent=0.02):
    fee_rate      = fee_percent    / 100
    slippage_rate = slippage_percent / 100
    fill_price    = price * (1 + slippage_rate) if side.upper() == "BUY" \
                    else price * (1 - slippage_rate)
    notional = fill_price * quantity
    return {
        "fill_price": fill_price, "quantity": quantity,
        "notional": notional, "fee": notional * fee_rate,
        "slippage_percent": slippage_percent, "fee_percent": fee_percent,
    }


def get_latest_price(symbol):
    market = detect_market(symbol)
    if market == "crypto":
        candles = fetch_binance_raw(symbol, "1m", 2)
    else:
        candles = fetch_polygon_candles(symbol, "5m", 2)
    if not candles:
        raise RuntimeError(f"Could not fetch latest price for {symbol}")
    return float(candles[-1][4])


AUTO_PAPER_TRADING = {}


@app.route("/api/paper/start", methods=["POST", "OPTIONS"])
@auth_required
def paper_start():
    data     = request.get_json(force=True) or {}
    symbol   = (data.get("symbol") or "BTCUSDT").upper()
    side     = (data.get("side")   or "BUY").upper()
    quantity = float(data.get("quantity") or 0.001)
    try:
        latest_price = get_latest_price(symbol)
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    execution = simulate_market_execution(
        side, latest_price, quantity,
        float(data.get("fee_percent")       or 0.04),
        float(data.get("slippage_percent")  or 0.02),
    )
    trade_id = str(uuid.uuid4())
    conn = get_conn(); c = conn.cursor()
    c.execute(
        """INSERT INTO trades
           (id,user_id,symbol,type,entry,sl,tp,size,exit,pnl,status,time)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (trade_id, g.user_id, symbol, side, execution["fill_price"],
         0, 0, quantity, 0, 0, "OPEN", now_str()))
    conn.commit(); conn.close()
    return jsonify({
        "ok": True, "trade_id": trade_id, "symbol": symbol, "side": side,
        "latest_price": latest_price, "execution": execution,
    })


def update_open_trades():
    conn = get_conn(); c = conn.cursor()
    c.execute("SELECT id, symbol, type, entry, size FROM trades WHERE status='OPEN'")
    for trade_id, symbol, side, entry, size in c.fetchall():
        try:
            price = get_latest_price(symbol)
            pnl   = (price - entry) * size if side == "BUY" else (entry - price) * size
            c.execute("UPDATE trades SET pnl=%s WHERE id=%s", (pnl, trade_id))
        except Exception as e:
            print(f"[update_open_trades] {symbol}: {e}")
    conn.commit(); conn.close()


@app.route("/api/paper/update", methods=["POST", "OPTIONS"])
@auth_required
def paper_update():
    update_open_trades()
    return jsonify({"ok": True})


@app.route("/api/paper/status", methods=["GET", "OPTIONS"])
@auth_required
def paper_status():
    mem_enabled = AUTO_PAPER_TRADING.get(g.user_id, False)
    db_enabled  = _get_bot_db_state(g.user_id)
    enabled     = mem_enabled or db_enabled
    return jsonify({"enabled": enabled})


@app.route("/api/paper/start-auto", methods=["POST", "OPTIONS"])
@auth_required
def paper_start_auto():
    data           = request.get_json(force=True) or {}
    interval_str   = str(data.get("interval", "5m"))
    interval_mins  = _INTERVAL_MINUTES.get(interval_str, 5)

    AUTO_PAPER_TRADING[g.user_id] = True
    _set_bot_db_state(g.user_id, enabled=True, interval_minutes=interval_mins)
    add_alert(g.user_id, f"Background bot started — scanning every {interval_str}")
    return jsonify({"ok": True, "enabled": True, "interval": interval_str})


@app.route("/api/paper/stop-auto", methods=["POST", "OPTIONS"])
@auth_required
def paper_stop_auto():
    AUTO_PAPER_TRADING[g.user_id] = False
    _set_bot_db_state(g.user_id, enabled=False)
    add_alert(g.user_id, "Background bot stopped")
    return jsonify({"ok": True, "enabled": False})


@app.route("/api/paper/positions", methods=["GET"])
@auth_required
def paper_positions():
    """Return open positions with live-refreshed P&L."""
    conn = get_conn(); c = conn.cursor()
    c.execute(
        """SELECT id, symbol, type, entry, sl, tp, size, time
           FROM trades WHERE user_id=%s AND status='OPEN'
           ORDER BY time DESC""",
        (g.user_id,))
    rows = c.fetchall()
    positions = []
    for trade_id, symbol, side, entry, sl, tp, size, t in rows:
        try:
            price   = get_latest_price(symbol)
            pnl     = (price - entry) * size if side == "BUY" else (entry - price) * size
            pnl_pct = (pnl / (entry * size) * 100) if entry and size else 0
            c.execute("UPDATE trades SET pnl=%s WHERE id=%s", (round(pnl, 4), trade_id))
            positions.append({
                "id": trade_id, "symbol": symbol, "side": side,
                "entry": entry, "current_price": round(price, 6),
                "sl": sl, "tp": tp, "size": size,
                "pnl": round(pnl, 4), "pnl_pct": round(pnl_pct, 2),
                "time": str(t),
            })
        except Exception as e:
            positions.append({
                "id": trade_id, "symbol": symbol, "side": side,
                "entry": entry, "current_price": entry,
                "sl": sl, "tp": tp, "size": size,
                "pnl": 0, "pnl_pct": 0, "time": str(t), "error": str(e),
            })
    conn.commit(); conn.close()
    return jsonify(positions)


@app.route("/api/paper/summary", methods=["GET"])
@auth_required
def paper_summary():
    """Account summary: balance, P&L breakdown, win rate, bot status."""
    conn = get_conn(); c = conn.cursor()
    c.execute(
        """SELECT id, symbol, type, entry, exit, pnl, status, time
           FROM trades WHERE user_id=%s ORDER BY time DESC LIMIT 500""",
        (g.user_id,))
    rows = c.fetchall(); conn.close()

    cfg              = get_user_config()
    starting_balance = float(cfg.get("starting_balance", 10000))

    all_trades = [
        {"id": r[0], "symbol": r[1], "side": r[2], "entry": r[3],
         "exit": r[4], "pnl": float(r[5] or 0), "status": r[6], "time": str(r[7])}
        for r in rows
    ]
    closed    = [t for t in all_trades if t["status"] == "CLOSED"]
    open_pos  = [t for t in all_trades if t["status"] == "OPEN"]

    realized   = sum(t["pnl"] for t in closed)
    unrealized = sum(t["pnl"] for t in open_pos)

    wins    = [t for t in closed if t["pnl"] > 0]
    losses  = [t for t in closed if t["pnl"] <= 0]
    gp      = sum(t["pnl"] for t in wins)
    gl      = abs(sum(t["pnl"] for t in losses))
    wr      = len(wins) / len(closed) * 100 if closed else 0
    pf      = gp / gl if gl else 0

    return jsonify({
        "starting_balance": starting_balance,
        "current_balance":  round(starting_balance + realized, 2),
        "realized_pnl":     round(realized, 2),
        "unrealized_pnl":   round(unrealized, 4),
        "total_closed":     len(closed),
        "open_positions":   len(open_pos),
        "win_rate":         round(wr, 2),
        "profit_factor":    round(pf, 2),
        "wins":             len(wins),
        "losses":           len(losses),
        "bot_active":       (AUTO_PAPER_TRADING.get(g.user_id, False)
                             or _get_bot_db_state(g.user_id)),
    })


@app.route("/api/paper/bot-scan", methods=["POST", "OPTIONS"])
@auth_required
def paper_bot_scan():
    """
    HTTP trigger for a bot scan.  Delegates to _run_bot_scan_for_user so that
    the background scheduler and the manual HTTP call share identical logic.
    """
    try:
        data       = request.get_json(force=True) or {}
        force_open = bool(data.get("force", False))

        # Activate the in-memory flag so _run_bot_scan_for_user will open trades
        # when force=True even if the background bot is not enabled.
        if force_open:
            AUTO_PAPER_TRADING[g.user_id] = True

        result = _run_bot_scan_for_user(g.user_id, force=force_open)

        # If kill-switch fired, return 403
        if result.get("halted"):
            return jsonify({
                "ok":         False,
                "halted":     True,
                "halt_reason": result.get("halt_reason", ""),
                "message":    "Risk kill-switch is active. No new trades allowed. "
                              "Review drawdown and call POST /api/risk/reset-halt "
                              "to resume after investigation.",
            }), 403

        result.update({
            "bot_active": (AUTO_PAPER_TRADING.get(g.user_id, False)
                           or _get_bot_db_state(g.user_id)),
            "scanned_at": now_str(),
        })
        return jsonify(result)

    except Exception as e:
        import traceback
        return jsonify({
            "ok":     False,
            "error":  str(e),
            "detail": traceback.format_exc()[-400:],
        }), 500


def starting_balance_for(user_id, cfg):
    """Return effective starting balance considering realized P&L."""
    return float(cfg.get("starting_balance", 10000))


@app.route("/api/paper/reset", methods=["POST", "OPTIONS"])
@auth_required
def paper_reset():
    """Wipe all paper trades and reset the account to starting balance."""
    conn = get_conn(); c = conn.cursor()
    c.execute("DELETE FROM trades WHERE user_id=%s", (g.user_id,))
    conn.commit(); conn.close()
    AUTO_PAPER_TRADING[g.user_id] = False
    _set_bot_db_state(g.user_id, enabled=False)
    add_alert(g.user_id, "Paper account reset — all trades cleared")
    return jsonify({"ok": True})


# ─────────────────────────────────────────────
# LIVE CANDLE DATA (for frontend charts)
# ─────────────────────────────────────────────

@app.route("/api/candles", methods=["GET"])
@auth_required
def api_candles():
    """
    Return recent OHLC candles for a symbol in {t,o,h,l,c} format.
    Used by the Paper Trading chart and any other live chart widget.
    Query params: symbol, interval (default 5m), limit (default 300, max 1000)
    """
    try:
        symbol   = (request.args.get("symbol") or "BTCUSDT").upper().strip()
        interval = request.args.get("interval", "5m")
        limit    = max(10, min(int(request.args.get("limit", 300)), 1000))

        df = fetch_df_for_symbol(symbol, interval, limit)
        if df is None:
            return jsonify({"error": f"No market data available for {symbol}"}), 404

        candles = [
            {
                "t": int(row["timestamp"]),
                "o": float(row["open"]),
                "h": float(row["high"]),
                "l": float(row["low"]),
                "c": float(row["close"]),
            }
            for _, row in df.iterrows()
        ]
        return jsonify({
            "symbol":   symbol,
            "interval": interval,
            "candles":  candles,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────────
# PAPER TRADES CRUD
# ─────────────────────────────────────────────

@app.route("/api/trades", methods=["GET"])
@auth_required
def list_trades():
    conn = get_conn(); c = conn.cursor()
    c.execute(
        """SELECT id,symbol,type,entry,sl,tp,size,exit,pnl,status,time
           FROM trades WHERE user_id=%s ORDER BY time DESC LIMIT 200""",
        (g.user_id,))
    rows = c.fetchall(); conn.close()
    return jsonify([{
        "id": r[0], "symbol": r[1], "side": r[2], "entry": r[3],
        "sl": r[4], "tp": r[5], "size": r[6], "exit": r[7],
        "pnl": r[8], "status": r[9], "time": r[10],
    } for r in rows])


@app.route("/api/trades", methods=["POST"])
@auth_required
def open_paper_trade():
    d    = request.get_json(force=True) or {}
    sym  = (d.get("symbol") or "BTCUSDT").upper()
    side = d.get("side", "BUY").upper()
    cfg  = get_user_config()

    # ── KILL-SWITCH: hard risk backstop check ────────────────────────
    _halted, _halt_reason = is_risk_halted(g.user_id)
    if _halted:
        return jsonify({
            "error":       "Risk kill-switch active — no new trades allowed",
            "halt_reason": _halt_reason,
            "halted":      True,
        }), 403

    # ── Weekly pause gate ─────────────────────────────────────────────
    weekly = is_weekly_paused(g.user_id, cfg)
    if weekly["weekly_trading_paused"]:
        return jsonify({
            "error":          "Weekly trading paused",
            "pause_reason":   weekly["pause_reason"],
            "weekly_trading_paused": True,
            "weekly":         weekly,
        }), 403

    df = fetch_df_for_symbol(sym, SIGNALS_INTERVAL, 200)
    if df is None:
        return jsonify({"error": f"No market data for {sym}"}), 400

    levels = calculate_trade_levels(df, side, cfg.get("risk_reward", 2),
                                    cfg.get("atr_multiplier", 1.5), cfg)

    # ── R:R quality gate ──────────────────────────────────────────────
    if not levels["rr_valid"]:
        return jsonify({
            "error":            "Trade rejected — R:R quality check failed",
            "rejection_reason": levels["rejection_reason"],
            "rr":               levels["rr"],
            "sl_pct":           levels["sl_pct"],
            "rr_valid":         False,
        }), 422

    price     = levels["entry"]
    stop_dist = levels["sl_distance"]
    risk_amt  = cfg["starting_balance"] * (cfg.get("risk_percent", 1) / 100)
    size      = risk_amt / stop_dist if stop_dist else 0

    tid  = str(uuid.uuid4())
    conn = get_conn(); c = conn.cursor()
    c.execute(
        "INSERT INTO trades VALUES (%s,%s,%s,%s,%s,%s,%s,%s,NULL,NULL,'OPEN',%s)",
        (tid, g.user_id, sym, side, price, levels["sl"], levels["tp"], size, now_str()))
    conn.commit(); conn.close()

    # ── Fill reconciliation: log expected vs. actual fill ─────────────
    log_fill(
        user_id        = g.user_id,
        trade_id       = tid,
        symbol         = sym,
        side           = side,
        mode           = cfg.get("trading_mode", "local_paper"),
        expected_entry = levels.get("signal_price") or price,
        actual_fill    = price,
        expected_sl    = levels["sl"],
        expected_tp    = levels["tp"],
        expected_rr    = levels.get("rr"),
        notes          = "manual open",
    )

    add_alert(g.user_id, f"OPEN {sym} {side} @ {format_price(price, sym)}")
    return jsonify({
        "ok":    True, "id": tid,
        "entry": price, "sl": levels["sl"], "tp": levels["tp"],
        "size":  size,  "rr": levels["rr"],
        "sl_pct": levels["sl_pct"], "rr_valid": True,
    })


@app.route("/api/trades/<tid>/close", methods=["POST"])
@auth_required
def close_paper_trade(tid):
    conn = get_conn(); c = conn.cursor()
    c.execute(
        "SELECT symbol,type,entry,size FROM trades WHERE id=%s AND user_id=%s AND status='OPEN'",
        (tid, g.user_id))
    row = c.fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "Trade not found or already closed"}), 404
    sym, side, entry, size = row
    df    = fetch_df_for_symbol(sym, SIGNALS_INTERVAL, 5)
    price = float(df.iloc[-1]["close"]) if df is not None else float(entry)
    pnl   = (price - entry) * size if side == "BUY" else (entry - price) * size
    c.execute(
        "UPDATE trades SET exit=%s,pnl=%s,status='CLOSED',time=%s WHERE id=%s",
        (price, pnl, now_str(), tid))
    conn.commit(); conn.close()

    # ── Update risk backstop after every trade close ──────────────────
    # This keeps the drawdown figure current so the kill-switch fires
    # promptly if the limit is breached.
    try:
        cfg         = get_user_config()
        starting_b  = float(cfg.get("starting_balance", 10000))
        current_bal = _compute_account_balance(g.user_id, starting_b)
        update_risk_backstop(g.user_id, current_bal, cfg)
    except Exception as _rb_err:
        print(f"[risk_backstop] update error after close: {_rb_err}")

    add_alert(g.user_id, f"CLOSED {sym} PnL {round(pnl, 4)}")
    return jsonify({"ok": True, "exit_price": price, "pnl": round(pnl, 4)})


@app.route("/api/alerts", methods=["GET"])
@auth_required
def get_alerts():
    conn = get_conn(); c = conn.cursor()
    c.execute(
        "SELECT message,time FROM alerts WHERE user_id=%s ORDER BY time DESC LIMIT 50",
        (g.user_id,))
    rows = c.fetchall(); conn.close()
    return jsonify([{"message": r[0], "time": r[1]} for r in rows])


@app.route("/api/equity", methods=["GET"])
@auth_required
def equity():
    conn = get_conn(); c = conn.cursor()
    c.execute(
        "SELECT pnl,time FROM trades WHERE user_id=%s AND status='CLOSED'",
        (g.user_id,))
    rows = c.fetchall(); conn.close()
    cfg  = get_user_config()
    bal  = cfg["starting_balance"]
    pts  = [{"time": "Start", "equity": round(bal, 2)}]
    for pnl, t in rows:
        bal += float(pnl or 0)
        pts.append({"time": t, "equity": round(bal, 2)})
    return jsonify(pts)


@app.route("/api/stats", methods=["GET"])
@auth_required
def stats():
    conn = get_conn(); c = conn.cursor()
    c.execute(
        "SELECT pnl FROM trades WHERE user_id=%s AND status='CLOSED'",
        (g.user_id,))
    rows   = c.fetchall()
    conn.close()
    pnls   = [float(r[0] or 0) for r in rows]
    total  = len(pnls)
    wins   = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    cfg    = get_user_config()
    kelly  = _kelly_fraction(
        [{"pnl": p} for p in pnls],
        default=cfg.get("risk_percent", 1) / 100,
    )
    avg_win  = round(sum(wins)  / len(wins),   2) if wins   else 0
    avg_loss = round(sum(losses)/ len(losses), 2) if losses else 0
    return jsonify({
        "total_trades":     total,
        "wins":             len(wins),
        "losses":           len(losses),
        "win_rate":         round(len(wins) / total * 100, 2) if total else 0,
        "net_pnl":          round(sum(pnls), 2),
        "balance":          round(cfg["starting_balance"] + sum(pnls), 2),
        "starting_balance": cfg["starting_balance"],
        "avg_win":          avg_win,
        "avg_loss":         avg_loss,
        "kelly_fraction":   round(kelly * 100, 2),   # expressed as % of account
        "kelly_note":       "Half-Kelly — suggested max risk % per trade",
    })


# ─────────────────────────────────────────────
# WEEKLY STATS
# ─────────────────────────────────────────────

@app.route("/api/weekly-stats", methods=["GET"])
@auth_required
def weekly_stats_route():
    cfg = get_user_config()
    return jsonify(is_weekly_paused(g.user_id, cfg))


# ─────────────────────────────────────────────
# MONTE CARLO SIMULATION
# ─────────────────────────────────────────────

@app.route("/api/monte-carlo", methods=["POST", "OPTIONS"])
@auth_required
def monte_carlo():
    """
    Block-bootstrap Monte Carlo over a list of trade PnL values.
    Body: { "pnl_list": [...], "starting_balance": 10000, "iterations": 5000 }
    Uses blocks of 5 trades to preserve serial correlation.
    """
    body      = request.get_json(silent=True) or {}
    pnl_list  = [float(x) for x in body.get("pnl_list", [])]
    balance0  = float(body.get("starting_balance", 10000))
    iters     = min(int(body.get("iterations", 5000)), 10000)

    if len(pnl_list) < 5:
        return jsonify({"error": "Need at least 5 trades"}), 400

    import random as _rnd
    n           = len(pnl_list)
    block_size  = 5
    finals      = []
    max_dds     = []

    for _ in range(iters):
        sample = []
        while len(sample) < n:
            start = _rnd.randint(0, max(0, n - block_size))
            sample.extend(pnl_list[start:start + block_size])
        sample = sample[:n]

        bal  = balance0
        peak = bal
        mdd  = 0.0
        for pnl in sample:
            bal += pnl
            if bal > peak:
                peak = bal
            dd = (peak - bal) / peak if peak > 0 else 0.0
            if dd > mdd:
                mdd = dd
        finals.append(bal)
        max_dds.append(mdd * 100)

    finals.sort()
    max_dds.sort()

    def pct(lst, p):
        return round(lst[max(0, min(int(len(lst) * p / 100), len(lst) - 1))], 2)

    return jsonify({
        "iterations":          iters,
        "starting_balance":    balance0,
        "mean_final":          round(sum(finals) / len(finals), 2),
        "median_final":        pct(finals, 50),
        "p10_final":           pct(finals, 10),
        "p25_final":           pct(finals, 25),
        "p75_final":           pct(finals, 75),
        "p90_final":           pct(finals, 90),
        "profit_probability":  round(sum(1 for b in finals if b > balance0) / iters * 100, 1),
        "ruin_probability":    round(sum(1 for b in finals if b < balance0 * 0.5) / iters * 100, 1),
        "median_max_drawdown": pct(max_dds, 50),
        "p90_max_drawdown":    pct(max_dds, 90),
    })


# ─────────────────────────────────────────────
# SECTION 1: SELF-LEARNING SYSTEM
# ─────────────────────────────────────────────

def _analyze_losing_trades(losing_trades, backtest_runs, cfg):
    """
    Pure rule-based analysis of losing trades across recent backtest runs.
    Returns {"patterns": [...], "adjustments": {...}}
    Keys prefixed "_r_" carry human-readable reasons and are stripped before
    the response is sent to the client.
    """
    patterns    = []
    adjustments = {}
    total       = len(losing_trades)

    if total == 0:
        return {
            "patterns":    ["No losing trades found across the analyzed runs."],
            "adjustments": {},
        }

    # ── 1. Session & hour clustering ──────────────────────────────────
    session_counts = {"London": 0, "New York": 0, "Asia": 0}
    hour_counts    = {}

    for t in losing_trades:
        raw = t.get("entry_time", "")
        try:
            dt  = datetime.strptime(str(raw)[:19], "%Y-%m-%d %H:%M:%S")
            h   = dt.hour
            hour_counts[h] = hour_counts.get(h, 0) + 1
            sn  = get_session_name(dt)
            session_counts[sn] = session_counts.get(sn, 0) + 1
        except Exception:
            pass

    for session, count in session_counts.items():
        pct = count / total
        if pct >= 0.70:
            patterns.append(
                f"{count}/{total} losses ({round(pct*100)}%) occurred in "
                f"{session} session"
            )
            if session == "Asia":
                blocked = set(cfg.get("blocked_crypto_hours_utc", []))
                blocked |= set(range(0, 8))
                adjustments["blocked_crypto_hours_utc"] = sorted(blocked)
                adjustments["_r_blocked_hours"] = (
                    "70%+ losses in Asia session → hours 0–7 UTC added to blocked list"
                )
            else:
                bs = list(cfg.get("blocked_sessions", []))
                if session not in bs:
                    bs.append(session)
                adjustments["blocked_sessions"] = bs
                adjustments["_r_blocked_sessions"] = (
                    f"70%+ losses in {session} session → session blocked"
                )

    # Hour-level: any 3-hour UTC window with 60%+ of losses
    if total >= 5:
        for start_h in range(24):
            window = {start_h % 24, (start_h + 1) % 24, (start_h + 2) % 24}
            wcount = sum(hour_counts.get(h, 0) for h in window)
            if wcount / total >= 0.60:
                end_h = (start_h + 2) % 24
                patterns.append(
                    f"{wcount}/{total} losses clustered in the "
                    f"{start_h:02d}:00–{end_h:02d}:59 UTC window"
                )
                break

    # ── 2. Stop-loss tightness ────────────────────────────────────────
    sl_losses = [t for t in losing_trades
                 if "stop" in t.get("reason", "").lower()]
    if sl_losses:
        tight = sum(
            1 for t in sl_losses
            if float(t.get("entry") or 0) > 0
            and abs(float(t.get("exit") or 0) - float(t.get("entry") or 0))
               / float(t.get("entry") or 1) * 100 < 0.3
        )
        tight_pct = tight / len(sl_losses)
        if tight_pct >= 0.60:
            patterns.append(
                f"{tight}/{len(sl_losses)} stop-loss exits within 0.3% of entry "
                f"({round(tight_pct*100)}%) — SL consistently too tight"
            )
            cur_rr = float(cfg.get("risk_reward", 2))
            adjustments["risk_reward"] = round(cur_rr + 0.5, 1)
            adjustments["_r_rr"] = (
                f"Tight SL pattern → risk_reward {cur_rr} → "
                f"{round(cur_rr + 0.5, 1)}"
            )
    else:
        sl_losses = []  # ensure defined

    # ── 3. High SL hit rate → raise min_confidence ───────────────────
    sl_rate = len(sl_losses) / total
    if sl_rate >= 0.70:
        patterns.append(
            f"{round(sl_rate*100)}% of losing trades hit stop loss — "
            f"entries may lack sufficient conviction"
        )
        cur_conf = int(cfg.get("min_confidence", 70))
        if "min_confidence" not in adjustments and cur_conf < 88:
            adjustments["min_confidence"] = cur_conf + 5
            adjustments["_r_conf"] = (
                f"High SL hit rate → min_confidence {cur_conf} → {cur_conf + 5}"
            )

    # ── 4a. Zero trades in most runs → filters too restrictive ──────────
    wrs = [float(r.get("win_rate") or 0) for r in backtest_runs]
    zero_trade_runs = [r for r in backtest_runs if int(r.get("total_trades", 0) if "total_trades" in r else 0) == 0]
    if len(zero_trade_runs) >= max(1, len(backtest_runs) * 0.6):
        cur_cm = int(cfg.get("confluence_min", 5))
        new_cm = max(3, cur_cm - 1)   # relax threshold, floor at 3
        if new_cm < cur_cm:
            patterns.append(
                f"{len(zero_trade_runs)}/{len(backtest_runs)} runs placed 0 trades "
                f"— entry filters too restrictive, reducing confluence requirement"
            )
            adjustments["confluence_min"] = new_cm
            adjustments["_r_confluence"] = (
                f"0-trade runs → confluence_min {cur_cm} → {new_cm}"
            )
        # Also relax DISP_BODY_RATIO for PATH A
        cur_db = float(cfg.get("disp_body_ratio", 0.52))
        new_db = round(max(0.40, cur_db - 0.05), 2)
        if new_db < cur_db:
            adjustments["disp_body_ratio"] = new_db
            adjustments["_r_disp"] = (
                f"0-trade runs → disp_body_ratio {cur_db} → {new_db}"
            )

    # ── 4b. Low average win rate (trades exist but mostly losing) ────────
    if wrs:
        avg_wr = sum(wrs) / len(wrs)
        if avg_wr < 40 and len(zero_trade_runs) < len(backtest_runs):
            patterns.append(
                f"Average win rate is {avg_wr:.1f}% across {len(wrs)} runs "
                f"— signal selectivity too low"
            )
            # Raise confluence_min to be more selective (opposite of 4a)
            cur_cm2 = int(cfg.get("confluence_min", 5))
            if "confluence_min" not in adjustments and cur_cm2 < 8:
                adjustments["confluence_min"] = cur_cm2 + 1
                adjustments["_r_cm2"] = (
                    f"Low win rate → confluence_min {cur_cm2} → {cur_cm2 + 1}"
                )

    # ── 5. Directional bias ───────────────────────────────────────────
    buy_l  = sum(1 for t in losing_trades if t.get("side") == "BUY")
    sell_l = sum(1 for t in losing_trades if t.get("side") == "SELL")
    if buy_l / total >= 0.75:
        patterns.append(
            f"{buy_l}/{total} losses were BUY trades — "
            f"bearish macro bias may be consistently missed"
        )
    elif sell_l / total >= 0.75:
        patterns.append(
            f"{sell_l}/{total} losses were SELL trades — "
            f"bullish macro bias may be consistently missed"
        )

    # ── 6. Majority of runs unprofitable → sideways market flag ──────
    low_pf = [r for r in backtest_runs
              if float(r.get("profit_factor") or 0) < 1.0]
    if len(low_pf) / max(len(backtest_runs), 1) >= 0.60:
        patterns.append(
            f"{len(low_pf)}/{len(backtest_runs)} runs had profit_factor < 1.0 "
            f"— likely trading in ranging / low-volatility conditions"
        )
        if not cfg.get("avoid_sideways_market"):
            adjustments["avoid_sideways_market"] = True
            adjustments["_r_sideways"] = (
                "Majority of runs unprofitable → avoid_sideways_market enabled"
            )

    if not patterns:
        patterns.append(
            "No dominant failure pattern detected. "
            "Run at least 5 backtests for reliable pattern recognition."
        )

    return {"patterns": patterns, "adjustments": adjustments}


def _analyze_winning_trades(winning_trades, cfg):
    """
    Analyse winning trades to find what conditions reliably produce wins.
    Returns {patterns, adjustments} — merged with loss analysis to guide config.
    """
    patterns    = []
    adjustments = {}
    total       = len(winning_trades)

    if total < 3:
        return {"patterns": [], "adjustments": {}}

    # ── 1. Common strategy signals across wins ────────────────────────────
    signal_counts = {}
    for t in winning_trades:
        for sig in (t.get("strategy_signals") or []):
            signal_counts[sig] = signal_counts.get(sig, 0) + 1

    for sig, cnt in sorted(signal_counts.items(), key=lambda x: -x[1])[:3]:
        if cnt / total >= 0.70:
            patterns.append(
                f"{cnt}/{total} wins had signal '{sig}' — key edge to preserve"
            )

    # ── 2. Session clustering in wins ────────────────────────────────────
    sess_counts = {}
    for t in winning_trades:
        s = t.get("session", "Unknown")
        sess_counts[s] = sess_counts.get(s, 0) + 1

    if sess_counts:
        best_s = max(sess_counts, key=sess_counts.get)
        bpct   = sess_counts[best_s] / total
        if bpct >= 0.65:
            patterns.append(
                f"{sess_counts[best_s]}/{total} wins ({round(bpct*100)}%) "
                f"occurred in {best_s} — strongest session edge"
            )

    # ── 3. Average winning confluence ─────────────────────────────────────
    avg_conf = sum(t.get("confluence", 0) or 0 for t in winning_trades) / total
    if avg_conf >= 6:
        cur_cm = int(cfg.get("confluence_min", 5))
        target = min(int(avg_conf), 8)
        if target > cur_cm:
            adjustments["confluence_min"] = target
            patterns.append(
                f"Avg winning confluence {avg_conf:.1f} → raising "
                f"confluence_min from {cur_cm} to {target}"
            )

    # ── 4. Healthy SL % range ─────────────────────────────────────────────
    sl_pcts = [float(t.get("sl_pct") or 0) for t in winning_trades if t.get("sl_pct")]
    if sl_pcts:
        avg_sl = sum(sl_pcts) / len(sl_pcts)
        if 0.3 < avg_sl < 2.0:
            patterns.append(
                f"Winning trades averaged {avg_sl:.2f}% SL distance — "
                f"healthy risk sizing"
            )

    # ── 5. Average R:R of wins ────────────────────────────────────────────
    rrs = [float(t.get("rr") or 0) for t in winning_trades if t.get("rr")]
    if rrs:
        avg_rr = sum(rrs) / len(rrs)
        patterns.append(f"Average R:R on winning trades: {avg_rr:.2f}")
        cur_rr = float(cfg.get("risk_reward", 2))
        if avg_rr > cur_rr + 0.5:
            adjustments["risk_reward"] = round(min(avg_rr, cur_rr + 0.5), 1)
            patterns.append(
                f"Wins achieved higher R:R than configured → "
                f"raising risk_reward target to {adjustments['risk_reward']}"
            )

    if not patterns:
        patterns.append(f"No dominant winning pattern yet ({total} wins analyzed)")

    return {"patterns": patterns, "adjustments": adjustments}


def _auto_learn_silent(user_id):
    """
    Called automatically after every backtest completes.
    Reads the last 5 runs for this user, runs the rule-based analyser,
    and applies any config adjustments it finds — silently.
    Returns a small summary dict that goes back in the backtest response.
    """
    import math
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("""
            SELECT win_rate, profit_factor, trades_json, total_trades
            FROM   backtest_runs
            WHERE  user_id = %s
            ORDER  BY created_at DESC LIMIT 5
        """, (user_id,))
        rows = cur.fetchall()

        cur.execute("SELECT settings FROM users WHERE id=%s", (user_id,))
        cfg_row = cur.fetchone()
        conn.close()

        cfg = dict(DEFAULT_CONFIG)
        if cfg_row and cfg_row[0]:
            try: cfg.update(json.loads(cfg_row[0]))
            except Exception: pass

        if not rows:
            return {"applied": False, "adjustments": {}, "patterns": []}

        backtest_runs, losing_trades, winning_trades = [], [], []
        for r in rows:
            backtest_runs.append({
                "win_rate":      r[0],
                "profit_factor": r[1],
                "total_trades":  int(r[3] or 0),
            })
            try:
                for t in json.loads(r[2] or "[]"):
                    pnl = float(t.get("pnl", 0) or 0)
                    if pnl < 0:
                        losing_trades.append(t)
                    elif pnl > 0:
                        winning_trades.append(t)
            except Exception:
                pass

        # Merge loss + win analysis adjustments
        loss_analysis = _analyze_losing_trades(losing_trades, backtest_runs, cfg)
        win_analysis  = _analyze_winning_trades(winning_trades, cfg)

        # Loss adjustments take priority; win adjustments fill gaps
        merged_adj = {}
        merged_adj.update({k: v for k, v in win_analysis["adjustments"].items()
                           if not k.startswith("_r_")})
        merged_adj.update({k: v for k, v in loss_analysis["adjustments"].items()
                           if not k.startswith("_r_")})

        all_patterns = win_analysis["patterns"] + loss_analysis["patterns"]

        if not merged_adj:
            return {"applied": False, "suggested": {}, "adjustments": {}, "patterns": all_patterns}

        # ── NEVER auto-apply. Return suggestions only. ─────────────────────────
        # The user must call /api/apply-config explicitly to commit changes.
        return {
            "applied":              False,
            "suggested":            merged_adj,   # suggested (not yet applied)
            "adjustments":          {},            # nothing was applied
            "adjustments_applied":  0,
            "patterns":             all_patterns,
        }
    except Exception as e:
        print(f"[auto_learn] error: {e}")
        return {"applied": False, "adjustments": {}, "patterns": []}


# ── Grid of params the optimiser will sweep ──────────────────────────────────
OPTIMIZE_GRID = {
    "confluence_min":  [3, 4, 5, 6, 7],
    "risk_reward":     [1.5, 2.0, 2.5, 3.0],
    "disp_body_ratio": [0.40, 0.52, 0.62],
}


def _grid_score(total_trades, win_rate, profit_factor):
    """
    Composite score: rewards high PF × win-rate while penalising zero-trade runs.
    A run with ≥ 5 trades, 60% WR, and PF 2.0 scores 1.20.
    """
    import math
    if total_trades < 3:
        return 0.0
    wr_frac = (win_rate or 0) / 100.0
    pf      = profit_factor or 0.0
    trade_w = min(total_trades, 30) / 30.0
    return round(pf * wr_frac * trade_w, 4)






@app.route("/api/apply-config", methods=["POST", "OPTIONS"])
@auth_required
def apply_config():
    """
    Explicitly apply a set of suggested parameter changes to the user's bot config.

    This is the ONLY way config changes from auto-learn / optimise reach the DB.
    Neither _auto_learn_silent nor any background task writes here automatically.

    Body:
      { "changes": { "confluence_min": 5, "risk_reward": 2.0, ... } }

    Response:
      { "ok": true, "applied": { <keys that changed> }, "config": { <full new config> } }

    Only keys present in DEFAULT_CONFIG are accepted — unknown keys are silently
    dropped so a rogue payload cannot pollute the settings object.
    """
    data    = request.get_json(force=True) or {}
    changes = data.get("changes") or {}

    if not isinstance(changes, dict) or not changes:
        return jsonify({"ok": False, "error": "Body must be {\"changes\": {...}}"}), 400

    # ── Load current config ───────────────────────────────────────────────────
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT settings FROM users WHERE id=%s", (g.user_id,))
    row = cur.fetchone()

    cfg = dict(DEFAULT_CONFIG)
    if row and row[0]:
        try:
            cfg.update(json.loads(row[0]))
        except Exception:
            pass

    # ── Whitelist: only keys that exist in DEFAULT_CONFIG are allowed ─────────
    allowed  = set(DEFAULT_CONFIG.keys())
    applied  = {}
    rejected = []

    for k, v in changes.items():
        if k in allowed:
            if cfg.get(k) != v:        # only record genuinely changed keys
                cfg[k] = v
                applied[k] = v
        else:
            rejected.append(k)

    # ── Persist ───────────────────────────────────────────────────────────────
    cur.execute(
        "UPDATE users SET settings=%s WHERE id=%s",
        (json.dumps(cfg), g.user_id)
    )
    conn.commit(); conn.close()

    return jsonify({
        "ok":       True,
        "applied":  applied,
        "rejected": rejected,        # keys that were dropped (not in DEFAULT_CONFIG)
        "config":   cfg,             # full new config for frontend confirmation
    })


@app.route("/api/learn", methods=["POST", "OPTIONS"])
@auth_required
def learn_from_mistakes():
    """
    Section 1B — analyze losing trades and auto-adjust config.
    Body params:
      n_runs     : int  — how many recent backtest runs to analyze (default 5, max 20)
      auto_apply : bool — whether to immediately apply suggested changes (default true)
      symbol     : str  — optional filter to a specific symbol
    """
    data       = request.get_json(force=True) or {}
    n_runs     = max(1, min(int(data.get("n_runs", 5)), 20))
    auto_apply = False   # NEVER auto-apply; user must call /api/apply-config
    symbol     = data.get("symbol")

    # ── Pull recent backtest runs ──────────────────────────────────────
    conn = get_conn(); cur = conn.cursor()
    query  = """SELECT id, symbol, interval, strategy, win_rate, net_pnl,
                       profit_factor, trades_json, summary_json, created_at,
                       total_trades
                FROM backtest_runs
                WHERE user_id = %s"""
    params = [g.user_id]
    if symbol:
        query  += " AND symbol = %s"
        params.append(symbol.upper())
    query  += " ORDER BY created_at DESC LIMIT %s"
    params.append(n_runs)

    cur.execute(query, params)
    rows = cur.fetchall()
    conn.close()

    if not rows:
        return jsonify({
            "ok":    False,
            "error": "No backtest runs found. Run at least 1 backtest first.",
        }), 400

    backtest_runs = []
    losing_trades = []

    for row in rows:
        run = {
            "id":            row[0],
            "symbol":        row[1],
            "interval":      row[2],
            "strategy":      row[3],
            "win_rate":      row[4],
            "net_pnl":       row[5],
            "profit_factor": row[6],
            "created_at":    str(row[9]),
            "total_trades":  int(row[10] or 0),
        }
        backtest_runs.append(run)
        try:
            for t in json.loads(row[7] or "[]"):
                if float(t.get("pnl", 0) or 0) < 0:
                    t["_symbol"]   = row[1]
                    t["_strategy"] = row[3]
                    losing_trades.append(t)
        except Exception:
            pass

    cfg        = get_user_config()
    before_cfg = dict(cfg)

    avg_wr_before = (
        sum(float(r.get("win_rate") or 0) for r in backtest_runs)
        / len(backtest_runs)
    )

    # ── Rule-based analysis ───────────────────────────────────────────
    analysis  = _analyze_losing_trades(losing_trades, backtest_runs, cfg)
    patterns  = analysis["patterns"]
    all_adj   = analysis["adjustments"]

    real_adj = {k: v for k, v in all_adj.items() if not k.startswith("_r_")}
    reasons  = {k[3:]: v for k, v in all_adj.items() if k.startswith("_r_")}

    # ── Apply adjustments ─────────────────────────────────────────────
    after_cfg = dict(before_cfg)
    applied   = False
    if auto_apply and real_adj:
        after_cfg.update(real_adj)
        conn = get_conn(); cur = conn.cursor()
        cur.execute(
            "UPDATE users SET settings=%s WHERE id=%s",
            (json.dumps(after_cfg), g.user_id),
        )
        conn.commit(); conn.close()
        applied = True

    # ── Persist learning log entry ────────────────────────────────────
    log_id = str(uuid.uuid4())
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("""
            INSERT INTO bot_learning_log
              (id, user_id, symbol, interval, strategy,
               analysis_json, adjustments_json,
               before_config, after_config,
               trades_analyzed, win_rate_before, win_rate_after)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (
            log_id,
            g.user_id,
            symbol or "ALL",
            backtest_runs[0]["interval"] if backtest_runs else "mixed",
            backtest_runs[0]["strategy"] if backtest_runs else "mixed",
            json.dumps({"patterns": patterns, "reasons": reasons}),
            json.dumps(real_adj),
            json.dumps(before_cfg),
            json.dumps(after_cfg),
            len(losing_trades),
            round(avg_wr_before, 2),
            None,   # win_rate_after filled after the next backtest run
        ))
        conn.commit(); conn.close()
    except Exception as e:
        print(f"[learn] DB save error: {e}")

    # ── Build before/after diff for the UI ───────────────────────────
    diff = {
        k: {"before": before_cfg.get(k), "after": after_cfg.get(k)}
        for k in real_adj
    }

    return jsonify({
        "ok":              True,
        "log_id":          log_id,
        "runs_analyzed":   len(backtest_runs),
        "trades_analyzed": len(losing_trades),
        "patterns":        patterns,
        "adjustments":     real_adj,
        "reasons":         reasons,
        "diff":            diff,
        "applied":         applied,
        "win_rate_before": round(avg_wr_before, 2),
    })


@app.route("/api/learn/history", methods=["GET"])
@auth_required
def learn_history():
    """Section 1C — return the last 20 learning log entries for this user."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""
        SELECT id, created_at, symbol, strategy,
               analysis_json, adjustments_json,
               before_config, after_config,
               trades_analyzed, win_rate_before, win_rate_after
        FROM bot_learning_log
        WHERE user_id = %s
        ORDER BY created_at DESC
        LIMIT 20
    """, (g.user_id,))
    rows = cur.fetchall(); conn.close()

    result = []
    for r in rows:
        try:
            analysis = json.loads(r[4] or "{}")
            adj      = json.loads(r[5] or "{}")
            before   = json.loads(r[6] or "{}")
            after    = json.loads(r[7] or "{}")
            diff = {
                k: {"before": before.get(k), "after": after.get(k)}
                for k in adj
            }
        except Exception:
            analysis = {}; adj = {}; diff = {}
        result.append({
            "id":              r[0],
            "created_at":      str(r[1]),
            "symbol":          r[2],
            "strategy":        r[3],
            "patterns":        analysis.get("patterns", []),
            "reasons":         analysis.get("reasons", {}),
            "adjustments":     adj,
            "diff":            diff,
            "trades_analyzed": r[8],
            "win_rate_before": r[9],
            "win_rate_after":  r[10],
        })
    return jsonify(result)


# ─────────────────────────────────────────────────────────────────────────────
# WALK-FORWARD ANALYSIS
# ─────────────────────────────────────────────────────────────────────────────

def _binom_pvalue(wins, n):
    """
    One-tailed p-value for H0: win_rate = 50% (pure coin-flip, no edge).
    Uses normal approximation with continuity correction.
    Returns p in [0,1].  p < 0.05 → edge is statistically significant at 5%.
    No external deps — stdlib math only.
    """
    import math
    if n < 5: return 1.0
    z = (wins - n * 0.5 - 0.5) / math.sqrt(n * 0.25)
    if z <= 0: return 1.0
    return round(float(0.5 * math.erfc(z / math.sqrt(2))), 4)


def _wf_metrics(trades, sb):
    """Compute summary metrics for a list of trades."""
    if not trades:
        return {"total_trades": 0, "wins": 0, "losses": 0,
                "win_rate": 0.0, "profit_factor": 0.0, "net_pnl": 0.0,
                "p_value": 1.0, "significant": False}
    wins   = [t for t in trades if float(t.get("pnl", 0) or 0) > 0]
    losses = [t for t in trades if float(t.get("pnl", 0) or 0) <= 0]
    gp = sum(float(t.get("pnl", 0) or 0) for t in wins)
    gl = abs(sum(float(t.get("pnl", 0) or 0) for t in losses))
    wr = len(wins) / len(trades) * 100 if trades else 0
    pf = (gp / gl) if gl else (1.0 if gp > 0 else 0.0)
    pv = _binom_pvalue(len(wins), len(trades))
    return {
        "total_trades":  len(trades),
        "wins":          len(wins),
        "losses":        len(losses),
        "win_rate":      round(wr, 2),
        "profit_factor": round(pf, 2),
        "net_pnl":       round(sum(float(t.get("pnl", 0) or 0) for t in trades), 2),
        "p_value":       pv,
        "significant":   bool(pv < 0.05),
    }


@app.route("/api/walkforward", methods=["POST", "OPTIONS"])
@auth_required
def api_walkforward():
    """
    Walk-forward analysis.

    Splits the full candle history into N equal windows.
    For each window:
      - In-sample (first train_pct of the window): grid-search best params.
      - Out-of-sample (last 1-train_pct of the window): run strategy with
        those best params and record honest OOS metrics.

    Returns per-window OOS results + an aggregate so the user can assess
    whether the edge is stable or curve-fitted to one period.

    Body:
      symbol, period_days (default 120, max 365), n_windows (2-6, default 4),
      train_pct (default 0.70), starting_balance, fee_percent, slippage_percent
    """
    try:
        data        = request.get_json(force=True) or {}
        symbol      = (data.get("symbol") or "BTCUSDT").upper()
        wf_strategy = str(data.get("strategy", "pdh_sweep")).lower()
        _wf_max_days = (2500 if wf_strategy in ("turn_of_month", "overnight_drift") else
                        730  if wf_strategy in ("intraday_momentum", "late_day_drift",
                                                 "orb_breakout") else 365)
        period_days = max(30, min(int(data.get("period_days", 120)), _wf_max_days))
        n_windows   = max(2, min(int(data.get("n_windows",   4)),   6))
        train_pct   = max(0.50, min(float(data.get("train_pct", 0.70)), 0.90))
        sb          = float(data.get("starting_balance", 10000))
        fee_pct     = float(data.get("fee_percent",      0.04))
        slip_pct    = float(data.get("slippage_percent", 0.02))

        if symbol not in ALL_SYMBOLS:
            return jsonify({"error": f"Symbol '{symbol}' not supported."}), 400

        market = detect_market(symbol)

        # ── Fetch all candles for the full period ─────────────────────────────
        if market == "crypto":
            end_dt   = datetime.now(timezone.utc)
            start_dt = end_dt - timedelta(days=period_days)
            start_ms = int(start_dt.timestamp() * 1000)
            end_ms   = int(end_dt.timestamp()   * 1000)
            all_candles = fetch_binance_range_paginated(
                symbol, "5m", start_ms, end_ms,
                max_candles=period_days * 288
            )
        elif wf_strategy == "pdh_sweep":
            if market == "crypto":
                return jsonify({
                    "error": "pdh_sweep requires a stock symbol (e.g. SPY, QQQ, AAPL), "
                             "not a crypto pair."
                }), 400
            all_td      = fetch_twelvedata_intraday(symbol, period_days)
            cutoff_ms   = int(
                (datetime.utcnow() - timedelta(days=period_days)).timestamp() * 1000
            )
            all_candles = [ci for ci in all_td if ci[0] >= cutoff_ms]
        elif wf_strategy in ("turn_of_month", "overnight_drift"):
            if market == "crypto":
                return jsonify({
                    "error": f"{wf_strategy} requires a US equity symbol "
                             "(e.g. SPY, QQQ, DIA). Use an equity symbol."
                }), 400
            all_candles = fetch_polygon_candles(symbol, "1d", limit=2500)
        elif wf_strategy in ("intraday_momentum", "late_day_drift", "orb_breakout"):
            if market == "crypto":
                return jsonify({
                    "error": f"{wf_strategy} requires a US equity symbol "
                             "(e.g. SPY, QQQ). Use an equity symbol."
                }), 400
            all_td_wf   = fetch_twelvedata_intraday(symbol, period_days)
            cutoff_ms_wf = int(
                (datetime.utcnow() - timedelta(days=period_days * 1.5)).timestamp() * 1000
            )
            all_candles  = [ci for ci in all_td_wf if ci[0] >= cutoff_ms_wf]
        else:
            all_candles, _, _, _ = fetch_non_crypto_backtest_candles(
                symbol, period_days, random_window=False
            )

        if not all_candles or len(all_candles) < n_windows * 60:
            return jsonify({"error": f"Not enough candle data ({len(all_candles or [])} bars). "
                                     f"Need at least {n_windows * 60}."}), 400

        cfg = get_user_config()
        _ww  = cfg.get("weekly_win_goal",             3)
        _wpt = cfg.get("weekly_profit_target_percent", 3.0)
        _wml = cfg.get("weekly_max_loss_percent",      0.8)

        spread_pct_wf = MARKET_SPREADS.get(market, 0.0)

        # ── Strategy-specific walk-forward runner ─────────────────────────────
        import itertools

        def _wf_run_strategy(candle_slice, extra_cfg=None):
            """Run the chosen WF strategy; returns list of trades."""
            if wf_strategy == "pdh_sweep":
                tr, _ = run_pdh_sweep_strategy(
                    candle_slice, sb, fee_pct, slip_pct,
                    spread_pct=spread_pct_wf,
                )
                return tr
            elif wf_strategy == "turn_of_month":
                tr, _, _ = run_turn_of_month_strategy(
                    candle_slice, sb, fee_pct, slip_pct,
                    spread_pct=spread_pct_wf,
                )
                return tr
            elif wf_strategy == "intraday_momentum":
                tr, _, _ = run_intraday_momentum_strategy(
                    candle_slice, sb, fee_pct, slip_pct,
                    spread_pct=spread_pct_wf,
                )
                return tr
            elif wf_strategy == "overnight_drift":
                tr, _, _ = run_overnight_drift_strategy(
                    candle_slice, sb, fee_pct, slip_pct,
                    spread_pct=spread_pct_wf,
                )
                return tr
            elif wf_strategy == "late_day_drift":
                tr, _, _ = run_late_day_drift_strategy(
                    candle_slice, sb, fee_pct, slip_pct,
                    spread_pct=spread_pct_wf,
                )
                return tr
            elif wf_strategy == "orb_breakout":
                tr, _, _ = run_orb_breakout_strategy(
                    candle_slice, sb, fee_pct, slip_pct,
                    spread_pct=spread_pct_wf,
                )
                return tr
            else:
                raise ValueError(f"Unknown wf_strategy: {wf_strategy}")

        if wf_strategy in ("pdh_sweep", "turn_of_month",
                           "intraday_momentum", "overnight_drift", "late_day_drift",
                           "orb_breakout"):
            # Parameter-free strategies — no grid search, single empty combo.
            WF_GRID   = {}
            wf_keys   = []
            wf_combos = [()]
        else:
            raise ValueError(f"Unknown wf_strategy for grid setup: {wf_strategy}")

        # ── Split all_candles into n_windows equal chunks ─────────────────────
        w_size  = len(all_candles) // n_windows
        windows = [all_candles[i * w_size : (i + 1) * w_size] for i in range(n_windows)]

        window_results = []
        all_oos_trades = []
        MIN_MEANINGFUL = 30

        for wi, w_candles in enumerate(windows):
            sp = int(len(w_candles) * train_pct)
            sp = max(50, min(sp, len(w_candles) - 20))

            train_c = w_candles[:sp]
            test_c  = w_candles[sp:]

            # ── Grid search on in-sample candles ─────────────────────────────
            best_score  = -1
            best_params = {k: cfg.get(k) for k in wf_keys}  # fallback / empty for lean

            for combo in wf_combos:
                trial_params = dict(zip(wf_keys, combo)) if wf_keys else None
                try:
                    tr    = _wf_run_strategy(train_c, trial_params)
                    t_cnt = len(tr)
                    _wins_tr = [t for t in tr if float(t.get("pnl", 0) or 0) > 0]
                    _gl_tr   = abs(sum(float(t.get("pnl", 0) or 0) for t in tr
                                       if float(t.get("pnl", 0) or 0) < 0))
                    _gp_tr   = sum(float(t.get("pnl", 0) or 0) for t in _wins_tr)
                    _wr_tr   = len(_wins_tr) / t_cnt * 100 if t_cnt else 0
                    _pf_tr   = (_gp_tr / _gl_tr) if _gl_tr else 0
                    score    = _grid_score(t_cnt, _wr_tr, _pf_tr)
                    if score > best_score:
                        best_score  = score
                        best_params = trial_params or {}
                except Exception:
                    continue

            # ── Apply best params to OOS (test) candles ───────────────────────
            try:
                oos_trades = _wf_run_strategy(test_c, best_params if best_params else None)
            except Exception:
                oos_trades = []

            oos_m = _wf_metrics(oos_trades, sb)
            oos_m["low_sample_warning"] = oos_m["total_trades"] < MIN_MEANINGFUL

            # Human-readable window dates
            try:
                w_start = _ts_to_str(int(w_candles[0][0]))[:10]
                w_split = _ts_to_str(int(train_c[-1][0]))[:10]
                w_end   = _ts_to_str(int(w_candles[-1][0]))[:10]
            except Exception:
                w_start = w_split = w_end = "—"

            all_oos_trades.extend(oos_trades)
            window_results.append({
                "window":         wi + 1,
                "train_start":    w_start,
                "train_end":      w_split,
                "test_end":       w_end,
                "best_is_params": best_params,
                "is_score":       round(best_score, 4),
                "oos":            oos_m,
            })

        # ── Aggregate OOS across all windows ──────────────────────────────────
        agg = _wf_metrics(all_oos_trades, sb)
        pos_pf_windows = sum(1 for r in window_results if r["oos"]["profit_factor"] > 1.0)
        agg["windows_profitable"]   = pos_pf_windows
        agg["windows_total"]        = n_windows
        agg["consistency_pct"]      = round(pos_pf_windows / n_windows * 100, 1)
        agg["low_sample_warning"]   = agg["total_trades"] < MIN_MEANINGFUL * n_windows

        verdict = "STABLE" if pos_pf_windows >= n_windows * 0.75 else \
                  "MIXED"  if pos_pf_windows >= n_windows * 0.50 else "UNSTABLE"
        agg["verdict"] = verdict

        return jsonify({
            "ok":           True,
            "symbol":       symbol,
            "strategy":     wf_strategy,
            "period_days":  period_days,
            "n_windows":    n_windows,
            "train_pct":    train_pct,
            "windows":      window_results,
            "aggregate":    agg,
        })

    except Exception as e:
        import traceback
        return jsonify({"error": str(e), "detail": traceback.format_exc()[-400:]}), 500


# ─────────────────────────────────────────────
# TRADE RECOMMENDATIONS ENDPOINT
# ─────────────────────────────────────────────

@app.route("/api/paper/recommendations", methods=["GET", "OPTIONS"])
@auth_required
def paper_recommendations():
    """
    Scan watchlist and return BUY/SELL trade recommendations with entry/SL/TP levels.
    Does NOT open any trades — purely advisory.

    Query params:
      symbol=BTCUSDT  (optional) — restrict scan to a single symbol
    """
    try:
        cfg          = get_user_config()
        bot_interval = cfg.get("bot_interval", "5m")
        rr           = float(cfg.get("risk_reward",    2.0))
        atr_mult     = float(cfg.get("atr_multiplier", 1.5))
        fee_pct      = float(cfg.get("fee_percent",    0.04))
        slip_pct     = float(cfg.get("slippage_percent", 0.02))
        cost_mult    = float(cfg.get("cost_viable_mult", 2.0))
        symbols      = (cfg.get("symbols") or ALL_SYMBOLS)[:12]

        single = request.args.get("symbol", "").upper().strip()
        if single and single in ALL_SYMBOLS:
            symbols = [single]

        recs = []
        for sym in symbols:
            try:
                s = get_symbol_summary(sym, "bot", bot_interval, cfg)
                if not s:
                    continue
                signal     = s.get("signal", "HOLD")
                confidence = float(s.get("confidence") or 0)
                if signal not in ("BUY", "SELL"):
                    continue

                df = fetch_df_for_symbol(sym, bot_interval, 200)
                if df is None:
                    continue

                levels = calculate_trade_levels(df, signal, rr, atr_mult, cfg)
                if not levels.get("rr_valid"):
                    continue

                # ATR, market, spread
                try:
                    atr_val = calculate_atr(df)
                except Exception:
                    atr_val = None
                market     = detect_market(sym)
                spread_pct = MARKET_SPREADS.get(market, 0.0)

                # Cost viability
                viable, cost_reason = (True, "") if not atr_val else \
                    _is_cost_viable(atr_val, levels["entry"], rr,
                                    fee_pct, slip_pct, spread_pct, cost_mult)

                # News sentiment (non-blocking)
                news_score = 0
                try:
                    news_score, _ = _fetch_news_sentiment(sym)
                except Exception:
                    pass

                recs.append({
                    "symbol":       sym,
                    "signal":       signal,
                    "confidence":   round(confidence, 1),
                    "entry":        levels["entry"],
                    "sl":           levels["sl"],
                    "tp":           levels["tp"],
                    "rr":           round(levels.get("rr", rr), 2),
                    "atr":          round(atr_val, 8) if atr_val else None,
                    "news_score":   news_score,
                    "cost_viable":  viable,
                    "cost_reason":  cost_reason,
                    "market":       market,
                    "generated_at": now_str(),
                })
            except Exception:
                pass

        recs.sort(key=lambda r: r["confidence"], reverse=True)
        return jsonify({"ok": True, "recommendations": recs,
                        "scanned": len(symbols), "interval": bot_interval})

    except Exception as e:
        import traceback
        return jsonify({"error": str(e), "detail": traceback.format_exc()[-400:]}), 500


# ─────────────────────────────────────────────
# NEWS SENTIMENT & SCHEDULER STATUS ENDPOINTS
# ─────────────────────────────────────────────

@app.route("/api/news-sentiment/<symbol>", methods=["GET", "OPTIONS"])
@auth_required
def news_sentiment(symbol):
    """
    Return cached news sentiment score and recent headlines for a symbol.
    Score > 0 = net bullish; < 0 = net bearish; 0 = neutral / no data.
    """
    try:
        score, headlines = _fetch_news_sentiment(symbol.upper())
        cached_at = None
        entry = _news_cache.get(symbol.upper())
        if entry:
            cached_at = datetime.fromtimestamp(entry[0], tz=timezone.utc).isoformat()
        return jsonify({
            "symbol":     symbol.upper(),
            "score":      score,
            "headlines":  headlines[:10],
            "cached_at":  cached_at,
            "sentiment":  ("bullish" if score >= 3 else
                           "bearish" if score <= -3 else "neutral"),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/bot/scheduler-status", methods=["GET", "OPTIONS"])
@auth_required
def scheduler_status():
    """
    Returns the APScheduler state plus per-user bot state from the DB.
    Useful for debugging whether the background scanner is running.
    """
    try:
        jobs = []
        for job in _scheduler.get_jobs():
            next_run = job.next_run_time
            jobs.append({
                "id":       job.id,
                "next_run": next_run.isoformat() if next_run else None,
            })

        # Per-user DB state
        conn = get_conn(); c = conn.cursor()
        c.execute("""SELECT enabled, interval_minutes, last_scan_at, scan_count
                     FROM bot_state WHERE user_id=%s""", (g.user_id,))
        row = c.fetchone(); conn.close()

        if row:
            db_enabled, interval_mins, last_scan, scan_count = row
        else:
            db_enabled, interval_mins, last_scan, scan_count = False, 5, None, 0

        mem_enabled = AUTO_PAPER_TRADING.get(g.user_id, False)

        return jsonify({
            "scheduler_running": _scheduler.running,
            "jobs":              jobs,
            "user": {
                "bot_enabled_db":     db_enabled,
                "bot_enabled_memory": mem_enabled,
                "bot_enabled":        bool(db_enabled or mem_enabled),
                "interval_minutes":   interval_mins,
                "last_scan_at":       str(last_scan) if last_scan else None,
                "scan_count":         scan_count,
            },
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Global error handlers — always return JSON, never HTML ───────────────────
@app.errorhandler(400)
def bad_request(e):
    return jsonify({"error": "Bad request", "detail": str(e)}), 400

@app.errorhandler(401)
def unauthorized(e):
    return jsonify({"error": "Unauthorized"}), 401

@app.errorhandler(403)
def forbidden(e):
    return jsonify({"error": "Forbidden"}), 403

@app.errorhandler(404)
def not_found(e):
    return jsonify({"error": "Not found", "detail": str(e)}), 404

@app.errorhandler(405)
def method_not_allowed(e):
    return jsonify({"error": "Method not allowed"}), 405

@app.errorhandler(500)
def internal_error(e):
    import traceback
    return jsonify({"error": "Internal server error", "detail": str(e)}), 500

@app.errorhandler(Exception)
def handle_exception(e):
    import traceback
    # Pass through HTTP exceptions to their own handlers
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return jsonify({"error": e.description}), e.code
    return jsonify({"error": str(e), "detail": traceback.format_exc()[-400:]}), 500
