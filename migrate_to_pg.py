"""Copia los datos de tu PC (data.db) a Postgres/Neon, manteniendo perfiles, PINs, comidas, habituales y metas.
Uso:  .venv\\Scripts\\python migrate_to_pg.py "postgresql://usuario:clave@host/neondb?sslmode=require"
Solo copia si la base de datos de destino está vacía (no duplica nada)."""
import os
import sqlite3
import sys

if len(sys.argv) != 2:
    sys.exit(__doc__)
os.environ["DATABASE_URL"] = sys.argv[1]

import db  # noqa: E402  (con DATABASE_URL puesto, db usa Postgres)

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.db")
TABLES = {
    "users": ["id", "name", "pin_hash", "salt", "created_at", "last_seen", "fails", "locked_until"],
    "presets": ["id", "user_id", "name", "icon", "ingredients"],
    "settings": ["key", "value"],
    "entries": ["id", "user_id", "day", "created_at", "name", "calories", "protein", "carbs", "fat",
                "items", "thumb", "model", "icon", "client_id", "portion"],
}

db.init()
src = sqlite3.connect(SRC)
src.row_factory = sqlite3.Row
with db._conn() as c:
    if c.one("SELECT COUNT(*) AS n FROM users")["n"]:
        sys.exit("La base de datos de destino ya tiene perfiles: no copio nada para no duplicar.")
    for table, cols in TABLES.items():
        rows = src.execute(f"SELECT {', '.join(cols)} FROM {table}").fetchall()
        marks = ", ".join("?" * len(cols))
        for r in rows:
            c.run(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({marks})", tuple(r[k] for k in cols))
        if "id" in cols:  # que los próximos ids sigan después de los copiados
            c.run(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), COALESCE((SELECT MAX(id) FROM {table}), 1))")
        print(f"{table}: {len(rows)} filas copiadas")
print("Listo. Tus perfiles y PINs funcionan igual en la web.")
