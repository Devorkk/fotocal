"""Gemini y Groq analizan a la vez y se combinan sus resultados.
- Llegan las dos: media ponderada (Gemini pesa más). Si alguna leyó una tabla nutricional, mandan esos números.
- Una falla o tarda demasiado: se usa la otra sola. Así la segunda IA no añade espera."""
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import gemini
import groq

W_GEMINI = 0.6
EXTRA_WAIT = 2.5   # cuando llega la primera, espera como mucho esto a la segunda


def _no_food(r):
    return r["name"].lower().startswith("no es comida")


def _merge(g, q):
    """g = Gemini, q = Groq (dicts ya normalizados)."""
    barcode = g.get("barcode") or q.get("barcode")
    if g.get("from_label") or q.get("from_label"):
        best = g if g.get("from_label") else q        # números exactos de la etiqueta
        return {**best, "barcode": barcode}
    if _no_food(g):
        return {**g, "barcode": barcode}               # Gemini decide si hay comida
    if _no_food(q):
        return g
    out = dict(g)
    for k in ("calories", "protein", "carbs", "fat"):
        out[k] = round(W_GEMINI * g[k] + (1 - W_GEMINI) * q[k], 1)
    # Reparte la diferencia entre los alimentos para que la lista cuadre con el total.
    if g["calories"] > 0:
        f = out["calories"] / g["calories"]
        out["items"] = [{**i, "calories": round((i.get("calories") or 0) * f)} for i in g.get("items", [])]
    out["barcode"] = barcode
    return out


def analyze(image_b64=None, mime="image/jpeg", note=None, patient=False):
    """patient=True (fotos de etiqueta): espera también a Gemini, porque leyendo tablas falla menos."""
    if not groq.enabled():
        return gemini.analyze(image_b64, mime, note)
    extra = 12 if patient else EXTRA_WAIT

    pool = ThreadPoolExecutor(max_workers=2)
    futs = {pool.submit(gemini.analyze, image_b64, mime, note): "gemini",
            pool.submit(groq.analyze, image_b64, mime, note): "groq"}
    results, errors = {}, {}
    try:
        pending = set(futs)
        deadline = None
        while pending:
            timeout = None if deadline is None else max(0, deadline - time.time())
            done, pending = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
            if not done:
                break  # la segunda tarda demasiado: seguimos con lo que hay
            for f in done:
                try:
                    results[futs[f]] = f.result()
                except Exception as e:
                    errors[futs[f]] = e
            if results and deadline is None:
                deadline = time.time() + extra
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if "gemini" in results and "groq" in results:
        (g, gm), (q, qm) = results["gemini"], results["groq"]
        print(f"[mezcla] gemini {g['calories']} kcal · groq {q['calories']} kcal", flush=True)
        return _merge(g, q), f"{gm} + {qm}"
    if "gemini" in results:
        return results["gemini"]
    if "groq" in results:
        return results["groq"]
    raise errors.get("gemini") or errors.get("groq")
