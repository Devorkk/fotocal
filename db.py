"""Base de datos de Fotocal.
- En tu PC: SQLite (archivo data.db).
- En internet (Render): Postgres (Neon) si existe la variable DATABASE_URL.
Cada persona (perfil con PIN) tiene sus comidas, su meta y sus habituales."""
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import ssl
import threading
import time
from contextlib import contextmanager
from urllib.parse import unquote, urlparse

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.db"))

DEFAULT_SETTINGS = {
    "goal_kcal": 2600,
    "goal_protein": 160,
    "goal_carbs": 300,
    "goal_fat": 85,
}

# Batido con el que empieza cada persona nueva (valores por 100 ml / 100 g; cada uno lo ajusta a lo suyo).
DEFAULT_SHAKE = [
    {"name": "Leche entera", "unit": "ml", "amount": 400, "kcal": 63, "protein": 3.1, "carbs": 4.7, "fat": 3.6},
    {"name": "Proteína whey", "unit": "g", "amount": 30, "kcal": 390, "protein": 75, "carbs": 8, "fat": 6},
]

MAX_PIN_FAILS = 5          # tras 5 PIN mal, bloqueo temporal
LOCK_SECONDS = 10 * 60


# ================================================================ conexión (SQLite o Postgres)

if PG:
    import pg8000.dbapi as pgapi
    import pg8000.exceptions as pgexc

    _CONN_ERRORS = (pgexc.InterfaceError, OSError, ssl.SSLError)
    INTEGRITY_ERRORS = (pgapi.IntegrityError,)
else:
    _CONN_ERRORS = ()
    INTEGRITY_ERRORS = (sqlite3.IntegrityError,)

_local = threading.local()


def _pg_connect():
    u = urlparse(DATABASE_URL)
    local = u.hostname in ("localhost", "127.0.0.1")
    return pgapi.connect(
        user=unquote(u.username or ""), password=unquote(u.password or ""),
        host=u.hostname, port=u.port or 5432, database=(u.path or "/postgres").lstrip("/"),
        ssl_context=None if local else ssl.create_default_context(), timeout=20,
    )


class _Db:
    """Misma forma de usar las dos bases de datos: q() / one() / run() / insert()."""

    def __init__(self, raw):
        self.raw = raw
        self.used = False

    def _exec(self, sql, params):
        if not PG:
            return self.raw.execute(sql, params)
        sql = sql.replace("?", "%s")
        try:
            cur = self.raw.cursor()
            cur.execute(sql, tuple(params))
        except _CONN_ERRORS:
            if self.used:
                raise
            # Neon cierra las conexiones paradas: reconecta y repite (aún no habíamos hecho nada).
            _local.pg = self.raw = _pg_connect()
            cur = self.raw.cursor()
            cur.execute(sql, tuple(params))
        self.used = True
        return cur

    def q(self, sql, params=()):
        cur = self._exec(sql, params)
        if not PG:
            return [dict(r) for r in cur.fetchall()]
        if not cur.description:
            return []
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def one(self, sql, params=()):
        rows = self.q(sql, params)
        return rows[0] if rows else None

    def run(self, sql, params=()):
        return self._exec(sql, params).rowcount

    def insert(self, sql, params=()):
        if PG:
            return self.one(sql + " RETURNING id", params)["id"]
        return self._exec(sql, params).lastrowid


@contextmanager
def _conn():
    if not PG:
        raw = sqlite3.connect(DB_PATH)
        raw.row_factory = sqlite3.Row
        try:
            with raw:
                yield _Db(raw)
        finally:
            raw.close()
        return
    raw = getattr(_local, "pg", None)
    if raw is None:
        raw = _local.pg = _pg_connect()
    db = _Db(raw)
    try:
        yield db
        db.raw.commit()
    except _CONN_ERRORS:
        _local.pg = None
        raise
    except Exception:
        try:
            db.raw.rollback()
        except _CONN_ERRORS:
            _local.pg = None
        raise


# ================================================================ esquema

SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    created_at REAL NOT NULL,
    name TEXT NOT NULL,
    calories REAL NOT NULL DEFAULT 0,
    protein REAL NOT NULL DEFAULT 0,
    carbs REAL NOT NULL DEFAULT 0,
    fat REAL NOT NULL DEFAULT 0,
    items TEXT NOT NULL DEFAULT '[]',
    thumb TEXT,
    model TEXT
);
CREATE INDEX IF NOT EXISTS idx_entries_day ON entries(day);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS presets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    icon TEXT NOT NULL DEFAULT '🥤',
    ingredients TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    pin_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_seen REAL,
    fails INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tokens (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at REAL NOT NULL,
    last_seen REAL
);
"""

# En Postgres se crea ya con todas las columnas (no arrastra migraciones antiguas).
PG_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, pin_hash TEXT NOT NULL, salt TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL, last_seen DOUBLE PRECISION,
        fails INTEGER NOT NULL DEFAULT 0, locked_until DOUBLE PRECISION NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS tokens (
        token TEXT PRIMARY KEY, user_id BIGINT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL, last_seen DOUBLE PRECISION)""",
    """CREATE TABLE IF NOT EXISTS entries (
        id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL DEFAULT 1, day TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL, name TEXT NOT NULL,
        calories DOUBLE PRECISION NOT NULL DEFAULT 0, protein DOUBLE PRECISION NOT NULL DEFAULT 0,
        carbs DOUBLE PRECISION NOT NULL DEFAULT 0, fat DOUBLE PRECISION NOT NULL DEFAULT 0,
        items TEXT NOT NULL DEFAULT '[]', thumb TEXT, model TEXT, icon TEXT, client_id TEXT,
        portion DOUBLE PRECISION NOT NULL DEFAULT 1)""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_client ON entries(client_id)",
    "CREATE INDEX IF NOT EXISTS idx_entries_user_day ON entries(user_id, day)",
    "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS presets (
        id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL DEFAULT 1, name TEXT NOT NULL,
        icon TEXT NOT NULL DEFAULT '🥤', ingredients TEXT NOT NULL DEFAULT '[]')""",
]


def _cols(c, table):
    return [r["name"] for r in c.q(f"PRAGMA table_info({table})")]


def init():
    if PG:
        with _conn() as c:
            for stmt in PG_SCHEMA:
                c.run(stmt)
        return
    with _conn() as c:
        c.raw.executescript(SQLITE_SCHEMA)
        cols = _cols(c, "entries")
        if "icon" not in cols:
            c.run("ALTER TABLE entries ADD COLUMN icon TEXT")
        if "client_id" not in cols:
            # Id que genera el móvil por foto: si reintenta (app cerrada, red caída) no se duplica la comida.
            c.run("ALTER TABLE entries ADD COLUMN client_id TEXT")
        c.run("CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_client ON entries(client_id)")
        if "portion" not in cols:
            # Las columnas calories/protein/... guardan la ración base; "portion" la multiplica (½, 1, 1,5, 2).
            c.run("ALTER TABLE entries ADD COLUMN portion REAL NOT NULL DEFAULT 1")
        # Lo que había antes de los perfiles pertenece al primer perfil (id 1).
        if "user_id" not in cols:
            c.run("ALTER TABLE entries ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")
        c.run("CREATE INDEX IF NOT EXISTS idx_entries_user_day ON entries(user_id, day)")
        if "user_id" not in _cols(c, "presets"):
            c.run("ALTER TABLE presets ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")
        # Reparación: entradas infladas por el antiguo ×2 acumulativo. Se vuelve a la suma de sus ingredientes.
        for r in c.q("SELECT id, calories, items FROM entries WHERE calories > 20000"):
            original = sum(float(i.get("calories") or 0) for i in json.loads(r["items"] or "[]"))
            if original > 0:
                f = original / r["calories"]
                c.run("UPDATE entries SET calories = calories * ?, protein = protein * ?, carbs = carbs * ?, "
                      "fat = fat * ?, portion = 1 WHERE id = ?", (f, f, f, f, r["id"]))


def _row(d):
    """Devuelve la entrada con los valores ya multiplicados por la ración elegida."""
    d = dict(d)
    p = float(d.get("portion") or 1)
    d["portion"] = p
    for k in ("calories", "protein", "carbs", "fat"):
        d[k] = round(float(d[k]) * p, 1)
    items = json.loads(d.get("items") or "[]")
    if p != 1:
        items = [{**i, "grams": round((i.get("grams") or 0) * p, 1), "calories": round((i.get("calories") or 0) * p)}
                 for i in items]
    d["items"] = items
    return d


# ================================================================ personas y PIN

def _hash_pin(pin, salt):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 200_000).hex()


def list_users():
    with _conn() as c:
        return c.q("SELECT id, name, created_at, last_seen FROM users ORDER BY id")


def create_user(name, pin):
    salt = secrets.token_hex(16)
    with _conn() as c:
        uid = c.insert("INSERT INTO users(name, pin_hash, salt, created_at) VALUES(?,?,?,?)",
                       (name, _hash_pin(pin, salt), salt, time.time()))
        # Cada persona empieza con su batido de ejemplo (el primer perfil hereda los habituales que ya había).
        if not c.one("SELECT 1 AS x FROM presets WHERE user_id = ?", (uid,)):
            c.insert("INSERT INTO presets(name, icon, ingredients, user_id) VALUES(?,?,?,?)",
                     ("Mi batido", "🥤", json.dumps(DEFAULT_SHAKE, ensure_ascii=False), uid))
    return uid


def admin_id():
    """El administrador es el primer perfil que se creó."""
    with _conn() as c:
        r = c.one("SELECT MIN(id) AS id FROM users")
    return r["id"] if r else None


def reset_pin(uid, pin):
    salt = secrets.token_hex(16)
    with _conn() as c:
        n = c.run("UPDATE users SET pin_hash = ?, salt = ?, fails = 0, locked_until = 0 WHERE id = ?",
                  (_hash_pin(pin, salt), salt, uid))
    return n > 0


def check_pin(uid, pin):
    """Devuelve (ok, mensaje). Bloquea un rato tras varios fallos para que no se pueda adivinar el PIN."""
    now = time.time()
    with _conn() as c:
        u = c.one("SELECT * FROM users WHERE id = ?", (uid,))
        if not u:
            return False, "Esa persona no existe"
        if u["locked_until"] > now:
            mins = int((u["locked_until"] - now) // 60) + 1
            return False, f"Demasiados intentos. Prueba en {mins} min."
        if hmac.compare_digest(_hash_pin(pin, u["salt"]), u["pin_hash"]):
            c.run("UPDATE users SET fails = 0, locked_until = 0 WHERE id = ?", (uid,))
            return True, ""
        fails = u["fails"] + 1
        locked = now + LOCK_SECONDS if fails >= MAX_PIN_FAILS else 0
        c.run("UPDATE users SET fails = ?, locked_until = ? WHERE id = ?", (0 if locked else fails, locked, uid))
        left = MAX_PIN_FAILS - fails
        return False, ("PIN incorrecto. Bloqueado 10 min." if locked else f"PIN incorrecto. Te quedan {left} intentos.")


def new_token(uid):
    token = secrets.token_urlsafe(32)
    with _conn() as c:
        c.run("INSERT INTO tokens(token, user_id, created_at, last_seen) VALUES(?,?,?,?)",
              (token, uid, time.time(), time.time()))
    return token


def user_for_token(token):
    """Devuelve el usuario del token y apunta su última conexión (como mucho una vez por minuto)."""
    if not token:
        return None
    now = time.time()
    with _conn() as c:
        r = c.one("SELECT u.id, u.name, u.last_seen FROM tokens t JOIN users u ON u.id = t.user_id "
                  "WHERE t.token = ?", (token,))
        if not r:
            return None
        if not r["last_seen"] or now - r["last_seen"] > 60:
            c.run("UPDATE users SET last_seen = ? WHERE id = ?", (now, r["id"]))
            c.run("UPDATE tokens SET last_seen = ? WHERE token = ?", (now, token))
    return {"id": r["id"], "name": r["name"]}


def delete_token(token):
    with _conn() as c:
        c.run("DELETE FROM tokens WHERE token = ?", (token,))


def activity(day):
    """Para la pantalla Personas: última conexión y lo apuntado hoy por cada uno."""
    with _conn() as c:
        rows = c.q(
            """SELECT u.id, u.name, u.last_seen,
                      (SELECT COUNT(*) FROM entries e WHERE e.user_id = u.id AND e.day = ?) AS meals,
                      (SELECT COALESCE(SUM(e.calories * e.portion), 0) FROM entries e
                        WHERE e.user_id = u.id AND e.day = ?) AS kcal,
                      (SELECT MAX(e.created_at) FROM entries e WHERE e.user_id = u.id) AS last_meal
               FROM users u ORDER BY COALESCE(u.last_seen, 0) DESC""",
            (day, day),
        )
    for u in rows:
        u["kcal"] = float(u["kcal"] or 0)
        u["meals"] = int(u["meals"] or 0)
        u["goal_kcal"] = get_settings(u["id"])["goal_kcal"]
    return rows


# ================================================================ meta diaria (por persona)

def get_settings(uid):
    s = dict(DEFAULT_SETTINGS)
    with _conn() as c:
        rows = {r["key"]: r["value"] for r in c.q("SELECT key, value FROM settings")}
    for k in s:
        v = rows.get(f"{uid}:{k}")
        if v is None and uid == 1:
            v = rows.get(k)  # la meta de antes de los perfiles es la del primer perfil
        if v is not None:
            s[k] = float(v)
    return s


def save_settings(uid, new):
    with _conn() as c:
        for k, v in new.items():
            if k in DEFAULT_SETTINGS:
                c.run("INSERT INTO settings(key, value) VALUES(?, ?) "
                      "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (f"{uid}:{k}", str(float(v))))
    return get_settings(uid)


# ================================================================ habituales

def list_presets(uid):
    with _conn() as c:
        rows = c.q("SELECT * FROM presets WHERE user_id = ? ORDER BY id", (uid,))
    for d in rows:
        d["ingredients"] = json.loads(d["ingredients"] or "[]")
    return rows


def get_preset(uid, pid):
    return next((p for p in list_presets(uid) if p["id"] == pid), None)


def save_preset(uid, pid, name, icon, ingredients):
    data = json.dumps(ingredients, ensure_ascii=False)
    with _conn() as c:
        if pid is None:
            pid = c.insert("INSERT INTO presets(name, icon, ingredients, user_id) VALUES(?,?,?,?)",
                           (name, icon, data, uid))
        else:
            c.run("UPDATE presets SET name = ?, icon = ?, ingredients = ? WHERE id = ? AND user_id = ?",
                  (name, icon, data, pid, uid))
    return get_preset(uid, pid)


def delete_preset(uid, pid):
    with _conn() as c:
        c.run("DELETE FROM presets WHERE id = ? AND user_id = ?", (pid, uid))


# ================================================================ comidas

def get_by_client_id(uid, client_id):
    if not client_id:
        return None
    with _conn() as c:
        r = c.one("SELECT * FROM entries WHERE client_id = ? AND user_id = ?", (client_id, uid))
    return _row(r) if r else None


def add_entry(uid, day, data, thumb, model, icon=None, client_id=None):
    try:
        with _conn() as c:
            eid = c.insert(
                "INSERT INTO entries(user_id, day, created_at, name, calories, protein, carbs, fat, items, thumb, "
                "model, icon, client_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (uid, day, time.time(), data["name"], data["calories"], data["protein"], data["carbs"], data["fat"],
                 json.dumps(data.get("items", []), ensure_ascii=False), thumb, model, icon, client_id),
            )
        return get_entry(uid, eid)
    except INTEGRITY_ERRORS:
        # Llegó dos veces la misma foto a la vez: devuelve la que ya se guardó.
        return get_by_client_id(uid, client_id)


def get_entry(uid, entry_id):
    with _conn() as c:
        r = c.one("SELECT * FROM entries WHERE id = ? AND user_id = ?", (entry_id, uid))
    return _row(r) if r else None


def update_entry(uid, entry_id, data, model):
    with _conn() as c:
        c.run("UPDATE entries SET name = ?, calories = ?, protein = ?, carbs = ?, fat = ?, items = ?, model = ? "
              "WHERE id = ? AND user_id = ?",
              (data["name"], data["calories"], data["protein"], data["carbs"], data["fat"],
               json.dumps(data.get("items", []), ensure_ascii=False), model, entry_id, uid))
    return get_entry(uid, entry_id)


def list_day(uid, day):
    with _conn() as c:
        rows = c.q("SELECT * FROM entries WHERE user_id = ? AND day = ? ORDER BY created_at DESC", (uid, day))
    return [_row(r) for r in rows]


def set_portion(uid, entry_id, portion):
    """Fija la ración (no acumula): ×2 dos veces sigue siendo ×2."""
    with _conn() as c:
        c.run("UPDATE entries SET portion = ? WHERE id = ? AND user_id = ?", (portion, entry_id, uid))
    return get_entry(uid, entry_id)


def delete_entry(uid, entry_id):
    with _conn() as c:
        c.run("DELETE FROM entries WHERE id = ? AND user_id = ?", (entry_id, uid))


def history(uid, days):
    """Totales por día para los días indicados (lista de 'YYYY-MM-DD')."""
    if not days:
        return {}
    q = ",".join("?" * len(days))
    with _conn() as c:
        rows = c.q(f"SELECT day, SUM(calories * portion) AS calories FROM entries "
                   f"WHERE user_id = ? AND day IN ({q}) GROUP BY day", [uid, *days])
    return {r["day"]: float(r["calories"] or 0) for r in rows}
