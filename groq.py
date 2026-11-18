"""Segunda IA: Groq (API compatible con OpenAI). Usa un modelo con visión (ahora mismo Qwen) y es muy rápida."""
import json
import os
import re
import time
import urllib.error
import urllib.request

from gemini import PROMPT, GeminiError, normalize

API = "https://api.groq.com/openai/v1"
PREFERRED = ("qwen", "llama-4", "vision")   # modelos de Groq que aceptan imágenes, por orden
_cache = {"model": None, "at": 0}

JSON_SHAPE = """
Responde SOLO con un JSON con esta forma exacta:
{"name": str, "calories": number, "protein": number, "carbs": number, "fat": number,
 "barcode": str, "from_label": bool,
 "items": [{"name": str, "grams": number, "calories": number}]}"""


def enabled():
    return bool(os.environ.get("GROQ_API_KEY", "").strip())


def _request(method, path, body=None, timeout=25):
    req = urllib.request.Request(
        f"{API}/{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {os.environ['GROQ_API_KEY'].strip()}",
                 "Content-Type": "application/json", "User-Agent": "Fotocal/0.1"},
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
        raise GeminiError(f"Groq: {detail}", e.code)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise GeminiError(f"Groq sin respuesta ({e})", 504)


def model():
    forced = os.environ.get("GROQ_MODEL", "").strip()
    if forced:
        return forced
    if _cache["model"] and time.time() - _cache["at"] < 6 * 3600:
        return _cache["model"]
    ids = [m["id"] for m in _request("GET", "models", timeout=10).get("data", [])]
    for key in PREFERRED:
        found = sorted((i for i in ids if key in i.lower()), reverse=True)
        if found:
            _cache.update(model=found[0], at=time.time())
            return found[0]
    raise GeminiError("Groq no tiene ahora ningún modelo con visión", 404)


def analyze(image_b64=None, mime="image/jpeg", note=None):
    text = PROMPT
    if note:
        text += (f"\n\nDescripción del usuario: {note}\n"
                 "La descripción del usuario MANDA sobre la foto.")
    text += JSON_SHAPE
    content = [{"type": "text", "text": text}]
    if image_b64:
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{image_b64}"}})
    m = model()
    t = time.time()
    try:
        resp = _request("POST", "chat/completions", {
            "model": m, "temperature": 0.2, "max_completion_tokens": 1200,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": content}],
        })
        raw = resp["choices"][0]["message"]["content"] or ""
        raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
        raw = raw.removeprefix("```json").removesuffix("```").strip()
        out = normalize(json.loads(raw))
    except GeminiError as e:
        print(f"[groq]   FAIL {m} {time.time() - t:.1f}s {e.status} {str(e)[:60]}", flush=True)
        raise
    except (KeyError, IndexError, json.JSONDecodeError, ValueError) as e:
        print(f"[groq]   FAIL {m} {time.time() - t:.1f}s respuesta rara", flush=True)
        raise GeminiError(f"Groq devolvió algo raro: {e}", 502)
    print(f"[groq]   OK   {m} {time.time() - t:.1f}s", flush=True)
    return out, m
