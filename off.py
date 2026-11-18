"""Búsqueda de productos por código de barras en Open Food Facts (gratis, sin key)."""
import json
import re
import urllib.request

UA = {"User-Agent": "Fotocal/0.1 (personal calorie tracker)"}
FIELDS = "product_name,product_name_es,brands,quantity,product_quantity,serving_quantity,nutriments"


def valid_ean(code):
    """Comprueba el dígito de control (EAN-8/UPC-12/EAN-13/GTIN-14) para no buscar números mal leídos."""
    if not code or not re.fullmatch(r"\d{8}|\d{12,14}", code):
        return False
    digits = [int(d) for d in code]
    check = digits.pop()
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(digits)))
    return (10 - total % 10) % 10 == check


def lookup(code):
    """Devuelve una comida lista para guardar, o None si el producto no está o no tiene calorías."""
    url = f"https://world.openfoodfacts.org/api/v2/product/{code}?fields={FIELDS}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=5) as r:
            data = json.loads(r.read())
    except Exception:
        return None
    p = data.get("product") or {}
    n = p.get("nutriments") or {}
    kcal = n.get("energy-kcal_100g")
    if kcal is None and n.get("energy_100g") is not None:
        kcal = float(n["energy_100g"]) / 4.184  # viene en kJ
    if kcal is None:
        return None

    def num(v):
        try:
            return float(v or 0)
        except (TypeError, ValueError):
            return 0.0

    # Envase individual (lata, tupper de lasaña…): el envase entero. Paquete grande: una ración.
    pack = num(p.get("product_quantity"))
    serving = num(p.get("serving_quantity"))
    grams = pack if 0 < pack <= 600 else (serving or 100)
    f = grams / 100
    name = (p.get("product_name_es") or p.get("product_name") or "Producto").strip()
    brand = (p.get("brands") or "").split(",")[0].strip()
    if brand and brand.lower() not in name.lower():
        name = f"{name} {brand}"
    return {
        "name": name[:60],
        "calories": round(num(kcal) * f, 1),
        "protein": round(num(n.get("proteins_100g")) * f, 1),
        "carbs": round(num(n.get("carbohydrates_100g")) * f, 1),
        "fat": round(num(n.get("fat_100g")) * f, 1),
        "items": [{"name": name[:60], "grams": round(grams), "calories": round(num(kcal) * f)}],
    }
