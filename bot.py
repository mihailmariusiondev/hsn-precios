#!/usr/bin/env python3
"""Public Telegram bot over the daily HSN catalogue photos: search, price card with chart, subscriptions
and one digest per subscriber after each new photo. Prices are read-only; only `bot.sqlite` is written."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import signal
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections import OrderedDict, deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from threading import Event

import comun as c

API = "https://api.telegram.org/bot{}/{}"
MAX_TEXT = 4096
MAX_CAPTION = 1024
PAGE = 8
MAX_HITS = 200
MAX_SUBS = 50
SKU_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
SUBS = c.RAIZ_DATOS / "bot.sqlite"
SUBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS suscripciones (chat INTEGER NOT NULL, sku TEXT NOT NULL, desde TEXT NOT NULL,
                                          PRIMARY KEY (chat, sku));
CREATE TABLE IF NOT EXISTS estado (clave TEXT PRIMARY KEY, valor TEXT);
CREATE TABLE IF NOT EXISTS ajustes (chat INTEGER PRIMARY KEY, modo TEXT NOT NULL DEFAULT 'bajadas',
                                    stock INTEGER NOT NULL DEFAULT 1, umbral INTEGER NOT NULL DEFAULT 1,
                                    pausa INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS objetivos (chat INTEGER NOT NULL, sku TEXT NOT NULL, centimos INTEGER NOT NULL,
                                      PRIMARY KEY (chat, sku));
""" + c.COMPRAS_SCHEMA
owner_value = c.setting("HSN_OWNER_CHAT")
OWNER_CHAT = int(owner_value) if re.fullmatch(r"[1-9][0-9]{0,15}", owner_value) else None
DEFAULTS = {"modo": "minimos", "stock": 1, "umbral": 1, "pausa": 0}
MODOS = {"minimos": "🏆 Solo buenos precios", "todo": "🔔 Cualquier cambio"}  # the old "bajadas" reads as "minimos"
MAX_ROWS = 3000  # rows a search may read; it shows at most MAX_HITS products
MAX_TARGET = 9999.99  # euros; anything above is a typo, not a target
TARGET_WAIT = 600  # seconds a chat has to type its target amount
WAITING: dict[str, tuple[str, float]] = {}  # chat -> (sku, deadline): chats answering "type your target"
# The menu lists only what a newcomer needs; /buscar /historial /seguir /dejar /borrar still work, unlisted.
COMMANDS = [("mis", "lo que sigo"), ("hoy", "bajadas de hoy"), ("ajustes", "mis avisos"), ("ayuda", "cómo funciona")]
STOP = Event()
LAST_OUTBOUND = 0.0
CHAT_OUTBOUND: OrderedDict[str, deque[float]] = OrderedDict()


class TelegramError(RuntimeError):
    def __init__(self, code: int | None, method: str):
        super().__init__(f"Telegram {code} en {method}")
        self.code = code


def interruptible_wait(seconds: float) -> None:
    if STOP.wait(max(0, seconds)):
        raise SystemExit(0)


def pace(chat: int | str, chat_type: str) -> None:
    """Enforce Telegram's global, private-chat, and group send limits in memory only."""
    global LAST_OUTBOUND
    key = str(chat)
    now = time.monotonic()
    events = CHAT_OUTBOUND.setdefault(key, deque())
    CHAT_OUTBOUND.move_to_end(key)
    while events and now - events[0] >= 60:
        events.popleft()
    delay = max(0, LAST_OUTBOUND + 1 / 30 - now)
    if chat_type == "private" and events:
        delay = max(delay, events[-1] + 1 - now)
    elif chat_type in ("group", "supergroup", "channel") and len(events) >= 20:
        delay = max(delay, events[0] + 60 - now)
    if delay > 0:
        interruptible_wait(delay)
    now = time.monotonic()
    events.append(now)
    LAST_OUTBOUND = now
    while len(CHAT_OUTBOUND) > 4096:
        CHAT_OUTBOUND.popitem(last=False)


@contextmanager
def db_readonly():
    """Open the motor's DB read-only; never create a DB or initialize a schema here."""
    uri = c.BASE.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=5000")
    try:
        con.execute("BEGIN")
        yield con
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()


@contextmanager
def subs_db():
    """The bot's own database (who follows what); only the bot process writes it."""
    c.RAIZ_DATOS.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(SUBS, timeout=10, isolation_level=None)
    con.executescript(SUBS_SCHEMA)
    try:
        yield con
    finally:
        con.close()


def is_stale(snapshot_date: str | None) -> bool:
    """The local watchdog threshold: at least two Madrid calendar days without a complete photo."""
    if snapshot_date is None:
        return True
    age = (datetime.now(c.MADRID).date() - datetime.strptime(snapshot_date, "%Y-%m-%d").date()).days
    return age >= 2


def ago(days: int) -> str:
    return "ayer" if days == 1 else f"hace {days} días"


def freshness(con: sqlite3.Connection) -> tuple[str | None, str]:
    """(date of the last complete photo, a ⚠️ line when the data is old or today's capture failed, else "")."""
    photo = con.execute("SELECT fecha FROM fotos WHERE ok=1 ORDER BY fecha DESC LIMIT 1").fetchone()
    attempt = con.execute(
        "SELECT fecha, resultado FROM intentos WHERE fin_ts IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    if photo is None:
        return None, "\nAún no tengo precios. Vuelve mañana."
    age = (datetime.now(c.MADRID).date() - datetime.strptime(photo["fecha"], "%Y-%m-%d").date()).days
    failed = attempt and attempt["fecha"] >= photo["fecha"] and attempt["resultado"] != "ok"
    if is_stale(photo["fecha"]) or (failed and age >= 1):
        return photo["fecha"], f"\n⚠️ Estos precios son de {ago(age)}: hoy no he podido mirar."
    return photo["fecha"], ""


def dm(fecha: str) -> str:
    return f"{fecha[8:10]}/{fecha[5:7]}"


def esc(text: str | None, limit: int = 120) -> str:
    return html.escape((text or "")[:limit], quote=False)


def nav(prefix: str, page: int, pages: int) -> list[dict] | None:
    """◀ n/N ▶ buttons; the callback is `prefix` + page number."""
    if pages < 2:
        return None
    buttons = []
    if page > 0:
        buttons.append({"text": "◀", "callback_data": f"{prefix}{page - 1}"})
    buttons.append({"text": f"{page + 1}/{pages}", "callback_data": f"{prefix}{page}"})
    if page + 1 < pages:
        buttons.append({"text": "▶", "callback_data": f"{prefix}{page + 1}"})
    return buttons


def parent_name(row) -> str:
    """The product name without its variant (flavour/size): nombre is parent + variante."""
    name, var = (row["nombre"] or row["sku"]), (row["variante"] or "")
    return name[:-len(var)].strip() if var and name.endswith(var) else name


def label(row, room: int) -> str:
    """Button text of one SKU in `room` characters: the parent name is trimmed first, the variant always stays."""
    var = row["variante"] or ""
    if not var:
        return (row["nombre"] or row["sku"])[:room]
    parent = parent_name(row)
    keep = max(8, room - len(var) - 3)
    return f"{parent[:keep]} · {var}"[:room]


def desde(cent: int | None, tipo: str | None) -> str:
    """A bundle stores HSN's minimum_price: it is a starting price."""
    return ("desde " if tipo == "bundle" else "") + c.euros(cent)


def resolve(con: sqlite3.Connection, query: str, limit: int = MAX_ROWS) -> list[sqlite3.Row]:
    """An exact SKU, or every product whose name or SKU holds all the words (accents and case ignored)."""
    cols = "sku, padre, nombre, variante"
    exact = con.execute(f"SELECT {cols} FROM productos WHERE lower(sku)=lower(?)", (query.strip(),)).fetchone()
    if exact:
        return [exact]
    words = c.normalizar(query).split()[:6]
    if not words:
        return []
    where = " AND ".join("(nombre_norm LIKE ? OR lower(sku) LIKE ?)" for _ in words)
    args = [x for w in words for x in (f"%{w}%", f"%{w}%")]
    return con.execute(f"SELECT {cols} FROM productos WHERE {where} ORDER BY nombre_norm, sku LIMIT ?",
                       (*args, limit)).fetchall()


def groups(hits: list[sqlite3.Row]) -> list[dict]:
    """The hits grouped by parent product (a product without variants is its own group), in search order."""
    out: dict[str, dict] = {}
    for r in hits:
        g = out.setdefault(r["padre"] or r["sku"], {"padre": r["padre"], "sku": r["sku"], "name": parent_name(r), "n": 0})
        g["n"] += 1
    return list(out.values())


def search_page(query: str, page: int = 0, intro: str = "") -> tuple[str, dict | None]:
    """One button per product (not per flavour/size): a product with several variants opens its variant list."""
    q = c.normalizar(query).replace("|", " ")
    while len(q.encode()) > 40:  # callback_data holds 64 bytes
        q = q[:-1]
    if not q.strip():
        return "Escribe qué buscas, por ejemplo: evowhey chocolate", None
    with db_readonly() as con:
        _, state = freshness(con)
        found = groups(resolve(con, q))
    if not found:
        return f"No encuentro <b>{esc(query, 80)}</b>. Prueba con otra palabra.{state}", None
    more = " o más: añade tamaño o sabor" if len(found) > MAX_HITS else ""
    found = found[:MAX_HITS]
    pages = (len(found) + PAGE - 1) // PAGE
    page = max(0, min(page, pages - 1))
    rows = [[{"text": g["name"][:50] + (f" · {g['n']}" if g["n"] > 1 else ""),
              "callback_data": f"p|{g['padre']}" if g["n"] > 1 else f"s|{g['sku']}"}]
            for g in found[page * PAGE:(page + 1) * PAGE]]
    if buttons := nav(f"b|{q}|", page, pages):
        rows.append(buttons)
    n = len(found)
    text = f"{intro}<b>{n} producto{'s' if n != 1 else ''}{more}</b> para «{esc(query, 60)}». Toca uno.{state}"
    return text, {"inline_keyboard": rows}


def variants_page(padre: str, page: int = 0) -> tuple[str, dict | None]:
    """The flavours/sizes of one product, one button each."""
    if not SKU_RE.fullmatch(padre):
        return "Ese producto no existe.", None
    with db_readonly() as con:
        _, state = freshness(con)
        rows = con.execute("SELECT sku, padre, nombre, variante FROM productos WHERE padre=? ORDER BY variante, sku",
                           (padre,)).fetchall()
    if not rows:
        return "Ese producto ya no está en la web de HSN." + state, None
    pages = (len(rows) + PAGE - 1) // PAGE
    page = max(0, min(page, pages - 1))
    keys = [[{"text": (r["variante"] or r["nombre"] or r["sku"])[:50], "callback_data": f"s|{r['sku']}"}]
            for r in rows[page * PAGE:(page + 1) * PAGE]]
    if buttons := nav(f"v|{padre}|", page, pages):
        keys.append(buttons)
    n = len(rows)
    return f"<b>{esc(parent_name(rows[0]), 80)}</b>: {n} opciones. Toca la que quieres.{state}", {"inline_keyboard": keys}


def search_reply(chat: int | str, query: str, intro: str = "") -> tuple[str, dict | None, bytes | None]:
    """What to send for a typed search: the card when one SKU matches, the variants when one product matches,
    else the list of products."""
    with db_readonly() as con:
        found = resolve(con, c.normalizar(query)) if c.normalizar(query).strip() else []
    if len(found) == 1:
        return product_card(chat, found[0]["sku"])
    if len(found) > 1 and len(gs := groups(found)) == 1:
        return (*variants_page(gs[0]["padre"]), None)
    return (*search_page(query, intro=intro), None)


def drops(con: sqlite3.Connection, old: str, new: str) -> list[sqlite3.Row]:
    """Drops since the previous photo: today's in-stock price under the previous photo's (same net quantity),
    the best one per product, biggest % first."""
    rows = con.execute(
        f"""SELECT h.sku, p.padre, p.nombre, p.variante, p.tipo, a.centimos AS prev, a.stock AS prev_stock,
                   h.centimos AS ahora, h.stock AS ahora_stock
              FROM precios h
              JOIN precios a ON a.sku = h.sku AND a.fecha = ?
              JOIN productos p ON p.sku = h.sku
             WHERE h.fecha = ? AND h.stock = 'IN_STOCK' AND h.centimos < a.centimos AND {c.MISMA_CANTIDAD}
             ORDER BY (a.centimos - h.centimos) * 1.0 / a.centimos DESC, p.nombre_norm""", (old, new)).fetchall()
    best: dict[str, sqlite3.Row] = {}
    for r in rows:
        best.setdefault(r["padre"] or r["sku"], r)
    return list(best.values())


def pct(before: int, after: int) -> int:
    return round((after - before) * 100 / before) if before else 0


def today_page(old: str, new: str, page: int) -> tuple[str, dict | None]:
    """Today's drops against the previous photo; 🏆 marks the ones that enter the lowest price ever seen."""
    with db_readonly() as con:
        _, state = freshness(con)
        valid = con.execute("SELECT COUNT(*) FROM fotos WHERE ok=1 AND fecha IN (?,?)", (old, new)).fetchone()[0]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", old) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", new) or valid != 2:
            return "Ese resumen ya no está disponible." + state, None
        total, down = con.execute(
            """SELECT count(*), coalesce(sum(h.centimos < a.centimos), 0) FROM precios h
                 JOIN precios a ON a.sku = h.sku AND a.fecha = ? WHERE h.fecha = ?""", (old, new)).fetchone()
        items = drops(con, old, new)
        base = c.minimos(con, new, [r["sku"] for r in items])
    since = "ayer" if (date.fromisoformat(new) - date.fromisoformat(old)).days == 1 else f"el {dm(old)}"
    title = f"<b>⬇️ Bajan hoy</b> respecto a {since}: {len(items)} producto{'s' if len(items) != 1 else ''} con stock"
    if total and down / total > 0.3:
        title += f"\n🔥 Hoy baja el {round(down * 100 / total)} % del catálogo"
    if not items:
        return f"{title}\nHoy no baja nada con stock respecto a {since}.{state}", None
    pages = (len(items) + PAGE - 1) // PAGE
    page = max(0, min(page, pages - 1))
    shown = items[page * PAGE:(page + 1) * PAGE]
    low = {r["sku"] for r in shown if c.entra_en_minimo(r["ahora"], r["ahora_stock"], r["prev"], r["prev_stock"],
                                                         base.get(r["sku"]))}
    lines = [f"{i}. <b>{pct(r['prev'], r['ahora'])} %</b>{' 🏆' if r['sku'] in low else ''} {esc(r['nombre'], 80)}: "
             f"{c.euros(r['prev'])} → <b>{desde(r['ahora'], r['tipo'])}</b>" for i, r in enumerate(shown, page * PAGE + 1)]
    rows = [[{"text": f"{i}. {label(r, 50)}", "callback_data": f"s|{r['sku']}"}]
            for i, r in enumerate(shown, page * PAGE + 1)]
    if buttons := nav(f"h|{old}|{new}|", page, pages):
        rows.append(buttons)
    return "\n".join([title, *lines]) + state, {"inline_keyboard": rows}


def pack_rows(rows: list[dict]) -> list[dict]:
    """Only the rows of the pack size the product has now (unknown sizes count as comparable, like everywhere else)."""
    now = rows[-1].get("contenido_g") if rows else None
    return [r for r in rows if now is None or r.get("contenido_g") in (None, now)]


def chart(name: str, rows: list[dict], period: str) -> bytes | None:
    """Daily price chart (matplotlib, see graficas.py); None with fewer than two photos or if it cannot be drawn."""
    rows = pack_rows(rows)
    if len(rows) < 2:
        return None
    try:
        import graficas  # lazy: a missing matplotlib only costs the picture, never the bot
        return graficas.diario(name, rows, period)
    except Exception as e:  # noqa: BLE001 - any drawing failure falls back to text
        print(f"Gráfica no dibujada: {type(e).__name__}", file=sys.stderr)
        return None


def chart_fallback(rows: list[dict]) -> str:
    """The numbers of a chart that could not be drawn."""
    rows = pack_rows(rows)
    cents = [r["centimos"] for r in rows]
    return f"Hoy {c.euros(cents[-1])} · mínimo {c.euros(min(cents))} · máximo {c.euros(max(cents))} ({len(rows)} días)."


def unit_price(cent: int | None, grams: int | None) -> str | None:
    """€/kg from the net quantity HSN's content_weight attribute gave (stored in grams); None when it is unknown
    or ambiguous (never NaN, never 0, never guessed from the name)."""
    if not grams or grams <= 0 or cent is None or cent <= 0:
        return None
    return f"{c.euros(round(cent * 1000 / grams))}/kg"


def parse_amount(text: str) -> int | None:
    """A typed euro amount ("49,90", "49.90", "50 €") as cents; None if it is not a sane positive price."""
    m = re.fullmatch(r"\s*(\d{1,4})(?:[.,](\d{1,2}))?\s*(?:€|eur|euros)?\s*", text or "", re.I)
    if not m:
        return None
    cents = int(m[1]) * 100 + int((m[2] or "0").ljust(2, "0"))
    return cents if 0 < cents <= round(MAX_TARGET * 100) else None


def arrow(before: int | None, now: int | None) -> str:
    """⬇️/⬆️ when the price moved, "" when it did not (never a symbol for «nothing»)."""
    if before is None or now is None or before == now:
        return ""
    return "⬇️" if now < before else "⬆️"


def following(chat: int | str, sku: str) -> bool:
    with subs_db() as s:
        return s.execute("SELECT 1 FROM suscripciones WHERE chat=? AND sku=?", (chat, sku)).fetchone() is not None


def purchases(chat: int | str, sku: str) -> list[dict]:
    """The owner's paid unit prices for this SKU, oldest first; always [] for any other chat. Free lines (0 €,
    promo gifts) are left out: they are not a price paid."""
    if OWNER_CHAT is None or str(chat) != str(OWNER_CHAT):
        return []
    with subs_db() as s:
        rows = s.execute("SELECT fecha, cantidad, precio_efectivo_centimos FROM compras WHERE sku=? "
                         "AND precio_efectivo_centimos>0 ORDER BY fecha, pedido, linea", (sku,)).fetchall()
    return [{"fecha": r[0], "cantidad": r[1], "centimos": r[2]} for r in rows]


def purchase_lines(buys: list[dict]) -> list[str]:
    """«🧾 Tú lo pagaste»: the last 3 purchases, «← tu mínimo» on the lowest ever (listed apart if older)."""
    if not buys:
        return []
    best = min(range(len(buys)), key=lambda i: (buys[i]["centimos"], -i))  # ties: the most recent
    shown = list(range(len(buys)))[:-4:-1]  # newest first
    if best not in shown:
        shown.append(best)

    def line(i: int) -> str:
        f = buys[i]["fecha"]
        return f"   {c.euros(buys[i]['centimos'])} ({f[5:7]}/{f[:4]})" + (" ← tu mínimo" if i == best else "")
    return ["🧾 Tú lo pagaste:", *[line(i) for i in shown]]


def purchase_summary(buys: list[dict]) -> str | None:
    """One card line: the last price paid and the lowest ever paid («Tú lo pagaste»); None without purchases."""
    if not buys:
        return None
    best = min(range(len(buys)), key=lambda i: (buys[i]["centimos"], -i))  # ties: the most recent

    def part(i: int) -> str:
        f = buys[i]["fecha"]
        return f"{c.euros(buys[i]['centimos'])} ({f[5:7]}/{f[:4]})"
    last = len(buys) - 1
    return f"🧾 Tú lo pagaste: {part(last)}" + (" · tu mínimo" if best == last else f" · tu mínimo {part(best)}")


def card_keyboard(chat: int | str, sku: str) -> dict:
    on = following(chat, sku)
    with db_readonly() as con:  # 📈 Todo only says something new once there is more than the card's 30-day chart
        days = con.execute("SELECT COUNT(*) FROM precios WHERE sku=?", (sku,)).fetchone()[0]
        url = con.execute("SELECT url FROM productos WHERE sku=?", (sku,)).fetchone()
    second = ([{"text": "📈 Todo", "callback_data": f"g|{sku}|all"}] if days > 30 else []) + [
        {"text": "🗓️ Cambios de precio", "callback_data": f"c|{sku}"}, {"text": "❓", "callback_data": "i|n"}]
    mine = [[{"text": "🧾 Tus compras", "callback_data": f"z|{sku}"}]] if purchases(chat, sku) else []
    web = [[{"text": "🛒 Ver en HSN", "url": f"https://www.hsnstore.com/{url[0]}"}]] \
        if url and url[0] and re.fullmatch(r"[A-Za-z0-9._~/-]+", url[0]) else []
    return {"inline_keyboard": [
        [{"text": "🔕 Dejar" if on else "🔔 Seguir", "callback_data": f"{'u' if on else 'f'}|{sku}"},
         {"text": "🎯 Avísame si baja", "callback_data": f"o|{sku}"}], *web, second, *mine]}


def get_target(chat: int | str, sku: str) -> int | None:
    with subs_db() as s:
        row = s.execute("SELECT centimos FROM objetivos WHERE chat=? AND sku=?", (chat, sku)).fetchone()
    return row[0] if row else None


def honest_lines(last: dict, base: dict | None, looked: int) -> list[str]:
    """What HSN shows crossed out, the lowest price seen and one verdict. Pure: `last` is the photo being judged
    (centimos, tachado_centimos, percent_off, stock, fecha), `base` the lowest in-stock comparable price of ALL the
    earlier history ({minimo, maximo, fecha, fotos}) or None, `looked` the days this product has been in stock and
    seen (today included). 🏆 only when today IS the lowest; a past low is a neutral 📉.
    Never a legal opinion, never a claim about what was sold."""
    price, ref = last["centimos"], last["tachado_centimos"]
    if price is not None and ref and ref > price:
        percent = last["percent_off"] if last["percent_off"] is not None else (ref - price) * 100 / ref
        out = [f"🏷️ Tachado en la web: {c.euros(ref)} (-{round(percent)} %)"]
    else:
        out = ["🏷️ Sin precio tachado en la web"]
    if last["stock"] != "IN_STOCK" or price is None:
        if base:
            out.append(f"📉 Mínimo visto: {c.euros(base['minimo'])}")
        return out
    enough = bool(base) and c.suficiente(base["fotos"])
    if base:
        days = (date.fromisoformat(last["fecha"]) - date.fromisoformat(base["fecha"])).days
        diff = price - base["minimo"]
        flat = base["maximo"] == base["minimo"] and diff == 0
        if flat:
            out.append(f"🟰 Siempre {c.euros(price)} con stock desde que miro")
        elif diff < 0:
            out.append("🏆 El más barato que he visto")
        elif diff == 0:
            out.append(f"🟰 Igual que lo más barato visto ({c.euros(price)})")
        elif enough:
            out.append(f"⬆️ {c.euros(diff)} más caro que lo más barato visto ({c.euros(base['minimo'])}, {ago(days)})")
        else:
            out.append(f"📉 Mínimo visto: {c.euros(base['minimo'])} ({ago(days)})")
    if not enough:
        out.append(f"ℹ️ Llevo {looked} día{'s' if looked != 1 else ''} mirándolo. Con {c.MIN_FOTOS} te digo si es buen precio.")
    return out


def product_card(chat: int | str, sku: str) -> tuple[str, dict | None, bytes | None]:
    if not SKU_RE.fullmatch(sku):
        return "Ese producto no existe.", None, None
    with db_readonly() as con:
        latest, state = freshness(con)
        product = con.execute("SELECT sku, padre, nombre, variante, tipo FROM productos WHERE sku=?", (sku,)).fetchone()
        rows = con.execute("SELECT fecha, centimos, tachado_centimos, stock, percent_off, contenido_g FROM precios "
                           "WHERE sku=? ORDER BY fecha", (sku,)).fetchall()
        gone = None  # first complete photo without this product, when it has left the catalogue
        if rows and latest and rows[-1]["fecha"] < latest:
            gone = con.execute("SELECT MIN(fecha) FROM fotos WHERE ok=1 AND fecha>?", (rows[-1]["fecha"],)).fetchone()[0]
        base = c.minimos(con, rows[-1]["fecha"], [sku]).get(sku) if rows else None
    if not product:
        return "Ese producto ya no está en la web de HSN." + state, None, None
    priced = [dict(r) for r in rows if r["centimos"] is not None]
    name = product["nombre"] or sku
    lines = [f"<b>{esc(parent_name(product))}</b>"]  # the flavour/size goes on its own line: HSN's page does not preselect it
    if product["variante"]:
        lines.append(f"📦 {esc(product['variante'])}")
    in_stock = False
    if rows:
        last = rows[-1]
        in_stock = last["stock"] == "IN_STOCK" and not gone
        price = f"💶 <b>{desde(last['centimos'], product['tipo'])}</b>"
        if per := unit_price(last["centimos"], last["contenido_g"]):
            price += f" · {per}"
        price += (" · ✅ Hay stock" if in_stock else " · 🚫 Ya no está en la web" if gone else " · ❌ <b>Agotado</b>")
        lines.append(price)
        if len(rows) >= 2:
            prev = rows[-2]
            same_pack = (prev["contenido_g"] is None or last["contenido_g"] is None
                         or prev["contenido_g"] == last["contenido_g"])
            if same_pack and prev["centimos"] and last["centimos"] and prev["centimos"] != last["centimos"]:
                lines.append(f"{arrow(prev['centimos'], last['centimos'])} El {dm(prev['fecha'])} costaba "
                             f"{c.euros(prev['centimos'])} ({pct(prev['centimos'], last['centimos']):+d} %)")
        if not gone:
            looked = (base["fotos"] if base else 0) + (1 if last["stock"] == "IN_STOCK" else 0)
            lines.extend(honest_lines(dict(last), base, looked))
        if buy := purchase_summary(purchases(chat, sku)):
            lines.append(buy)
    if (target := get_target(chat, sku)) is not None:
        met = in_stock and rows[-1]["centimos"] is not None and rows[-1]["centimos"] <= target
        lines.append(f"🎯 Te aviso a {c.euros(target)}" + (" · ¡cumplido!" if met else ""))
    if gone:  # the catalogue-wide freshness line would suggest these prices are current
        lines.append(f"Falta desde el {dm(gone)}; su último precio es del {dm(rows[-1]['fecha'])}.")
        state = ""
    return "\n".join(lines) + state, card_keyboard(chat, sku), chart(name, recent(pack_rows(priced), 30), "Últimos 30 días")


def recent(rows: list[dict], days: int | None) -> list[dict]:
    """The photos of the last `days` Madrid days (None = all)."""
    if not days:
        return rows
    since = (datetime.now(c.MADRID).date() - timedelta(days=days - 1)).isoformat()
    return [r for r in rows if r["fecha"] >= since]


def chart_range(sku: str, days: int | None) -> tuple[str, bytes | None]:
    """Caption and PNG of one product's chart over the last `days` days (None = every photo)."""
    if not SKU_RE.fullmatch(sku):
        return "Ese producto no existe.", None
    with db_readonly() as con:
        product = con.execute("SELECT nombre FROM productos WHERE sku=?", (sku,)).fetchone()
        rows = con.execute("SELECT fecha, centimos, tachado_centimos, stock, percent_off, contenido_g FROM precios "
                           "WHERE sku=? AND centimos IS NOT NULL ORDER BY fecha", (sku,)).fetchall()
    if not product:
        return "Ese producto ya no está en la web de HSN.", None
    name = product["nombre"] or sku
    rows = recent(pack_rows([dict(r) for r in rows]), days)
    label = f"{days} días" if days else "todo el histórico"
    caption = f"📈 <b>{esc(name, 80)}</b> · {label}"
    if len(rows) < 2:
        return caption + "\nAún no hay dos días en ese rango para dibujar.", None
    png = chart(name, rows, f"Últimos {days} días" if days else "Todo el histórico")
    return (caption if png else caption + "\n" + chart_fallback(rows)), png


def purchases_chart(chat: int | str, sku: str) -> tuple[str, bytes | None] | None:
    """«🧾 Tus compras»: caption and PNG of the owner's purchases of one SKU against today's price; None if the chat
    has none (every other chat)."""
    buys = purchases(chat, sku)
    if not buys:
        return None
    with db_readonly() as con:
        product = con.execute("SELECT nombre FROM productos WHERE sku=?", (sku,)).fetchone()
        last = con.execute("SELECT fecha, centimos, tachado_centimos FROM precios WHERE sku=? ORDER BY fecha DESC LIMIT 1",
                           (sku,)).fetchone()
    with subs_db() as s:
        stored = s.execute("SELECT nombre FROM compras WHERE sku=? LIMIT 1", (sku,)).fetchone()
    name = (product and product["nombre"]) or (stored and stored[0]) or sku
    caption = f"🧾 <b>{esc(name, 80)}</b> · tus compras\n" + "\n".join(purchase_lines(buys)[1:])
    today = last["centimos"] / 100 if last and last["centimos"] else None
    ref = last["tachado_centimos"] / 100 if last and last["tachado_centimos"] else None
    cuando = "hoy" if last and last["fecha"] == c.hoy() else f"el {dm(last['fecha'])}" if last else "hoy"
    try:
        import graficas
        png = graficas.compras(name, [{"fecha": b["fecha"], "cantidad": b["cantidad"], "precio": b["centimos"] / 100}
                                      for b in buys], today, ref, cuando)
    except Exception as e:  # noqa: BLE001 - text fallback
        print(f"Gráfica de compras no dibujada: {type(e).__name__}", file=sys.stderr)
        png = None
    return caption, png


def history_text(sku: str) -> str:
    """Only the days the price or the stock changed, newest first."""
    if not SKU_RE.fullmatch(sku):
        return "Ese producto no existe."
    with db_readonly() as con:
        _, state = freshness(con)
        product = con.execute("SELECT nombre FROM productos WHERE sku=?", (sku,)).fetchone()
        rows = con.execute("SELECT fecha, centimos, stock, contenido_g FROM precios WHERE sku=? ORDER BY fecha", (sku,)).fetchall()
    if not product:
        return "Ese producto ya no está en la web de HSN." + state
    events = []
    for a, b in zip(rows, rows[1:]):
        parts = []
        same_pack = a["contenido_g"] is None or b["contenido_g"] is None or a["contenido_g"] == b["contenido_g"]
        if same_pack and a["centimos"] is not None and b["centimos"] is not None and a["centimos"] != b["centimos"]:
            parts.append(f"{arrow(a['centimos'], b['centimos'])} {c.euros(a['centimos'])} → <b>{c.euros(b['centimos'])}</b> "
                         f"({pct(a['centimos'], b['centimos']):+d} %)")
        if a["stock"] != b["stock"]:
            parts.append("✅ vuelve el stock" if b["stock"] == "IN_STOCK" else "❌ se agota")
        if parts:
            events.append(f"{dm(b['fecha'])} · " + " · ".join(parts))
    head = f"<b>🗓️ Cambios de precio de {esc(product['nombre'] or sku, 80)}</b>"
    if not rows:
        return f"{head}\nAún no tengo datos de este producto.{state}"
    if not events:
        return f"{head}\nSin cambios desde el {dm(rows[0]['fecha'])} ({len(rows)} día{'s' if len(rows) != 1 else ''} mirando).{state}"
    events.reverse()
    shown = events[:40]
    more = [f"… y {len(events) - 40} cambios más antiguos"] if len(events) > 40 else []
    return "\n".join([head, *shown, *more]) + state


def follow(chat: int | str, sku: str) -> str:
    with db_readonly() as con:
        product = con.execute("SELECT nombre FROM productos WHERE sku=?", (sku,)).fetchone()
        latest = c.fechas_recientes(con, 1)
    if not product:
        return "Ese producto ya no está en la web de HSN."
    with subs_db() as s:
        if s.execute("SELECT 1 FROM suscripciones WHERE chat=? AND sku=?", (chat, sku)).fetchone():
            return f"Ya sigues <b>{esc(product['nombre'])}</b>."
        n = s.execute("SELECT count(*) FROM suscripciones WHERE chat=?", (chat,)).fetchone()[0]
        if n >= MAX_SUBS:
            return f"Ya sigues {MAX_SUBS} productos. Abre uno en /mis y toca 🔕 Dejar."
        s.execute("INSERT INTO suscripciones (chat, sku, desde) VALUES (?, ?, ?)", (chat, sku, c.ahora()))
        if latest:  # a chat starts at the latest photo: no digests about days before it followed anything
            s.execute(f"INSERT OR {'REPLACE' if n == 0 else 'IGNORE'} INTO estado (clave, valor) VALUES (?, ?)",
                      (f"resumen:{chat}", latest[0]))
    if get_settings(chat)["modo"] == "todo":
        what = "Te escribo si cambia su precio o su stock."
    else:
        what = "Te escribo cuando llegue a su precio más bajo visto, vuelva el stock o llegue a tu 🎯."
    return f"🔔 Sigues <b>{esc(product['nombre'])}</b>. {what}"


def unfollow(chat: int | str, sku: str) -> None:
    """Leaving a product also drops its target and a pending «type your target» for it."""
    with subs_db() as s:
        s.execute("DELETE FROM suscripciones WHERE chat=? AND sku=?", (chat, sku))
        s.execute("DELETE FROM objetivos WHERE chat=? AND sku=?", (chat, sku))
    if (WAITING.get(str(chat)) or ("",))[0] == sku:
        WAITING.pop(str(chat), None)


def forget(chat: int | str) -> None:
    """Everything stored about one chat: subscriptions, settings and targets."""
    with subs_db() as s:
        for table in ("suscripciones", "ajustes", "objetivos"):
            s.execute(f"DELETE FROM {table} WHERE chat=?", (chat,))
        s.execute("DELETE FROM estado WHERE clave=?", (f"resumen:{chat}",))
    WAITING.pop(str(chat), None)


def set_target(chat: int | str, sku: str, cents: int) -> str | None:
    """Store the target (following the product if needed); returns an error message or None."""
    if not following(chat, sku):
        note = follow(chat, sku)
        if not following(chat, sku):
            return note
    with subs_db() as s:
        s.execute("INSERT OR REPLACE INTO objetivos (chat, sku, centimos) VALUES (?, ?, ?)", (chat, sku, cents))
    return None


def target_menu(chat: int | str, sku: str, typing: bool = True) -> tuple[str, dict | None]:
    """The 🎯 prompt. The preset buttons carry the cents they show; `typing` is False in groups (plain text is ignored there)."""
    if not SKU_RE.fullmatch(sku):
        return "Ese producto no existe.", None
    with db_readonly() as con:
        product = con.execute("SELECT nombre FROM productos WHERE sku=?", (sku,)).fetchone()
        last = con.execute("SELECT centimos FROM precios WHERE sku=? ORDER BY fecha DESC LIMIT 1", (sku,)).fetchone()
    if not product or last is None or last["centimos"] is None:
        return "Ese producto ya no está en la web de HSN.", None
    now = last["centimos"]
    current = get_target(chat, sku)
    text = (f"🎯 <b>¿A qué precio te aviso?</b>\nAhora: <b>{c.euros(now)}</b>. Toca uno"
            + (" o escribe el precio (ej. 49,90)." if typing else ".")
            + (f"\nTu aviso actual: <b>{c.euros(current)}</b>." if current is not None else ""))
    cents = [(p, round(now * (100 - p) / 100)) for p in (5, 10, 15)]
    rows = [[{"text": f"-{p} % · {c.euros(v)}", "callback_data": f"k|{sku}|{v}"} for p, v in cents if v > 0]]
    if current is not None:
        rows.append([{"text": "🗑️ Quitar aviso", "callback_data": f"q|{sku}"}])
    if typing:
        rows.append([{"text": "✖️ Cancelar", "callback_data": f"x|{sku}"}])
    return text, {"inline_keyboard": rows}


def clean_settings(row: dict) -> dict:
    """Old rows may say «bajadas» (the retired middle mode): it reads as the new default."""
    return {**row, "modo": row["modo"] if row["modo"] in MODOS else DEFAULTS["modo"]}


def get_settings(chat: int | str) -> dict:
    with subs_db() as s:
        row = s.execute("SELECT modo, stock, umbral, pausa FROM ajustes WHERE chat=?", (chat,)).fetchone()
    return clean_settings(dict(zip(DEFAULTS, row))) if row else dict(DEFAULTS)


def set_setting(chat: int | str, key: str, value: str | int) -> bool:
    """Change one /ajustes value; False when the key or value is not one of the offered buttons."""
    ok = {"modo": value in MODOS, "pausa": value in (0, 1)}
    if not ok.get(key):
        return False
    with subs_db() as s:
        s.execute("INSERT OR IGNORE INTO ajustes (chat) VALUES (?)", (chat,))
        s.execute(f"UPDATE ajustes SET {key}=? WHERE chat=?", (value, chat))  # key comes from the whitelist above
    return True


def settings_page(chat: int | str) -> tuple[str, dict]:
    """Two ways to be told, plus pause. The % threshold stays at its 1 % default, unshown."""
    st = get_settings(chat)
    text = ("<b>⚙️ Avisos</b>\n"
            f"Te escribo: <b>{MODOS[st['modo']]}</b>\n"
            "🏆 Solo buenos precios: nuevo precio más bajo visto, vuelve el stock, tu 🎯, ya no está en la web.\n"
            "🔔 Cualquier cambio: además bajadas, subidas y agotados.\n"
            f"<b>{'⏸️ En pausa' if st['pausa'] else '▶️ Activos'}</b>")
    rows = [[{"text": ("✓ " if st["modo"] == k else "") + v, "callback_data": f"a|m|{k}"}] for k, v in MODOS.items()]
    rows.append([{"text": "▶️ Reanudar" if st["pausa"] else "⏸️ Pausar", "callback_data": f"a|p|{0 if st['pausa'] else 1}"}])
    return text, {"inline_keyboard": rows}


def mine_page(chat: int | str, page: int = 0) -> tuple[str, dict | None]:
    with subs_db() as s:
        skus = [r[0] for r in s.execute("SELECT sku FROM suscripciones WHERE chat=? ORDER BY desde, sku", (chat,))]
        targets = dict(s.execute("SELECT sku, centimos FROM objetivos WHERE chat=?", (chat,)).fetchall())
    if not skus:
        return "No sigues nada todavía. Escríbeme el nombre de un producto, o usa /buscar, y toca «🔔 Seguir».", None
    with db_readonly() as con:
        _, state = freshness(con)
        dates = c.fechas_recientes(con, 2)
        latest, previous = dates[0] if dates else "", dates[1] if len(dates) > 1 else ""
        info = {r["sku"]: r for r in con.execute(
            f"""SELECT p.sku, p.nombre, p.variante, p.tipo, h.centimos, h.stock, a.stock AS prev_stock,
                       a.centimos AS prev_raw, CASE WHEN {c.MISMA_CANTIDAD} THEN a.centimos END AS prev
                  FROM productos p
                  LEFT JOIN precios h ON h.sku = p.sku AND h.fecha = ?
                  LEFT JOIN precios a ON a.sku = p.sku AND a.fecha = ?
                 WHERE p.sku IN ({','.join('?' * len(skus))})""", (latest, previous, *skus))}
        base = c.minimos(con, latest, skus) if latest else {}
    pages = (len(skus) + 10 - 1) // 10
    page = max(0, min(page, pages - 1))
    rows = []
    for sku in skus[page * 10:(page + 1) * 10]:
        r = info.get(sku)
        if r is None or r["centimos"] is None:
            rows.append([{"text": f"🚫 {label(r, 56) if r else sku}", "callback_data": f"s|{sku}"}])
            continue
        marks = arrow(r["prev"], r["centimos"])
        pack_changed = r["prev"] is None and r["prev_raw"] is not None
        if not pack_changed and c.entra_en_minimo(r["centimos"], r["stock"], r["prev"], r["prev_stock"], base.get(sku)):
            marks += "🏆"
        if sku in targets:
            marks += "🎯"
        if r["stock"] != "IN_STOCK":
            marks += "❌"
        head = f"{marks + ' ' if marks else ''}{desde(r['centimos'], r['tipo'])} · "
        rows.append([{"text": head + label(r, max(12, 60 - len(head))), "callback_data": f"s|{sku}"}])
    if buttons := nav("m|", page, pages):
        rows.append(buttons)
    n = len(skus)
    text = (f"<b>Sigues {n} producto{'s' if n != 1 else ''}.</b> Toca uno para verlo o dejar de seguirlo.\n"
            "⬇️ bajó · ⬆️ subió · 🏆 llega a su precio más bajo visto · ❌ agotado · 🎯 tu aviso · 🚫 ya no está en la web" + state)
    return text, {"inline_keyboard": rows}


def digest_data(con: sqlite3.Connection, old: str, new: str) -> dict[str, dict]:
    """SKU -> what the two photos say about it: every SKU of EITHER photo (a product that left the web and came back
    must still be judged). Absent from the old photo = unavailable then (`prev_stock` None); `ahora` is None when it
    is gone from the new one.

    `prev` is None when the net quantity changed between the photos (a different pack is not a price move);
    `base`/`fotos` are the in-stock comparable history before the new photo."""
    rows = con.execute(
        f"""SELECT s.sku, p.nombre, p.tipo, h.centimos AS ahora, h.stock AS ahora_stock, a.stock AS prev_stock,
                   CASE WHEN {c.MISMA_CANTIDAD} THEN a.centimos END AS prev, a.centimos AS prev_raw,
                   a.tachado_centimos AS prev_ref, h.tachado_centimos AS ahora_ref
              FROM (SELECT sku FROM precios WHERE fecha = :old UNION SELECT sku FROM precios WHERE fecha = :new) s
              JOIN productos p ON p.sku = s.sku
              LEFT JOIN precios a ON a.sku = s.sku AND a.fecha = :old
              LEFT JOIN precios h ON h.sku = s.sku AND h.fecha = :new""", {"old": old, "new": new}).fetchall()
    base = c.minimos(con, new)
    return {r["sku"]: {**dict(r), "base": (base.get(r["sku"]) or {}).get("minimo"),
                       "fotos": (base.get(r["sku"]) or {}).get("fotos", 0)} for r in rows}


SECTIONS = (("objetivo", "🎯 ¡TU PRECIO!"), ("minimos", "🏆 LO MÁS BARATO VISTO"), ("bajadas", "⬇️ BAJAN"),
            ("subidas", "⬆️ SUBEN"), ("referencia", "🏷️ TACHADO EN LA WEB"), ("vuelve", "✅ VUELVE EL STOCK"),
            ("agota", "❌ SE AGOTÓ"), ("fuera", "🚫 YA NO ESTÁ EN LA WEB"))
MORE = "… y más: /mis"
FOOTER = "👉 /mis para ver todo"


def build_digest(new: str, skus: list[str], items: dict, settings: dict, targets: dict[str, int]) -> str | None:
    """The grouped message for one chat, or None when nothing qualifies under its /ajustes. Pure: no I/O.

    «🏆 Solo buenos precios» (default): a price that ENTERS the lowest seen (see c.entra_en_minimo), the stock
    coming back, a reached 🎯, a product gone from the web. «🔔 Cualquier cambio» adds drops, rises and sell-outs.
    HSN's crossed-out price is shown as a neutral line only when the message is sent for another reason."""
    if settings["pausa"]:
        return None
    todo = settings["modo"] == "todo"
    sections: dict[str, list[str]] = {key: [] for key, _ in SECTIONS}
    for sku in skus:
        r = items.get(sku)
        if r is None:
            continue
        name = esc(r["nombre"] or sku, 80)
        prev, ahora = r["prev"], r["ahora"]
        if ahora is None:
            if r["prev_stock"] is not None:  # it was in the old photo and is not in the new one
                sections["fuera"].append(f"• {name}")
            continue
        now = desde(ahora, r.get("tipo"))
        in_stock = r["ahora_stock"] == "IN_STOCK"
        if (prev is not None and ahora == prev and r.get("prev_ref") and r.get("ahora_ref")
                and r["prev_ref"] != r["ahora_ref"]):  # collected first: no branch below may skip it
            sections["referencia"].append(
                f"• {name}: tachado en la web {c.euros(r['prev_ref'])} → {c.euros(r['ahora_ref'])}")
        target = targets.get(sku)
        # a target fires on ENTERING "in stock and at/below target", not on every later move under it
        was_there = (target is not None and r["prev_stock"] == "IN_STOCK" and r["prev_raw"] is not None
                     and r["prev_raw"] <= target)
        if target is not None and ahora <= target and in_stock and not was_there:
            sections["objetivo"].append(f"• {name}: <b>{now}</b> (tu aviso: {c.euros(target)})")
            continue  # the target already says it all: no second line for the same product
        moved = prev is not None and ahora != prev
        # A zero old price has no percentage: any change from it passes the threshold and shows no "%".
        big = not moved or settings["umbral"] == 0 or prev == 0 or abs(ahora - prev) * 100 / prev >= settings["umbral"]
        pack_changed = prev is None and r["prev_raw"] is not None
        base = {"minimo": r["base"], "fotos": r.get("fotos", 0)} if r.get("base") is not None else None
        prev_ok = prev if r["prev_stock"] == "IN_STOCK" else None
        # the umbral never filters an entry into the lowest seen price
        if not pack_changed and c.entra_en_minimo(ahora, r["ahora_stock"], prev_ok, r["prev_stock"], base):
            change = f" ({pct(prev, ahora):+d} %)" if prev and moved else ""
            sections["minimos"].append(f"• {name}: {c.euros(prev)} → <b>{now}</b>{change}" if moved
                                       else f"• {name}: <b>{now}</b>")
            continue
        if moved and big and todo:
            change = f" ({pct(prev, ahora):+d} %)" if prev else ""
            line = f"• {name}: {c.euros(prev)} → <b>{now}</b>{change}"
            if ahora < prev and in_stock:
                sections["bajadas"].append(line)
            elif ahora > prev:
                sections["subidas"].append(line)
        if r["prev_stock"] != "IN_STOCK" and in_stock:
            sections["vuelve"].append(f"• {name}: {now}")
        if todo and r["prev_stock"] == "IN_STOCK" and r["ahora_stock"] == "OUT_OF_STOCK":
            sections["agota"].append(f"• {name}")
    if not any(v for k, v in sections.items() if k != "referencia"):
        return None  # a changed crossed-out price never sends a message by itself
    head = f"<b>🛒 Tus productos en HSN · {dm(new)}</b>"
    budget = MAX_TEXT - len(MORE) - len(FOOTER) - 60  # room for the cut mark, the footer and joins
    out, used, cut = [head], len(head), False
    for key, title in SECTIONS:
        pending = f"\n<b>{title}</b>"
        for line in sections[key]:
            need = len(line) + 1 + (len(pending) + 1 if pending else 0)
            if used + need > budget:
                cut = True
                break
            if pending:
                out.append(pending)
                used += len(pending) + 1
                pending = ""
            out.append(line)
            used += len(line) + 1
        if cut:
            break
    if cut:
        out.append(MORE)
    out.append("\n" + FOOTER)
    return "\n".join(out)


def send_digests(token: str, old: str, new: str, only: set[int] | None = None) -> int:
    """One grouped message per subscriber (or only the chats in `only`), filtered by their /ajustes. Returns
    messages sent. A chat's own mark resumen:<chat> moves to `new` once its send worked or there was nothing to send."""
    with subs_db() as s:
        subs = s.execute("SELECT chat, sku FROM suscripciones ORDER BY chat, desde").fetchall()
        targets: dict[int, dict[str, int]] = {}
        for chat, sku, cents in s.execute("SELECT chat, sku, centimos FROM objetivos"):
            targets.setdefault(chat, {})[sku] = cents
        settings = {row[0]: clean_settings(dict(zip(DEFAULTS, row[1:]))) for row in
                    s.execute("SELECT chat, modo, stock, umbral, pausa FROM ajustes")}
    if not subs:
        return 0
    with db_readonly() as con:
        items = digest_data(con, old, new)
    by_chat: dict[int, list[str]] = {}
    for chat, sku in subs:
        by_chat.setdefault(chat, []).append(sku)
    sent = 0
    for chat, skus in by_chat.items():
        if only is not None and chat not in only:
            continue
        with subs_db() as s:
            done = s.execute("SELECT valor FROM estado WHERE clave=?", (f"resumen:{chat}",)).fetchone()
        if done and done[0] >= new:
            continue
        text = build_digest(new, skus, items, settings.get(chat, dict(DEFAULTS)), targets.get(chat, {}))
        try:
            if text is not None:
                send(token, chat, "private" if chat > 0 else "group", text)
                sent += 1
            with subs_db() as s:  # only after the send went through (or there was nothing to send)
                s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES (?, ?)", (f"resumen:{chat}", new))
        except TelegramError as e:
            if e.code == 403:  # blocked the bot or left the group: nobody to write to, keep nothing
                forget(chat)
            elif e.code is not None and 400 <= e.code < 500 and e.code != 429:
                # a rejection that will not change by itself (chat not found, no rights): skip this date, say it once
                print(f"Resumen no entregado, se salta: {e}", file=sys.stderr)
                with subs_db() as s:
                    s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES (?, ?)", (f"resumen:{chat}", new))
            else:
                print(f"Resumen no entregado: {e}", file=sys.stderr)
        except (urllib.error.URLError, TimeoutError) as e:
            print(f"Resumen no entregado: {type(e).__name__}", file=sys.stderr)
    return sent


def maybe_digest(token: str) -> None:
    """After each new complete photo. Progress is per chat: resumen:<chat> is the last snapshot date a chat has
    completed (no key: the latest photo). Each chat walks its unfinished dates oldest first, each against the photo
    before it; a failed send stops that chat only. Global resumen = the slowest chat. A chat with no mark starts at the latest photo, never at an old global mark.
    A chat is marked only after its send (a crash after Telegram accepted a message can repeat it)."""
    with db_readonly() as con:
        dates = c.fechas_recientes(con, 31)  # newest first
    if len(dates) < 2:
        return
    with subs_db() as s:
        row = s.execute("SELECT valor FROM estado WHERE clave='resumen'").fetchone()
        if row is None:  # the very first start only takes the mark: no backlog to anyone
            s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen', ?)", (dates[0],))
            return
    glob = row[0]

    def positions() -> dict[int, str]:
        with subs_db() as s:
            marks = dict(s.execute("SELECT substr(clave, 9), valor FROM estado WHERE clave LIKE 'resumen:%'").fetchall())
            chats = [r[0] for r in s.execute("SELECT DISTINCT chat FROM suscripciones")]
        for ch in chats:
            if str(ch) not in marks:  # new or legacy chat: start at the latest photo
                with subs_db() as s:
                    s.execute("INSERT OR IGNORE INTO estado (clave, valor) VALUES (?, ?)", (f"resumen:{ch}", dates[0]))
                marks[str(ch)] = dates[0]
        return {ch: marks[str(ch)] for ch in chats}

    pos = positions()
    stopped: set[int] = set()
    for i in range(len(dates) - 2, -1, -1):  # shortcut: only the last 30 days of backlog are replayed
        new = dates[i]
        todo = {ch for ch, p in pos.items() if p < new and ch not in stopped}
        if not todo:
            continue
        send_digests(token, dates[i + 1], new, only=todo)
        after = positions()
        for ch in todo:
            if ch in after and after[ch] < new:
                stopped.add(ch)  # failed: this chat retries this date next poll, the others go on
        pos = after
    low = min(pos.values(), default=dates[0])
    if low > glob:
        with subs_db() as s:
            s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen', ?)", (low,))


def help_text() -> str:
    with db_readonly() as con:
        _, state = freshness(con)
    return ("👋 Te aviso cuando baja el precio de lo que compras en HSN.\n\n"
            "1️⃣ Escríbeme qué buscas, por ejemplo: evowhey chocolate\n"
            "2️⃣ Toca el producto y pulsa 🔔 Seguir\n"
            "3️⃣ Te escribo cuando llega a su precio más bajo visto o vuelve el stock\n\n"
            "/mis lo que sigues · /hoy bajadas de hoy · /ajustes avisos\n"
            "No es un servicio oficial de HSN." + state)


HELP_TOPICS = {
    "1": ("📖 Cómo leer una ficha",
          "📖 <b>Cómo leer una ficha</b>\n"
          "💶 Precio de hoy y ✅ hay stock (❌ agotado).\n"
          "⬇️ bajó · ⬆️ subió desde la última vez.\n"
          "🏷️ El precio tachado que HSN muestra en su web.\n"
          "🏆 Hoy es lo más barato que he visto con stock · 📉 el mínimo que vi.\n"
          "🟰 igual que eso · ⬆️ más caro que eso.\n"
          f"ℹ️ Hasta tener {c.MIN_FOTOS} días mirándolo aún no digo si es buen precio.\n"
          "Miro el precio una vez al día: «visto» es lo que he observado."),
    "2": ("🏷️ El precio tachado",
          "🏷️ <b>El precio tachado</b>\n"
          "Es el precio que HSN pone tachado en su web (HSN lo llama PVPR, Precio de Venta Público Recomendado). "
          "Yo miro el precio una vez al día y te enseño lo más barato que he visto, para que compares tú."),
    "3": ("🔔 Cómo funcionan los avisos",
          "🔔 <b>Cómo funcionan los avisos</b>\n"
          "Sigues un producto con 🔔 y recibes como mucho un mensaje al día.\n"
          "🏆 Solo buenos precios (lo normal): llega a su precio más bajo visto, ✅ vuelve el stock, 🎯 tu precio, 🚫 ya no está en la web.\n"
          "🔔 Cualquier cambio: además ⬇️ bajan, ⬆️ suben y ❌ se agotan.\n"
          "🏷️ Si HSN cambia su precio tachado, te lo cuento junto a otro aviso, nunca solo.\n"
          "Para dejar de seguir: /mis, abre el producto y toca 🔕 Dejar.\n"
          "⚙️ /ajustes: qué avisos quieres y pausa."),
    "4": ("🔒 Qué datos guardo",
          "🔒 <b>Qué datos guardo</b>\n"
          "Precios públicos de hsnstore.com, una vez al día: precio, tachado, % anunciado, tamaño y stock.\n"
          "De ti solo guardo el número de este chat, lo que sigues, tus avisos de precio y tus ajustes.\n"
          "No guardo tus mensajes.\n"
          "🗑️ /borrar lo elimina todo.\n"
          "Rige la <a href=\"https://telegram.org/privacy-tpa\">política de privacidad de bots de Telegram</a>.\n"
          "No es un servicio de HSN."),
}


def help_menu() -> dict:
    rows = [[{"text": label, "callback_data": f"i|{k}"}] for k, (label, _) in HELP_TOPICS.items()]
    return {"inline_keyboard": rows}


def help_page(topic: str) -> tuple[str, dict] | None:
    """The /ayuda message: topic "0" is the menu, "1".."4" an explanation with a back button; None if unknown."""
    if topic == "0":
        return help_text(), help_menu()
    if topic in HELP_TOPICS:
        return HELP_TOPICS[topic][1], {"inline_keyboard": [[{"text": "⬅️ Volver", "callback_data": "i|0"}]]}
    return None


def api(token: str, method: str, data: dict, timeout: int = 40, photo: bytes | None = None) -> dict:
    if photo is None:
        body = json.dumps(data, ensure_ascii=False).encode()
        ctype = "application/json"
    else:
        boundary = uuid.uuid4().hex
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'
                 f'{v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}\r\n'.encode()
                 for k, v in data.items()]
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="precio.png"\r\n'
                     f'Content-Type: image/png\r\n\r\n'.encode() + photo + f"\r\n--{boundary}--\r\n".encode())
        body = b"".join(parts)
        ctype = f"multipart/form-data; boundary={boundary}"
    while True:
        req = urllib.request.Request(API.format(token, method), data=body, headers={"Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                result = json.load(response)
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read())
                retry = (detail.get("parameters") or {}).get("retry_after")
            except (ValueError, OSError):
                retry = None
            if retry:
                interruptible_wait(max(1, int(retry)))
                continue
            raise TelegramError(e.code, method) from None
        if result.get("ok"):
            return result["result"]
        retry = (result.get("parameters") or {}).get("retry_after")
        if retry:
            interruptible_wait(max(1, int(retry)))
            continue
        raise TelegramError(result.get("error_code"), method)


def safe_message(text: str) -> str:
    return text if len(text) <= MAX_TEXT else "La respuesta supera el límite de Telegram. Prueba una búsqueda más concreta."


def send(token: str, chat: int | str, chat_type: str, text: str, keyboard: dict | None = None,
         photo: bytes | None = None) -> None:
    pace(chat, chat_type)
    if photo and len(text) <= MAX_CAPTION:
        payload = {"chat_id": str(chat), "caption": text, "parse_mode": "HTML"}
        if keyboard:
            payload["reply_markup"] = keyboard
        try:
            api(token, "sendPhoto", payload, timeout=30, photo=photo)
            return
        except TelegramError as e:
            if e.code in (403, 429):
                raise
            # any other rejection of the photo: the text card still goes out below
    if len(text) > MAX_TEXT:
        text, keyboard = safe_message(text), None
    payload = {"chat_id": chat, "text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
    if keyboard:
        payload["reply_markup"] = keyboard
    api(token, "sendMessage", payload, timeout=15)


def blocked_cleanup(chat: int | str, e: TelegramError) -> bool:
    """403 = the user blocked the bot or left the group: keep nothing. True when it was a 403."""
    if e.code != 403:
        return False
    try:
        forget(chat)
    except sqlite3.Error as err:
        print(f"Limpieza no completada: {type(err).__name__}", file=sys.stderr)
    return True


def command(token: str, chat: int | str, chat_type: str, raw: str) -> None:
    try:
        handle_command(token, chat, chat_type, raw)
    except TelegramError as e:
        if not blocked_cleanup(chat, e):
            raise


def handle_command(token: str, chat: int | str, chat_type: str, raw: str) -> None:
    cmd, _, arg = raw.strip().partition(" ")
    cmd = cmd.split("@", 1)[0].lower()
    arg = arg.strip()
    try:
        waiting = WAITING.get(str(chat))
        if cmd.startswith("/"):
            WAITING.pop(str(chat), None)  # any command cancels "type your target"
        elif waiting and waiting[1] > time.monotonic():
            WAITING.pop(str(chat), None)
            cents = parse_amount(raw)
            if cents is None:  # not an amount: they changed their mind, it is a search
                send(token, chat, chat_type, *search_reply(chat, raw))
                return
            if (error := set_target(chat, waiting[0], cents)) is not None:
                send(token, chat, chat_type, error)
            else:
                send(token, chat, chat_type, *product_card(chat, waiting[0]))
            return
        else:
            WAITING.pop(str(chat), None)
        if not cmd.startswith("/"):
            send(token, chat, chat_type, *search_reply(chat, raw))
        elif cmd == "/ajustes":
            send(token, chat, chat_type, *settings_page(chat))
        elif cmd in ("/start", "/ayuda", "/help"):
            send(token, chat, chat_type, *help_page("0"))
        elif cmd == "/hoy":
            with db_readonly() as con:
                dates = c.fechas_recientes(con)
            if len(dates) < 2:
                send(token, chat, chat_type, "Aún no puedo comparar: vuelve mañana.")
            else:
                send(token, chat, chat_type, *today_page(dates[1], dates[0], 0))
        elif cmd == "/buscar":
            send(token, chat, chat_type, *search_reply(chat, arg))
        elif cmd in ("/historial", "/hist", "/seguir"):
            with db_readonly() as con:
                hits = resolve(con, arg, 2) if arg else []
            if len(hits) != 1:
                verb = "seguir" if cmd == "/seguir" else "ver"
                send(token, chat, chat_type, *search_page(arg, intro=f"Elige cuál quieres {verb}. "))
            elif cmd == "/seguir":
                send(token, chat, chat_type, follow(chat, hits[0]["sku"]))
            else:
                send(token, chat, chat_type, history_text(hits[0]["sku"]))
        elif cmd == "/dejar":
            with subs_db() as s:
                mine = {r[0] for r in s.execute("SELECT sku FROM suscripciones WHERE chat=?", (chat,))}
            with db_readonly() as con:
                hits = [r for r in resolve(con, arg) if r["sku"] in mine] if arg else []
            if len(hits) == 1:
                unfollow(chat, hits[0]["sku"])
                send(token, chat, chat_type, f"🔕 Ya no sigues <b>{esc(hits[0]['nombre'])}</b>.")
            else:
                send(token, chat, chat_type, *mine_page(chat))
        elif cmd == "/mis":
            send(token, chat, chat_type, *mine_page(chat))
        elif cmd == "/borrar":
            forget(chat)
            send(token, chat, chat_type, "Borrado: ya no guardo nada de este chat.")
        else:
            send(token, chat, chat_type, "No reconozco ese comando. Prueba /ayuda.")
    except sqlite3.Error:
        send(token, chat, chat_type, "Ahora no puedo, prueba en un minuto.")


def callback(token: str, query: dict) -> None:
    chat = ((query.get("message") or {}).get("chat") or {}).get("id")
    try:
        handle_callback(token, query)
    except TelegramError as e:
        if not blocked_cleanup(chat, e):  # a failed edit/send must not lose the rest of the update batch
            print(f"Callback no completado: {e}", file=sys.stderr)


def handle_callback(token: str, query: dict) -> None:
    message = query.get("message") or {}
    chat_info = message.get("chat") or {}
    chat = chat_info.get("id")
    chat_type = chat_info.get("type", "private")
    mid = message.get("message_id")
    bits = str(query.get("data", "")).split("|")
    # Acknowledge before opening SQLite or editing; Telegram clients otherwise keep a spinner running.
    try:
        api(token, "answerCallbackQuery", {"callback_query_id": query.get("id")}, timeout=10)
    except TelegramError:
        pass  # a stale tap (bot was down) is rejected here; its action must still run
    try:
        sku_ok = len(bits) >= 2 and SKU_RE.fullmatch(bits[1]) is not None
        if bits[0] == "s" and len(bits) == 2 and sku_ok:
            text, keyboard, png = product_card(chat, bits[1])
            send(token, chat, chat_type, text, keyboard, png)
            return
        if bits[0] in ("f", "u") and len(bits) == 2 and sku_ok:
            if bits[0] == "f":
                note = follow(chat, bits[1])
            else:
                unfollow(chat, bits[1])
                note = "🔕 Dejado de seguir."
            send(token, chat, chat_type, note)  # first: the edit fails when the keyboard stays the same
            pace(chat, chat_type)
            api(token, "editMessageReplyMarkup", {"chat_id": chat, "message_id": mid,
                                                  "reply_markup": card_keyboard(chat, bits[1])}, timeout=15)
            return
        if bits[0] == "o" and len(bits) == 2 and sku_ok:
            private = chat_type == "private"  # in groups plain text is ignored: buttons only
            text, keyboard = target_menu(chat, bits[1], private)
            if keyboard and private:
                WAITING[str(chat)] = (bits[1], time.monotonic() + TARGET_WAIT)
            send(token, chat, chat_type, text, keyboard)
            return
        if bits[0] == "k" and len(bits) == 3 and sku_ok and bits[2].isdigit():
            cents = int(bits[2])  # the amount printed on the button, whatever the price is now
            if not 0 < cents <= round(MAX_TARGET * 100):
                send(token, chat, chat_type, "Ese botón ya no vale. Usa /ayuda.")
                return
            WAITING.pop(str(chat), None)
            if (error := set_target(chat, bits[1], cents)) is not None:
                send(token, chat, chat_type, error)
                return
            pace(chat, chat_type)
            api(token, "editMessageReplyMarkup", {"chat_id": chat, "message_id": mid, "reply_markup": {"inline_keyboard": []}},
                timeout=15)
            send(token, chat, chat_type, *product_card(chat, bits[1]))
            return
        if bits[0] == "x" and len(bits) == 2 and sku_ok:
            WAITING.pop(str(chat), None)
            pace(chat, chat_type)
            api(token, "editMessageReplyMarkup", {"chat_id": chat, "message_id": mid, "reply_markup": {"inline_keyboard": []}},
                timeout=15)
            kept = get_target(chat, bits[1])  # cancelling the menu never removes a target
            send(token, chat, chat_type, f"👌 Se queda tu aviso de {c.euros(kept)}." if kept else "👌 Sin aviso de precio.")
            return
        if bits[0] == "p" and len(bits) == 2 and sku_ok:
            send(token, chat, chat_type, *variants_page(bits[1]))
            return
        if bits[0] == "q" and len(bits) == 2 and sku_ok:
            WAITING.pop(str(chat), None)
            with subs_db() as s:
                s.execute("DELETE FROM objetivos WHERE chat=? AND sku=?", (chat, bits[1]))
            pace(chat, chat_type)
            api(token, "editMessageReplyMarkup", {"chat_id": chat, "message_id": mid, "reply_markup": {"inline_keyboard": []}},
                timeout=15)
            send(token, chat, chat_type, "🗑️ Aviso quitado. Sigues el producto.")
            return
        if bits[0] == "g" and len(bits) == 3 and sku_ok and bits[2] in ("30", "90", "all"):
            caption, png = chart_range(bits[1], None if bits[2] == "all" else int(bits[2]))
            send(token, chat, chat_type, caption, None, png)
            return
        if bits[0] == "z" and len(bits) == 2 and sku_ok:
            mine = purchases_chart(chat, bits[1])
            if mine is None:  # not the owner's chat, or nothing bought: same answer as any dead button
                send(token, chat, chat_type, "Ese botón ya no vale. Usa /ayuda.")
            else:
                send(token, chat, chat_type, mine[0], None, mine[1])
            return
        if bits[0] == "i" and len(bits) == 2 and (bits[1] == "n" or bits[1] in ("0", *HELP_TOPICS)):
            if bits[1] == "n":  # from a card (a photo message, which cannot become text): open the menu below it
                send(token, chat, chat_type, *help_page("0"))
                return
            text, keyboard = help_page(bits[1])
            pace(chat, chat_type)
            try:
                api(token, "editMessageText", {"chat_id": chat, "message_id": mid, "text": text, "parse_mode": "HTML",
                                               "link_preview_options": {"is_disabled": True},
                                               "reply_markup": keyboard}, timeout=15)
            except TelegramError as e:
                if e.code != 400:  # 400 = nothing to change (same button tapped twice)
                    raise
            return
        if bits[0] == "c" and len(bits) == 2 and sku_ok:
            send(token, chat, chat_type, history_text(bits[1]))
            return
        if bits[0] == "a" and len(bits) == 3 and bits[1] in ("m", "p"):
            key = {"m": "modo", "p": "pausa"}[bits[1]]
            value: str | int = bits[2] if key == "modo" else int(bits[2])
            if set_setting(chat, key, value):
                text, keyboard = settings_page(chat)
                pace(chat, chat_type)
                try:
                    api(token, "editMessageText", {"chat_id": chat, "message_id": mid, "text": text, "parse_mode": "HTML",
                                                   "reply_markup": keyboard}, timeout=15)
                except TelegramError as e:
                    if e.code != 400:  # 400 = nothing to change (same button tapped twice)
                        raise
                return
        if bits[0] == "m" and len(bits) == 2:
            text, keyboard = mine_page(chat, int(bits[1]))
        elif bits[0] == "b" and len(bits) == 3:
            text, keyboard = search_page(bits[1], int(bits[2]))
        elif bits[0] == "v" and len(bits) == 3:
            text, keyboard = variants_page(bits[1], int(bits[2]))
        elif bits[0] == "h" and len(bits) == 4:
            text, keyboard = today_page(bits[1], bits[2], int(bits[3]))
        else:
            send(token, chat, chat_type, "Ese botón ya no vale. Usa /ayuda.")
            return
        payload = {"chat_id": chat, "message_id": mid, "text": safe_message(text), "parse_mode": "HTML",
                   "link_preview_options": {"is_disabled": True},
                   "reply_markup": keyboard if keyboard and len(text) <= MAX_TEXT else {"inline_keyboard": []}}
        pace(chat, chat_type)
        api(token, "editMessageText", payload, timeout=15)
    except TelegramError:
        raise  # callback() decides: 403 cleans up, the rest is logged
    except sqlite3.Error as e:
        print(f"Callback no completado: {type(e).__name__}", file=sys.stderr)
        send(token, chat, chat_type, "Ahora no puedo, prueba en un minuto.")
    except (ValueError, RuntimeError, urllib.error.URLError, TimeoutError) as e:
        # The callback has already been answered; avoid logging chat IDs or message content.
        print(f"Callback no completado: {type(e).__name__}", file=sys.stderr)


def main() -> int:
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    signal.signal(signal.SIGINT, lambda *_: STOP.set())
    token = os.environ.get("HSN_BOT_TOKEN", "")
    if not token:
        print("Falta HSN_BOT_TOKEN en el entorno.", file=sys.stderr)
        return 2
    offset = None
    try:
        webhook = api(token, "getWebhookInfo", {}, timeout=15)
        api(token, "setMyCommands", {"commands": [{"command": k, "description": v} for k, v in COMMANDS]}, timeout=15)
    except (urllib.error.URLError, RuntimeError, TimeoutError) as e:
        print(f"No se pudo comprobar la configuración de Telegram: {type(e).__name__}", file=sys.stderr)
        return 1
    if webhook.get("url"):
        print("Hay un webhook activo; desactívalo y vuelve a lanzar el bot para usar long polling.", file=sys.stderr)
        return 3
    while not STOP.is_set():
        try:
            updates = api(token, "getUpdates", {"timeout": 30, "limit": 50,
                                                  "allowed_updates": ["message", "callback_query"],
                                                  **({"offset": offset} if offset is not None else {})}, timeout=40)
            for update in updates:
                if STOP.is_set():
                    break
                offset = update["update_id"] + 1
                query = update.get("callback_query")
                if query:
                    callback(token, query)
                    continue
                message = update.get("message") or {}
                text = message.get("text", "")
                chat_info = message.get("chat") or {}
                chat = chat_info.get("id")
                chat_type = chat_info.get("type", "private")
                # Plain text is a search only in private chats; in groups the bot answers commands alone.
                if chat is not None and text and (text.startswith("/") or chat_type == "private"):
                    command(token, chat, chat_type, text)
            maybe_digest(token)  # last: without a price database the messages still get an answer
        except (urllib.error.URLError, TimeoutError, RuntimeError, sqlite3.Error) as e:
            # No updates, chat identifiers or credentials in logs.
            print(f"Telegram bot temporal error: {type(e).__name__}; retry in 5s", file=sys.stderr)
            interruptible_wait(5)
    return 0


def cli() -> int:
    parser = argparse.ArgumentParser(description="Run the HSN price and subscription bot in Telegram.")
    parser.parse_args()
    return main()


if __name__ == "__main__":
    raise SystemExit(cli())
