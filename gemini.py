"""Cliente mínimo de Gemini (REST, sin SDK). Elige solo el mejor modelo Flash disponible para tu key."""
import json
import os
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import urllib.error
import urllib.request

API = "https://generativelanguage.googleapis.com/v1beta"

PROMPT = """Eres un nutricionista experto. Mira la foto (y/o la descripción) y estima lo que hay en el plato.
- Identifica cada alimento, estima su peso en gramos según el tamaño visual (plato, cubiertos, manos como referencia).
- Calcula calorías (kcal), proteína, carbohidratos y grasa en gramos de cada alimento y el total.
- Ten en cuenta aceites, salsas y métodos de cocción típicos (fritos suman grasa).
- Si se ve una tabla nutricional o etiqueta, léela y usa esos valores exactos (multiplica por los gramos del envase).
- Si reconoces un producto envasado de marca (Mercadona/Hacendado, Lidl, Carrefour, etc.), usa los valores
  oficiales de su etiqueta para el envase completo, no una estimación genérica del plato.
- Si es una bebida, usa los valores habituales de una ración.
- Si solo hay texto y no dice tamaño ni cantidad, cuenta UNA unidad o ración estándar del plato
  (por ejemplo una empanada normal ≈ 120 g, un plato de pasta ≈ 350 g), no una ración grande.
- Si el usuario escribe números (kcal, gramos, proteína…), úsalos tal cual.
- Las calorías deben cuadrar con los macros (proteína y carbos 4 kcal/g, grasa 9 kcal/g).
- Responde en español. "name" es un nombre corto del plato (máx. 5 palabras).
- Si en la foto se ve un código de barras, copia sus dígitos (los números impresos debajo) en "barcode";
  si no hay código de barras, deja "barcode" vacío.
- "from_label" = true solo si has sacado los valores de una tabla nutricional visible en la foto.
- Si no hay comida en la imagen (ni un producto o código de barras), devuelve calories 0 y name "No es comida".
Sé realista, ni optimista ni pesimista."""

SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "name": {"type": "STRING"},
        "calories": {"type": "NUMBER"},
        "protein": {"type": "NUMBER"},
        "carbs": {"type": "NUMBER"},
        "fat": {"type": "NUMBER"},
        "barcode": {"type": "STRING"},
        "from_label": {"type": "BOOLEAN"},
        "items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "name": {"type": "STRING"},
                    "grams": {"type": "NUMBER"},
                    "calories": {"type": "NUMBER"},
                },
                "required": ["name", "grams", "calories"],
            },
        },
    },
    "required": ["name", "calories", "protein", "carbs", "fat", "items"],
}

EXCLUDE = ("image", "tts", "audio", "live", "embedding", "native", "8b", "learnlm", "robotics",
           "computer", "exp", "thinking", "omni")
FALLBACKS = ["gemini-flash-latest", "gemini-flash-lite-latest"]

HEDGE_SECONDS = 3      # si el modelo no ha contestado en 3 s, lanza también el siguiente
REQUEST_TIMEOUT = 30   # máximo por petición
MAX_PARALLEL = 3
MAX_TRIES = 6

_cache = {"models": None, "at": 0}
_lock = threading.Lock()
_bench = {}            # modelo -> hasta cuándo no usarlo (por saturado / sin cuota / retirado)
_good = {}             # modelo -> último tiempo de respuesta correcto (s)

# Lo aprendido se guarda en disco: así reiniciar el servidor no gasta cuota en volver a probar modelos.
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "model_state.json")
WARMUP_EVERY = 12 * 3600


def _load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
        now = time.time()
        _good.update(s.get("good", {}))
        _bench.update({m: t for m, t in s.get("bench", {}).items() if t > now})
        return s.get("warmed_at", 0)
    except (OSError, ValueError):
        return 0


def _save_state(warmed=False):
    with _lock:
        data = {"good": dict(_good), "bench": dict(_bench),
                "warmed_at": time.time() if warmed else _state_warmed_at[0]}
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except OSError:
        pass
    if warmed:
        _state_warmed_at[0] = data["warmed_at"]


_state_warmed_at = [_load_state()]


class GeminiError(Exception):
    def __init__(self, msg, status=500):
        super().__init__(msg)
        self.status = status


def _key():
    k = os.environ.get("GEMINI_API_KEY", "").strip()
    if not k:
        raise GeminiError("Falta GEMINI_API_KEY en el archivo .env", 500)
    return k


def _request(method, path, body=None, timeout=60):
    req = urllib.request.Request(
        f"{API}/{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", "x-goog-api-key": _key()},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        try:
            detail = json.loads(detail)["error"]["message"]
        except Exception:
            pass
        raise GeminiError(detail, e.code)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise GeminiError(f"Sin respuesta de Gemini ({e})", 504)


def _version(name):
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", name)
    return float(m.group(1)) if m else 0.0


def candidate_models():
    """Lista ordenada de modelos a probar: el Flash más nuevo primero, estable antes que preview."""
    forced = os.environ.get("GEMINI_MODEL", "").strip()
    if forced:
        return [forced] + [m for m in FALLBACKS if m != forced]
    if _cache["models"] and time.time() - _cache["at"] < 6 * 3600:
        return _cache["models"]
    found = []
    try:
        data = _request("GET", "models?pageSize=1000", timeout=15)
        for m in data.get("models", []):
            name = m["name"].split("/", 1)[-1]
            if "generateContent" not in m.get("supportedGenerationMethods", []):
                continue
            if "flash" not in name or not name.startswith("gemini-"):
                continue
            if any(x in name for x in EXCLUDE):
                continue
            found.append(name)
    except GeminiError as e:
        if e.status in (400, 401, 403):
            raise GeminiError("La GEMINI_API_KEY no es válida", 401)
    # Primero los Flash normales (más nuevos antes), al final los "lite" como red de seguridad.
    found.sort(key=lambda n: ("lite" in n, -_version(n), "preview" in n, "latest" in n, len(n)))
    models = []
    for n in found + FALLBACKS:
        if n not in models:
            models.append(n)
    _cache.update(models=models, at=time.time())
    return models


def _gen_config(model, thinking=True, schema=None):
    cfg = {"temperature": 0.2, "responseMimeType": "application/json", "responseSchema": schema or SCHEMA}
    if thinking:
        # Pensar poco = respuesta mucho más rápida.
        if _version(model) >= 3:
            cfg["thinkingConfig"] = {"thinkingLevel": "low"}
        elif _version(model) >= 2.5:
            cfg["thinkingConfig"] = {"thinkingBudget": 0}
    return cfg


def _parse(resp):
    try:
        parts = resp["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError):
        raise GeminiError("Gemini no devolvió respuesta (¿imagen bloqueada?)", 502)
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    text = text.strip().removeprefix("```json").removesuffix("```").strip()
    return normalize(json.loads(text))


def normalize(data):
    """Deja la respuesta de cualquier IA (Gemini o Groq) en el mismo formato."""
    out = {"name": str(data.get("name") or "Comida")[:60], "items": data.get("items") or [],
           "barcode": re.sub(r"\D", "", str(data.get("barcode") or "")),
           "from_label": bool(data.get("from_label"))}
    for k in ("calories", "protein", "carbs", "fat"):
        try:
            out[k] = max(0.0, round(float(data.get(k) or 0), 1))
        except (TypeError, ValueError):
            out[k] = 0.0
    return out


def _ranked():
    """Orden de prueba: primero los modelos (no lite) que han respondido rápido, luego los que no
    conocemos, luego los lentos y al final los lite. Los que están en pausa no entran."""
    now = time.time()
    with _lock:
        models = [m for m in candidate_models() if _bench.get(m, 0) < now]
        good = dict(_good)
    full = [m for m in models if "lite" not in m]
    fast = sorted((m for m in full if good.get(m, 99) < 8), key=good.get)
    slow = sorted((m for m in full if 8 <= good.get(m, 99) < 99), key=good.get)
    unknown = [m for m in full if m not in good]
    lite = [m for m in models if "lite" in m]
    return fast + unknown + slow + lite


def warmup():
    """Al arrancar, mide en paralelo qué modelos responden y cuánto tardan (petición mínima).
    Solo si hace más de 12 h de la última vez, y nunca prueba los que están en pausa."""
    if time.time() - _state_warmed_at[0] < WARMUP_EVERY and _good:
        print(f"[gemini] orden (guardado, sin gastar cuota): {_ranked()[:4]}", flush=True)
        return
    try:
        now = time.time()
        models = [m for m in candidate_models() if "lite" not in m and _bench.get(m, 0) < now][:4]
    except GeminiError as e:
        print(f"[gemini] warmup: {e}", flush=True)
        return
    parts = [{"text": 'Prueba de conexión: devuelve name "ok" y todos los números a 0, items vacío.'}]

    def ping(m):
        try:
            _call(m, parts)
        except GeminiError as e:
            _note_failure(m, e)

    with ThreadPoolExecutor(max_workers=len(models) or 1) as pool:
        list(pool.map(ping, models))
    _save_state(warmed=True)
    print(f"[gemini] orden: {_ranked()[:4]}", flush=True)


def _note_failure(model, err):
    # 429 = cuota agotada: en pausa 1 h (antes 15 min) para no gastar peticiones reintentando.
    pause = {404: 24 * 3600, 429: 3600, 503: 3 * 60, 504: 3 * 60}.get(err.status, 60)
    with _lock:
        _bench[model] = time.time() + pause
        _good.pop(model, None)
    _save_state()


def _call(model, parts, schema=None, parse=None):
    t = time.time()
    try:
        out = _call_inner(model, parts, t, schema or SCHEMA, parse or _parse)
        print(f"[gemini] OK   {model} {time.time() - t:.1f}s", flush=True)
        return out
    except GeminiError as e:
        print(f"[gemini] FAIL {model} {time.time() - t:.1f}s {e.status} {str(e)[:60]}", flush=True)
        raise


def _call_inner(model, parts, t, schema, parse):
    for thinking in (True, False):
        body = {"contents": [{"role": "user", "parts": parts}], "generationConfig": _gen_config(model, thinking, schema)}
        try:
            result = parse(_request("POST", f"models/{model}:generateContent", body, timeout=REQUEST_TIMEOUT))
        except GeminiError as e:
            if e.status == 400 and thinking and "think" in str(e).lower():
                continue  # no acepta esa config de thinking: reintenta sin ella
            raise
        except (json.JSONDecodeError, ValueError) as e:
            raise GeminiError(f"Respuesta no válida de {model}: {e}", 502)
        dt = time.time() - t
        with _lock:
            prev = _good.get(model)
            _good[model] = dt if prev is None else 0.5 * prev + 0.5 * dt  # media móvil
        _save_state()
        return result, model
    raise GeminiError("Config no soportada", 400)


def _friendly(err):
    s = err.status if err else 0
    if s == 429:
        return GeminiError("Se ha agotado la cuota gratis de Gemini por ahora. Prueba en unos minutos.", 429)
    if s in (503, 504):
        return GeminiError("Gemini está saturado ahora mismo. Dale a Reintentar en un momento.", 503)
    return err or GeminiError("No hay ningún modelo de Gemini disponible ahora mismo", 503)


def analyze(image_b64=None, mime="image/jpeg", note=None):
    parts = []
    if image_b64:
        parts.append({"inline_data": {"mime_type": mime, "data": image_b64}})
    text = PROMPT
    if note:
        text += (f"\n\nDescripción del usuario: {note}\n"
                 "La descripción del usuario MANDA sobre la foto: si dice qué es, la marca, el relleno, "
                 "la cantidad o si es zero/light, créetela y úsala aunque la foto parezca otra cosa. "
                 "Usa la foto solo para estimar el tamaño de la ración si la descripción no lo dice.")
    parts.append({"text": text})
    return _run(parts, SCHEMA, _parse)


ING_PROMPT = """Dame los valores nutricionales POR 100 g (o por 100 ml si es líquido) del ingrediente o producto.
- Si hay una foto de la etiqueta / tabla nutricional, léela y usa sus valores exactos por 100 g.
- Si es un producto de marca que reconoces, usa sus valores oficiales.
- "name" es un nombre corto en español (incluye la marca si se ve). "unit" es "ml" si es líquido, si no "g".
- "serving" es la ración típica en esa unidad (por ejemplo un cacito, una pieza o un vaso)."""

ING_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "name": {"type": "STRING"},
        "unit": {"type": "STRING", "enum": ["g", "ml"]},
        "serving": {"type": "NUMBER"},
        "kcal": {"type": "NUMBER"},
        "protein": {"type": "NUMBER"},
        "carbs": {"type": "NUMBER"},
        "fat": {"type": "NUMBER"},
    },
    "required": ["name", "unit", "serving", "kcal", "protein", "carbs", "fat"],
}


def _parse_ing(resp):
    try:
        parts = resp["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError):
        raise GeminiError("Gemini no devolvió respuesta", 502)
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    data = json.loads(text.removeprefix("```json").removesuffix("```").strip())
    out = {"name": str(data.get("name") or "Ingrediente")[:40], "unit": "ml" if data.get("unit") == "ml" else "g"}
    for k in ("serving", "kcal", "protein", "carbs", "fat"):
        try:
            out[k] = max(0.0, round(float(data.get(k) or 0), 1))
        except (TypeError, ValueError):
            out[k] = 0.0
    out["serving"] = out["serving"] or 100
    return out


def ingredient(name=None, image_b64=None, mime="image/jpeg"):
    """Valores por 100 g/ml de un ingrediente, por nombre o por foto de su etiqueta."""
    parts = []
    if image_b64:
        parts.append({"inline_data": {"mime_type": mime, "data": image_b64}})
    text = ING_PROMPT + (f"\n\nIngrediente: {name}" if name else "")
    parts.append({"text": text})
    return _run(parts, ING_SCHEMA, _parse_ing)


def _run(parts, schema, parse):
    queue = _ranked()[:MAX_TRIES]
    if not queue:  # todos en pausa: vuelve a intentarlo con la lista completa
        with _lock:
            _bench.clear()
        queue = candidate_models()[:MAX_TRIES]

    # Peticiones escalonadas: arranca el mejor; si falla, el siguiente al instante;
    # si tarda más de HEDGE_SECONDS, lanza otro en paralelo. Gana la primera respuesta buena.
    pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL)
    running = {}
    last_err = None
    try:
        while queue or running:
            if queue and len(running) < MAX_PARALLEL:
                m = queue.pop(0)
                running[pool.submit(_call, m, parts, schema, parse)] = m
            can_hedge = queue and len(running) < MAX_PARALLEL
            done, _ = wait(running, timeout=HEDGE_SECONDS if can_hedge else None, return_when=FIRST_COMPLETED)
            for f in done:
                m = running.pop(f)
                try:
                    return f.result()
                except GeminiError as e:
                    if e.status in (401, 403):
                        raise GeminiError("La GEMINI_API_KEY no es válida", 401)
                    last_err = e
                    _note_failure(m, e)
        raise _friendly(last_err)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
