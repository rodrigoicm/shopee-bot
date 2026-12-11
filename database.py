import json
import time
from contextlib import closing
import sqlite3
from datetime import datetime, timezone, timedelta

DB_NAME = "database.db"
cuiaba_tz = timezone(timedelta(hours=-4))


def init_db():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS config (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            store TEXT,
            product_url TEXT,
            formatted_message TEXT,
            media_url TEXT,
            media_type TEXT DEFAULT 'image', -- NOVO: 'image' ou 'video'
            priority INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending',
            target_date TEXT,
            scheduled_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            category TEXT DEFAULT 'Geral'
        )
    """)

    try:
        cursor.execute("ALTER TABLE queue ADD COLUMN media_type TEXT DEFAULT 'image'")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    try:
        cursor.execute("ALTER TABLE queue ADD COLUMN category TEXT DEFAULT 'Geral'")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    cursor.execute("""CREATE TABLE IF NOT EXISTS amazon_product_cache (
        asin TEXT NOT NULL, category_slug TEXT NOT NULL,
        validated_at REAL NOT NULL, payload_json TEXT NOT NULL,
        PRIMARY KEY (asin, category_slug)
    )""")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_amazon_cache_time ON amazon_product_cache(validated_at)")
    default_configs = {
        "start_time": "08:00",
        "end_time": "22:00",
        "interval_minutes": "30",
        "is_active": "1",
        "auto_refill_enabled": "1",  # 1 = Ativado (Opção A: abastece quando a fila zera)
        "auto_refill_count": "15",  # Quantidade gerada automaticamente por lote
        "auto_keywords": "",  # Palavras-chave opcionais separadas por vírgula
    }

    # ── Configs da Amazon (defaults seguros para retrocompat) ──
    amazon_configs = {
        "amazon_product_cache_enabled": "0",
        "amazon_auto_enabled": "0",  # (A) desligado até ativar
        "mix_amazon_pct": "0",  # (A) mantém 60/40
        "amazon_bestsellers_pct": "60",  # % de DEALS dentro da Amazon (label invertido)
        "amazon_target_categories": "",
        "amazon_bestsellers_url": "https://www.amazon.com.br/gp/bestsellers",
        "amazon_deals_url": "https://www.amazon.com.br/blackfriday",
    }

    for k, v in amazon_configs.items():
        cursor.execute(
            "INSERT OR IGNORE INTO config (key, value) VALUES (?, ?)", (k, v)
        )

    for key, val in default_configs.items():
        cursor.execute(
            "INSERT OR IGNORE INTO config (key, value) VALUES (?, ?)", (key, val)
        )

    cursor.execute("DELETE FROM amazon_product_cache WHERE validated_at <= ?", (time.time() - 300,))
    cursor.execute("DELETE FROM amazon_product_cache WHERE NOT EXISTS (SELECT 1 FROM config WHERE key='amazon_product_cache_enabled' AND value='1')")
    conn.commit()
    conn.close()


def get_config(key: str) -> str:
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM config WHERE key = ?", (key,))
    row = cursor.fetchone()
    conn.close()
    return row[0] if row else ""


def update_config(key: str, value: str):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)", (key, value)
    )
    conn.commit()
    conn.close()


def is_offer_recent(
    product_url: str,
    item_id: int | str | None = None,
    days: int = 2,
    target_date: str | None = None,
) -> bool:
    """Verifica se o link ou itemId já foi adicionado nos últimos 'days' dias ou na data alvo."""
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()

    cutoff_date = (datetime.now(cuiaba_tz) - timedelta(days=days)).strftime("%Y-%m-%d")

    if target_date:
        cursor.execute(
            "SELECT product_url FROM queue WHERE target_date >= ? OR target_date = ?",
            (cutoff_date, target_date),
        )
    else:
        cursor.execute(
            "SELECT product_url FROM queue WHERE target_date >= ?",
            (cutoff_date,),
        )

    existing_urls = [row[0] for row in cursor.fetchall() if row[0]]
    conn.close()

    item_str = str(item_id) if item_id else None
    for url in existing_urls:
        if url == product_url:
            return True
        if item_str and item_str in url:
            return True

    return False


def add_to_queue(
    store: str,
    product_url: str,
    message: str,
    media_url: str = None,
    media_type: str = "image",
    priority: int = 0,
    target_date: str = None,
    category: str = "Geral",
):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    now_cuiaba = datetime.now(cuiaba_tz).strftime("%Y-%m-%d %H:%M:%S")
    if not target_date:
        target_date = datetime.now(cuiaba_tz).strftime("%Y-%m-%d")

    cursor.execute(
        """
        INSERT INTO queue (store, product_url, formatted_message, media_url, media_type, priority, status, target_date, scheduled_at, created_at, category)
        VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
    """,
        (
            store,
            product_url,
            message,
            media_url,
            media_type,
            priority,
            target_date,
            now_cuiaba,
            now_cuiaba,
            category or "Geral",
        ),
    )
    conn.commit()
    conn.close()


def get_next_pending_offer(target_date: str):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT id, store, product_url, formatted_message, media_url, priority, COALESCE(media_type, 'image')
        FROM queue
        WHERE status = 'pending' AND target_date = ?
        ORDER BY priority DESC, id ASC
        LIMIT 1
    """,
        (target_date,),
    )
    row = cursor.fetchone()
    conn.close()
    return row


def mark_offer_as_sent(offer_id: int):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("UPDATE queue SET status = 'sent' WHERE id = ?", (offer_id,))
    conn.commit()
    conn.close()


def delete_offer(offer_id: int):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM queue WHERE id = ?", (offer_id,))
    conn.commit()
    conn.close()


# Cache opcional de prévia. Não é fonte de preço para publicação.
_AMAZON_CACHE_TTL = 300


def get_amazon_cached_product(asin: str, category_slug: str) -> dict | None:
    if get_config("amazon_product_cache_enabled") != "1":
        return None
    try:
        with closing(sqlite3.connect(DB_NAME, timeout=5)) as conn, conn:
            conn.execute("DELETE FROM amazon_product_cache WHERE validated_at <= ?", (time.time() - _AMAZON_CACHE_TTL,))
            row = conn.execute("SELECT payload_json FROM amazon_product_cache WHERE asin=? AND category_slug=? AND validated_at>?", (asin, category_slug, time.time() - _AMAZON_CACHE_TTL)).fetchone()
        data = json.loads(row[0]) if row else None
        return data if isinstance(data, dict) and data.get("is_available") and data.get("current_price") else None
    except (sqlite3.Error, ValueError, TypeError):
        return None


def save_amazon_cached_product(asin: str, category_slug: str, data: dict) -> None:
    if get_config("amazon_product_cache_enabled") != "1" or not data.get("is_available") or not data.get("current_price"):
        return
    try:
        with closing(sqlite3.connect(DB_NAME, timeout=5)) as conn, conn:
            conn.execute("DELETE FROM amazon_product_cache WHERE validated_at <= ?", (time.time() - _AMAZON_CACHE_TTL,))
            conn.execute("INSERT OR REPLACE INTO amazon_product_cache VALUES (?, ?, ?, ?)", (asin, category_slug, time.time(), json.dumps(data, ensure_ascii=False)))
    except (sqlite3.Error, ValueError, TypeError):
        pass


def clear_amazon_product_cache():
    with closing(sqlite3.connect(DB_NAME, timeout=5)) as conn, conn:
        conn.execute("DELETE FROM amazon_product_cache")
