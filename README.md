# Fotocal

Haces una foto a la comida → Gemini estima calorías, proteína, carbos y grasa → se suma a tu meta diaria (2600 kcal por defecto).

## Arrancar en local

1. Consigue una key gratis en https://aistudio.google.com/apikey y pégala en `.env` (`GEMINI_API_KEY=...`).
2. Doble clic en `iniciar.bat` (o `.venv\Scripts\python app.py`).
3. PC: http://localhost:5000 · Móvil (misma WiFi): la dirección **https** que sale en la consola, p. ej. `https://192.168.1.50:5443`.
   La primera vez el navegador avisa del certificado (es casero): dale a continuar. Hace falta HTTPS para que la cámara propia
   (modos Comida / Código de barras / Etiqueta con marco) funcione dentro de la web. Por http se usa la cámara normal del móvil.
4. Opcional: `GROQ_API_KEY` en `.env` → Gemini y Groq (Qwen con visión) analizan a la vez y se combinan; si una falla, sigue la otra.

## Perfiles

- La primera vez pide crear tu perfil (nombre + PIN de 4 números). Las comidas que ya había pasan a ese perfil.
- El navegador recuerda el PIN (token en `localStorage`): no lo vuelve a pedir salvo que cierres sesión.
- Desde el botón con tu inicial → **Personas**: última conexión y lo que ha comido hoy cada uno, y "Añadir a alguien".
- 5 PIN mal seguidos bloquean ese perfil 10 minutos.

## Estructura

- `app.py`: servidor Flask y API (`/api/analyze`, `/api/day/<fecha>`, `/api/entries/<id>`, `/api/settings`, `/api/history`)
- `gemini.py`: llamada a Gemini por REST. Elige automáticamente el mejor modelo Flash disponible y cambia a otro si se agota la cuota. Se puede forzar uno con `GEMINI_MODEL`.
- `off.py`: si la foto tiene código de barras, busca el producto exacto en Open Food Facts (si la foto muestra la tabla nutricional, manda la tabla).
- `db.py`: SQLite (`data.db`). Está aislado para pasarlo a Postgres en Render.
- `make_icons.py`: regenera los iconos PNG de la pantalla de inicio.
- `static/index.html`: la web (móvil primero).

## En internet (Render + Neon)

1. **Neon** (neon.tech, gratis): crea un proyecto en región Europa (Frankfurt) y copia la *connection string*.
2. Opcional, para llevarte tus datos del PC: `.venv\Scripts\python migrate_to_pg.py "postgresql://…"`.
3. **Render** → New → Blueprint → repo `devorkk/fotocal` (usa `render.yaml`). Rellena `GEMINI_API_KEY`, `GROQ_API_KEY` y `DATABASE_URL` (la de Neon).
4. **Dominio**: en Render → Settings → Custom Domains → `calorias.gettapea.com`. En el DNS de gettapea.com añade un
   `CNAME` `calorias` → `fotocal.onrender.com` (o el que te diga Render).

Con `DATABASE_URL` la app usa Postgres; sin ella, SQLite (`data.db`). El plan gratis de Render se duerme tras 15 min sin uso
(la primera visita tarda ~30-50 s en despertar).
