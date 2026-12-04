"""Piezas compartidas del monitor de precios de HSN: rutas, base de datos, dinero y nombres.

Solo biblioteca estandar: el trabajo diario tiene que correr sin nada instalado.
"""

from __future__ import annotations

import os
import re
import sqlite3
import tomllib
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

def settings() -> dict:
    root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    path = root / "hsn-precios" / "config.toml"
    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except FileNotFoundError:
        return {}


CONFIG = settings()


def setting(name: str, default: str = "") -> str:
    return os.environ.get(name, str(CONFIG.get(name, default)))


MADRID = ZoneInfo("Europe/Madrid")

# The date of a photo is the Madrid day (the shop's day), always.
RAIZ_DATOS = Path(setting("HSN_DATOS", str(Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "hsn-precios"))).expanduser()
RAIZ_ESTADO = Path(setting("HSN_ESTADO", str(Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "hsn-precios"))).expanduser()
BASE = RAIZ_DATOS / "precios.sqlite"
BLOQUEO = RAIZ_ESTADO / "motor.lock"
ULTIMA_RESPUESTA = RAIZ_ESTADO / "ultima-respuesta.json"
# Imported purchases live in bot.sqlite. An order can contain the same SKU on several lines.
COMPRAS_SCHEMA = """
CREATE TABLE IF NOT EXISTS compras (pedido TEXT NOT NULL, linea INTEGER NOT NULL, fecha TEXT NOT NULL,
  fecha_aprox INTEGER NOT NULL, sku TEXT NOT NULL, nombre TEXT, cantidad INTEGER NOT NULL,
  precio_unidad_centimos INTEGER NOT NULL, precio_efectivo_centimos INTEGER NOT NULL, descuentos TEXT NOT NULL,
  PRIMARY KEY (pedido, linea));
CREATE INDEX IF NOT EXISTS compras_sku ON compras (sku);
"""

ESQUEMA = """
CREATE TABLE IF NOT EXISTS fotos (
  fecha       TEXT PRIMARY KEY,
  captura_ts  TEXT NOT NULL,
  total_count INTEGER NOT NULL,
  filas       INTEGER NOT NULL,
  ok          INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS intentos (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  fecha    TEXT NOT NULL,
  inicio_ts TEXT NOT NULL,
  fin_ts   TEXT,
  resultado TEXT,
  error    TEXT
);
CREATE INDEX IF NOT EXISTS intentos_fecha ON intentos (fecha);
CREATE TABLE IF NOT EXISTS productos (
  sku         TEXT PRIMARY KEY,
  padre       TEXT,
  nombre      TEXT NOT NULL,
  nombre_norm TEXT NOT NULL,
  variante    TEXT,
  url         TEXT,
  visto       TEXT NOT NULL,
  tipo        TEXT
);
CREATE TABLE IF NOT EXISTS precios (
  sku             TEXT NOT NULL,
  fecha           TEXT NOT NULL,
  centimos        INTEGER,
  tachado_centimos INTEGER,
  moneda          TEXT,
  stock           TEXT,
  percent_off     REAL,
  contenido_g     INTEGER,
  PRIMARY KEY (sku, fecha)
);
CREATE INDEX IF NOT EXISTS precios_fecha ON precios (fecha);
"""


def conectar() -> sqlite3.Connection:
    """One connection per process, WAL and a bounded wait: the bot reads while the motor writes."""
    RAIZ_DATOS.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(BASE, timeout=10, isolation_level=None)  # autocommit: transactions are explicit
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=10000")
    con.row_factory = sqlite3.Row
    return con


# Columns added after the first photos: old rows keep NULL (HSN's own percent and the net quantity are unknown for them).
COLUMNAS_NUEVAS = {"percent_off": "REAL", "contenido_g": "INTEGER"}
COLUMNAS_NUEVAS_PRODUCTOS = {"tipo": "TEXT"}  # bundle / simple (HSN's type_id); NULL for variants and old rows


def crear_esquema(con: sqlite3.Connection) -> None:
    con.executescript(ESQUEMA)
    existentes = {r[1] for r in con.execute("PRAGMA table_info(precios)")}
    for nombre, tipo in COLUMNAS_NUEVAS.items():
        if nombre not in existentes:
            con.execute(f"ALTER TABLE precios ADD COLUMN {nombre} {tipo}")
    existentes = {r[1] for r in con.execute("PRAGMA table_info(productos)")}
    for nombre, tipo in COLUMNAS_NUEVAS_PRODUCTOS.items():
        if nombre not in existentes:
            con.execute(f"ALTER TABLE productos ADD COLUMN {nombre} {tipo}")


def hoy() -> str:
    return datetime.now(MADRID).strftime("%Y-%m-%d")


def ahora() -> str:
    return datetime.now(timezone.utc).astimezone(MADRID).isoformat(timespec="seconds")


def normalizar(texto: str) -> str:
    """Casefolded, accent-free, single-spaced: SQLite's LIKE does not strip accents."""
    sin = unicodedata.normalize("NFKD", texto or "")
    sin = "".join(c for c in sin if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", sin).strip().casefold()


def euros(cent: int | None) -> str:
    return "-" if cent is None else f"{cent / 100:.2f} €".replace(".", ",")


def guardar_respuesta(crudo: bytes, fecha: str) -> None:
    """Keep the raw answer of every attempt (and the Madrid day it was asked) so a code bug can be replayed
    without asking HSN again. The date file goes last: a crash in between leaves an undated answer, which is refused."""
    RAIZ_ESTADO.mkdir(parents=True, exist_ok=True)
    ULTIMA_RESPUESTA.with_suffix(".fecha").unlink(missing_ok=True)
    temporal = ULTIMA_RESPUESTA.with_suffix(".json.tmp")
    temporal.write_bytes(crudo)
    temporal.replace(ULTIMA_RESPUESTA)
    ULTIMA_RESPUESTA.with_suffix(".fecha").write_text(fecha)


def leer_respuesta(ruta: str | Path = ULTIMA_RESPUESTA) -> bytes:
    return Path(ruta).read_bytes()


def fecha_de_respuesta(ruta: str | Path = ULTIMA_RESPUESTA) -> str | None:
    """The day a saved answer was asked, or None for legacy/undated files."""
    try:
        return Path(ruta).with_suffix(".fecha").read_text().strip() or None
    except FileNotFoundError:
        return None


def intento_de_hoy(con: sqlite3.Connection, fecha: str) -> sqlite3.Row | None:
    """The day's attempt that used up its one request. A run that never reached HSN (DNS, connection refused) does not."""
    return con.execute("SELECT * FROM intentos WHERE fecha = ? AND COALESCE(resultado, '') != 'sin_respuesta' "
                       "ORDER BY id DESC LIMIT 1", (fecha,)).fetchone()


def captura_de_hoy(con: sqlite3.Connection, fecha: str) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM fotos WHERE fecha = ? AND ok = 1", (fecha,)).fetchone()


def apuntar_intento(con: sqlite3.Connection, fecha: str) -> int:
    """Written BEFORE going out to the internet: this is what stops a second download the same day."""
    cur = con.execute("INSERT INTO intentos (fecha, inicio_ts) VALUES (?, ?)", (fecha, ahora()))
    return cur.lastrowid


def cerrar_intento(con: sqlite3.Connection, id_intento: int, resultado: str, error: str | None = None) -> None:
    con.execute("UPDATE intentos SET fin_ts = ?, resultado = ?, error = ? WHERE id = ?",
                (ahora(), resultado, (error or "")[:500] or None, id_intento))


def guardar_foto(con: sqlite3.Connection, fecha: str, total_count: int, filas: list[dict]) -> None:
    """The whole photo or nothing: one transaction, and a failure leaves no half-written day."""
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute("INSERT INTO fotos (fecha, captura_ts, total_count, filas, ok) VALUES (?, ?, ?, ?, 1)",
                    (fecha, ahora(), total_count, len(filas)))
        con.executemany(
            """INSERT INTO productos (sku, padre, nombre, nombre_norm, variante, url, visto, tipo)
                 VALUES (:sku, :padre, :nombre, :nombre_norm, :variante, :url, :visto, :tipo)
               ON CONFLICT (sku) DO UPDATE SET
                 padre = excluded.padre, nombre = excluded.nombre, nombre_norm = excluded.nombre_norm,
                 variante = excluded.variante, url = excluded.url, visto = excluded.visto, tipo = excluded.tipo
               WHERE excluded.visto >= productos.visto""",
            filas)
        con.executemany(
            """INSERT INTO precios (sku, fecha, centimos, tachado_centimos, moneda, stock, percent_off, contenido_g)
                 VALUES (:sku, :fecha, :centimos, :tachado_centimos, :moneda, :stock, :percent_off, :contenido_g)""",
            [{**f, "fecha": fecha} for f in filas])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def completar_foto(con: sqlite3.Connection, fecha: str, filas: list[dict]) -> int:
    """Fill HSN's percent and the net quantity on rows of an existing photo that lack them; nothing else changes.

    Used to replay a saved answer over a day photographed before those columns existed. Returns rows touched."""
    con.execute("BEGIN IMMEDIATE")
    try:
        tocadas = 0
        for f in filas:
            tocadas += con.execute(
                """UPDATE precios SET percent_off = COALESCE(percent_off, :percent_off),
                                      contenido_g = COALESCE(contenido_g, :contenido_g)
                    WHERE sku = :sku AND fecha = :fecha
                      AND ((percent_off IS NULL AND :percent_off IS NOT NULL)
                           OR (contenido_g IS NULL AND :contenido_g IS NOT NULL))""",
                {**f, "fecha": fecha}).rowcount
            tocadas += con.execute("UPDATE productos SET tipo = :tipo WHERE sku = :sku AND tipo IS NULL AND :tipo IS NOT NULL",
                                   f).rowcount
        con.execute("COMMIT")
        return tocadas
    except Exception:
        con.execute("ROLLBACK")
        raise


MIN_FOTOS = 14  # fewer in-stock days than this (today included) is "poco historial"
# Same net quantity, or one side unknown (rows from before the column existed): a changed pack is never compared.
MISMA_CANTIDAD = "(a.contenido_g IS NULL OR h.contenido_g IS NULL OR a.contenido_g = h.contenido_g)"


def suficiente(fotos: int) -> bool:
    """Enough history to judge a price: `fotos` in-stock photos before the day judged, plus that day, reach MIN_FOTOS."""
    return fotos + 1 >= MIN_FOTOS


def minimos(con: sqlite3.Connection, dia: str, skus: list[str] | None = None) -> dict[str, dict]:
    """sku -> {minimo, maximo, fecha, fotos}: the lowest IN-STOCK price ever observed before D (D itself excluded) among
    rows with the same net quantity as D's row, and how many such photos there are. Computed on the fly, anchored to
    the photo date D and not to the clock. SKUs with no in-stock photo before D are absent."""
    q = f"""SELECT h.sku, a.centimos, a.fecha
              FROM precios h
              JOIN precios a ON a.sku = h.sku AND a.fecha < :dia
               AND a.stock = 'IN_STOCK' AND a.centimos IS NOT NULL
             WHERE h.fecha = :dia AND {MISMA_CANTIDAD}"""
    args: dict = {"dia": dia}
    if skus is not None:
        marcas = ",".join(f":s{i}" for i in range(len(skus)))
        q += f" AND h.sku IN ({marcas or 'NULL'})"
        args.update({f"s{i}": s for i, s in enumerate(skus)})
    out: dict[str, dict] = {}
    for sku, cent, fecha in con.execute(q, args):
        m = out.get(sku)
        if m is None:
            out[sku] = {"minimo": cent, "maximo": cent, "fecha": fecha, "fotos": 1}
            continue
        m["fotos"] += 1
        m["maximo"] = max(m["maximo"], cent)
        if cent < m["minimo"] or (cent == m["minimo"] and fecha > m["fecha"]):
            m["minimo"], m["fecha"] = cent, fecha  # the most recent day of the lowest price
    return out


def fechas_recientes(con: sqlite3.Connection, limite: int = 2) -> list[str]:
    return [r["fecha"] for r in con.execute(
        "SELECT fecha FROM fotos WHERE ok = 1 ORDER BY fecha DESC LIMIT ?", (limite,)).fetchall()]


def cambios(con: sqlite3.Connection, antes: str, ahora_: str) -> dict:
    """What moved between two complete photos. Never between two arbitrary days of one SKU."""
    q = """
    SELECT h.sku, p.nombre, p.variante,
           a.centimos AS antes_centimos, h.centimos AS ahora_centimos,
           a.tachado_centimos AS antes_tachado, h.tachado_centimos AS ahora_tachado,
           a.stock AS antes_stock, h.stock AS ahora_stock,
           a.contenido_g AS antes_cantidad, h.contenido_g AS ahora_cantidad
      FROM precios h
      JOIN productos p ON p.sku = h.sku
      LEFT JOIN precios a ON a.sku = h.sku AND a.fecha = :antes
     WHERE h.fecha = :ahora
    """
    filas = con.execute(q, {"antes": antes, "ahora": ahora_}).fetchall()
    subidas, bajadas, tachado, vuelven, se_agotan, nuevas = [], [], [], [], [], []
    for f in filas:
        cambio_de_pack = (f["antes_cantidad"] is not None and f["ahora_cantidad"] is not None
                          and f["antes_cantidad"] != f["ahora_cantidad"])
        if f["antes_centimos"] is None or cambio_de_pack:  # a different pack under the same SKU is not a price move
            nuevas.append(f)
            continue
        if f["ahora_centimos"] is not None and f["ahora_centimos"] > f["antes_centimos"]:
            subidas.append(f)
        elif f["ahora_centimos"] is not None and f["ahora_centimos"] < f["antes_centimos"]:
            bajadas.append(f)
        if f["antes_tachado"] != f["ahora_tachado"]:
            tachado.append(f)
        if f["antes_stock"] == "OUT_OF_STOCK" and f["ahora_stock"] == "IN_STOCK":
            vuelven.append(f)
        if f["antes_stock"] == "IN_STOCK" and f["ahora_stock"] == "OUT_OF_STOCK":
            se_agotan.append(f)
    fuera = con.execute(
        """SELECT a.sku, p.nombre, p.variante FROM precios a
             JOIN productos p ON p.sku = a.sku
            WHERE a.fecha = :antes AND a.sku NOT IN (SELECT sku FROM precios WHERE fecha = :ahora)""",
        {"antes": antes, "ahora": ahora_}).fetchall()
    return {"total": len(filas), "subidas": subidas, "bajadas": bajadas, "tachado": tachado,
            "vuelven": vuelven, "se_agotan": se_agotan, "nuevas": nuevas, "fuera": fuera}


def etiqueta(fila: sqlite3.Row | dict, campo: str = "nombre") -> str:
    """Display name of a row. `nombre` already carries the variant (motor.fila composes it once)."""
    return ((fila[campo] if isinstance(fila, sqlite3.Row) else fila.get(campo)) or "").strip()


def entra_en_minimo(ahora: int | None, stock: str | None, prev: int | None, prev_stock: str | None,
                    m: dict | None) -> bool:
    """A good price: today (in stock) is at or under the lowest comparable price seen before, with enough history,
    AND yesterday was not already there (higher, out of stock or absent: `prev` None). A promo that comes back to
    the same low fires each time it returns, but not every day it stays."""
    if not m or ahora is None or stock != "IN_STOCK" or not suficiente(m["fotos"]) or ahora > m["minimo"]:
        return False
    return not (prev_stock == "IN_STOCK" and prev is not None and prev <= ahora)
