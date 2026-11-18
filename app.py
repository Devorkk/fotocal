import os
import re
import socket
import threading

from flask import Flask, g, jsonify, request, send_from_directory

BASE = os.path.dirname(os.path.abspath(__file__))


def load_env():
    """Lee .env sin dependencias extra."""
    path = os.path.join(BASE, ".env")
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            if v and not v.startswith("pega_aqui"):
                os.environ.setdefault(k.strip(), v)


load_env()

import db  # noqa: E402
import gemini  # noqa: E402
import off  # noqa: E402
import ensemble  # noqa: E402

app = Flask(__name__, static_folder="static", static_url_path="")
app.config["MAX_CONTENT_LENGTH"] = 12 * 1024 * 1024
db.init()

if os.environ.get("GEMINI_API_KEY") and os.environ.get("NO_WARMUP") != "1":
    threading.Thread(target=gemini.warmup, daemon=True).start()

DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _day(value):
    if not value or not DAY_RE.match(value):
        raise ValueError("Fecha no válida")
    return value


def _totals(entries):
    t = {"calories": 0.0, "protein": 0.0, "carbs": 0.0, "fat": 0.0}
    for e in entries:
        for k in t:
            t[k] += e[k]
    return {k: round(v, 1) for k, v in t.items()}


@app.errorhandler(gemini.GeminiError)
def _gemini_error(e):
    return jsonify(error=str(e)), e.status if 400 <= e.status < 600 else 502


@app.errorhandler(ValueError)
def _value_error(e):
    return jsonify(error=str(e)), 400


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


# ---------------------------------------------------------------- acceso con PIN
PUBLIC_API = {"/api/health", "/api/auth/state", "/api/auth/setup", "/api/auth/login"}
PIN_RE = re.compile(r"^\d{4}$")


@app.before_request
def _require_login():
    """Toda la API pide el token que el móvil guarda tras meter el PIN (una vez, para siempre en ese navegador)."""
    if not request.path.startswith("/api/") or request.path in PUBLIC_API:
        return None
    user = db.user_for_token(request.headers.get("X-Token", ""))
    if not user:
        return jsonify(error="Entra con tu PIN", code="auth"), 401
    g.uid, g.user = user["id"], user
    return None


def _clean_name(v):
    name = str(v or "").strip()[:30]
    if not name:
        raise ValueError("Pon un nombre")
    return name


def _clean_pin(v):
    pin = str(v or "").strip()
    if not PIN_RE.match(pin):
        raise ValueError("El PIN son 4 números")
    return pin


@app.get("/api/auth/state")
def auth_state():
    users = db.list_users()
    return jsonify(has_users=bool(users), users=[{"id": u["id"], "name": u["name"]} for u in users])


@app.post("/api/auth/setup")
def auth_setup():
    """Primer arranque: crea el primer perfil (se queda con las comidas que ya había)."""
    if db.list_users():
        return jsonify(error="Ya hay perfiles. Entra con tu PIN."), 409
    body = request.get_json(force=True) or {}
    uid = db.create_user(_clean_name(body.get("name")), _clean_pin(body.get("pin")))
    return jsonify(token=db.new_token(uid), user={"id": uid, "name": _clean_name(body.get("name"))})


@app.post("/api/auth/login")
def auth_login():
    body = request.get_json(force=True) or {}
    uid = int(body.get("user_id") or 0)
    ok, msg = db.check_pin(uid, str(body.get("pin") or ""))
    if not ok:
        return jsonify(error=msg), 401
    user = next(u for u in db.list_users() if u["id"] == uid)
    return jsonify(token=db.new_token(uid), user={"id": uid, "name": user["name"]})


@app.post("/api/auth/logout")
def auth_logout():
    db.delete_token(request.headers.get("X-Token", ""))
    return jsonify(ok=True)


@app.get("/api/me")
def me():
    return jsonify({**g.user, "is_admin": g.uid == db.admin_id()})


def _only_admin():
    if g.uid != db.admin_id():
        return jsonify(error="Solo el administrador puede hacer esto"), 403
    return None


@app.post("/api/users")
def add_user():
    """Solo el administrador (el primer perfil) da de alta a otras personas."""
    denied = _only_admin()
    if denied:
        return denied
    body = request.get_json(force=True) or {}
    name = _clean_name(body.get("name"))
    if any(u["name"].lower() == name.lower() for u in db.list_users()):
        raise ValueError("Ya hay alguien con ese nombre")
    uid = db.create_user(name, _clean_pin(body.get("pin")))
    return jsonify(id=uid, name=name)


@app.put("/api/users/<int:uid>/pin")
def change_pin(uid):
    """El administrador pone un PIN nuevo a alguien (si se le olvidó) y lo desbloquea."""
    denied = _only_admin()
    if denied:
        return denied
    pin = _clean_pin((request.get_json(force=True) or {}).get("pin"))
    if not db.reset_pin(uid, pin):
        return jsonify(error="Esa persona no existe"), 404
    return jsonify(ok=True)


@app.get("/api/users/activity")
def users_activity():
    return jsonify(db.activity(_day(request.args.get("day"))))


@app.get("/api/day/<day>")
def get_day(day):
    entries = db.list_day(g.uid, _day(day))
    return jsonify(day=day, entries=entries, totals=_totals(entries), settings=db.get_settings(g.uid))


@app.post("/api/analyze")
def analyze():
    body = request.get_json(force=True) or {}
    day = _day(body.get("day"))
    image = body.get("image") or None
    note = (body.get("note") or "").strip()[:300] or None
    barcode = "".join(ch for ch in str(body.get("barcode") or "") if ch.isdigit())
    mode = body.get("mode")
    if not image and not note and not barcode:
        raise ValueError("Manda una foto o escribe qué has comido")
    client_id = str(body.get("client_id") or "")[:64] or None
    existing = db.get_by_client_id(g.uid, client_id)
    if existing:  # el móvil reintenta una foto que ya se guardó
        return jsonify(existing)

    # Código leído en vivo por la cámara del móvil: directo a Open Food Facts, sin IA.
    if barcode and not image:
        product = off.lookup(barcode) if off.valid_ean(barcode) else None
        if not product:
            return jsonify(error="No encuentro ese código de barras. Escanea la tabla nutricional.", code="barcode_not_found"), 422
        return jsonify(db.add_entry(g.uid, day, product, body.get("thumb"), "Open Food Facts", client_id=client_id))

    if mode == "label":
        note = ("Esta foto es la tabla nutricional del producto. Usa EXACTAMENTE sus valores. "
                "Si aparece la columna por envase, usa el envase entero; si solo hay por 100 g, "
                "multiplica por el peso del envase si se ve, y si no, usa 100 g. "
                "En name pon el nombre del producto si se ve en el envase; si no, \"Producto envasado\". " + (note or ""))
    mime = "image/jpeg"
    if image and image.startswith("data:"):
        header, image = image.split(",", 1)
        mime = header[5:].split(";")[0] or mime
    if not os.environ.get("GEMINI_API_KEY"):
        load_env()  # por si acabas de pegar la key en .env: no hace falta reiniciar
    result, model = ensemble.analyze(image, mime, note, patient=(mode == "label"))
    code = result.pop("barcode", "")
    from_label = result.pop("from_label", False)
    if off.valid_ean(code) and not from_label:  # si leyó la tabla de tu envase, esa manda
        product = off.lookup(code)
        if product:  # producto exacto por código de barras: mejor que la estimación
            result, model = product, "Open Food Facts"
        elif result["name"].lower().startswith("no es comida"):
            return jsonify(error="No encuentro ese código de barras. Escanea la tabla nutricional.", code="barcode_not_found"), 422
    elif mode == "barcode" and result["name"].lower().startswith("no es comida"):
        return jsonify(error="No consigo leer el código. Acércate un poco o escanea la tabla nutricional.", code="barcode_not_found"), 422
    if result["name"].lower().startswith("no es comida"):
        return jsonify(error="No veo comida en la foto. Repite la foto o escribe qué es."), 422
    entry = db.add_entry(g.uid, day, result, body.get("thumb"), model, client_id=client_id)
    return jsonify(entry)


def _num(v, lo, hi):
    try:
        return max(lo, min(hi, round(float(v), 1)))
    except (TypeError, ValueError):
        return lo


def _clean_ingredients(raw):
    out = []
    for i in (raw or [])[:20]:
        if not isinstance(i, dict) or not str(i.get("name", "")).strip():
            continue
        out.append({
            "name": str(i["name"]).strip()[:40],
            "unit": "ml" if i.get("unit") == "ml" else "g",
            "amount": _num(i.get("amount"), 0, 5000),
            **{k: _num(i.get(k), 0, 1000) for k in ("kcal", "protein", "carbs", "fat")},
        })
    return out


def _preset_totals(name, ingredients):
    tot = {"name": name, "calories": 0.0, "protein": 0.0, "carbs": 0.0, "fat": 0.0, "items": []}
    for i in ingredients:
        f = i["amount"] / 100
        tot["calories"] += i["kcal"] * f
        tot["protein"] += i["protein"] * f
        tot["carbs"] += i["carbs"] * f
        tot["fat"] += i["fat"] * f
        if i["amount"] > 0:
            tot["items"].append({"name": i["name"], "grams": i["amount"], "unit": i["unit"], "calories": round(i["kcal"] * f)})
    for k in ("calories", "protein", "carbs", "fat"):
        tot[k] = round(tot[k], 1)
    return tot


@app.get("/api/presets")
def presets():
    return jsonify(db.list_presets(g.uid))


@app.post("/api/presets")
@app.put("/api/presets/<int:pid>")
def save_preset(pid=None):
    body = request.get_json(force=True) or {}
    name = str(body.get("name") or "Habitual").strip()[:40]
    icon = str(body.get("icon") or "🥤")[:4]
    return jsonify(db.save_preset(g.uid, pid, name, icon, _clean_ingredients(body.get("ingredients"))))


@app.delete("/api/presets/<int:pid>")
def delete_preset(pid):
    db.delete_preset(g.uid, pid)
    return jsonify(ok=True)


@app.post("/api/presets/<int:pid>/log")
def log_preset(pid):
    """Apunta un habitual. Se pueden mandar cantidades/extras solo para hoy, o guardarlos (save=true)."""
    body = request.get_json(force=True) or {}
    preset = db.get_preset(g.uid, pid)
    if not preset:
        return jsonify(error="No existe"), 404
    ingredients = preset["ingredients"]
    if body.get("ingredients") is not None:
        ingredients = _clean_ingredients(body["ingredients"])
        if body.get("save"):
            db.save_preset(g.uid, pid, preset["name"], preset["icon"], ingredients)
    entry = db.add_entry(g.uid, _day(body.get("day")), _preset_totals(preset["name"], ingredients), None, "habitual", preset["icon"])
    return jsonify(entry)


@app.post("/api/ingredient")
def ingredient():
    """Valores por 100 g/ml de un ingrediente: por nombre o con foto de la etiqueta."""
    body = request.get_json(force=True) or {}
    name = (body.get("name") or "").strip()[:80] or None
    image = body.get("image") or None
    if not name and not image:
        raise ValueError("Escribe el ingrediente o hazle foto a la etiqueta")
    mime = "image/jpeg"
    if image and image.startswith("data:"):
        header, image = image.split(",", 1)
        mime = header[5:].split(";")[0] or mime
    if not os.environ.get("GEMINI_API_KEY"):
        load_env()
    result, _model = gemini.ingredient(name, image, mime)
    return jsonify(result)


def _split_image(image):
    mime = "image/jpeg"
    if image and image.startswith("data:"):
        header, image = image.split(",", 1)
        mime = header[5:].split(";")[0] or mime
    return image, mime


@app.post("/api/entries/<int:entry_id>/reanalyze")
def reanalyze(entry_id):
    """Recalcula una comida con una descripción ("es una empanada de atún", "coca-cola zero")."""
    body = request.get_json(force=True) or {}
    entry = db.get_entry(g.uid, entry_id)
    if not entry:
        return jsonify(error="No existe"), 404
    note = (body.get("note") or "").strip()[:300]
    if not note:
        raise ValueError("Escribe qué es")
    # Usa la foto grande si el móvil aún la tiene; si no, la miniatura guardada.
    image, mime = _split_image(body.get("image") or entry.get("thumb"))
    if not os.environ.get("GEMINI_API_KEY"):
        load_env()
    result, model = ensemble.analyze(image, mime, note, patient="tabla nutricional" in note.lower())
    return jsonify(db.update_entry(g.uid, entry_id, result, model))


@app.patch("/api/entries/<int:entry_id>")
def set_portion(entry_id):
    portion = float((request.get_json(force=True) or {}).get("portion", 1))
    if not 0.1 <= portion <= 5:
        raise ValueError("Ración fuera de rango")
    entry = db.set_portion(g.uid, entry_id, portion)
    return (jsonify(entry), 200) if entry else (jsonify(error="No existe"), 404)


@app.delete("/api/entries/<int:entry_id>")
def delete(entry_id):
    db.delete_entry(g.uid, entry_id)
    return jsonify(ok=True)


@app.get("/api/settings")
def get_settings():
    return jsonify(db.get_settings(g.uid))


@app.put("/api/settings")
def put_settings():
    return jsonify(db.save_settings(g.uid, request.get_json(force=True) or {}))


@app.get("/api/history")
def history():
    days = [d for d in request.args.get("days", "").split(",") if DAY_RE.match(d)][:31]
    return jsonify(db.history(g.uid, days))


@app.get("/api/health")
def health():
    return jsonify(ok=True, key=bool(os.environ.get("GEMINI_API_KEY")), db="postgres" if db.PG else "sqlite")


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def start_https(port):
    """HTTPS local con certificado casero: el móvil necesita HTTPS para abrir la cámara dentro de la web."""
    try:
        from werkzeug.serving import make_server, make_ssl_devcert
        base = os.path.join(BASE, "dev")
        if not os.path.exists(base + ".crt"):
            make_ssl_devcert(base, host=lan_ip())
        srv = make_server("0.0.0.0", port, app, threaded=True, ssl_context=(base + ".crt", base + ".key"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return True
    except Exception as e:  # sin 'cryptography' o puerto ocupado: seguimos solo con HTTP
        print(f"  (HTTPS local no disponible: {e})")
        return False


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    https_port = int(os.environ.get("HTTPS_PORT", 5443))
    ip = lan_ip()
    print(f"\n  En el PC:    http://localhost:{port}")
    if start_https(https_port):
        print(f"  En el móvil: https://{ip}:{https_port}   (misma WiFi; acepta el aviso del certificado la 1ª vez)")
    print(f"  Sin cámara integrada: http://{ip}:{port}\n")
    if not os.environ.get("GEMINI_API_KEY"):
        print("  ⚠  Falta GEMINI_API_KEY en .env\n")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
