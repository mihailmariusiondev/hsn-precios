#!/usr/bin/env python3
"""Comprobaciones reproducibles del motor, con datos inventados: no toca HSN ni la base real.

Uso:  python3 pruebas.py      (sale 0 si todo cuadra, 1 si algo falla)

Base de datos y estado van a un directorio temporal (HSN_DATOS / HSN_ESTADO, y TMPDIR si el sandbox
no deja escribir en /tmp), asi que la base buena no se roza. Cubre: validacion de la respuesta (tipos
de producto, importes, moneda y stock), una fila por SKU vendible, la diferencia entre dos fotos
completas y que una escritura fallida no deja restos, ni al primer INSERT ni a mitad.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime

_tmp = tempfile.mkdtemp(prefix="hsn-pruebas-")
os.environ["HSN_DATOS"] = os.path.join(_tmp, "datos")
os.environ["HSN_ESTADO"] = os.path.join(_tmp, "estado")

import urllib.request  # noqa: E402


def _sin_red(*a, **k):
    raise RuntimeError("pruebas.py nunca sale a la red: ni a HSN ni a Telegram")


def _network_audit(event, arguments):
    if event == "socket.connect":
        _sin_red()


sys.addaudithook(_network_audit)
urllib.request.urlopen = _sin_red
os.environ["HSN_OWNER_CHAT"] = "101"
os.environ["HSN_BOT_TOKEN"] = "token-falso-de-pruebas"  # never the live token, even if the shell exports it

import comun as c  # noqa: E402
import motor  # noqa: E402

DIA = "2026-10-15"
fallos = 0


def comprobar(condicion: bool, texto: str) -> None:
    global fallos
    print(("  ok  " if condicion else "  FALLA ") + texto)
    if not condicion:
        fallos += 1


def esperar_error(fn, trozo: str, texto: str) -> None:
    global fallos
    try:
        fn()
    except motor.DatoInvalido as e:
        comprobar(trozo in str(e), f"{texto} (dice: {e})")
        return
    except Exception as e:  # noqa: BLE001
        comprobar(False, f"{texto}: salio {type(e).__name__} en vez de DatoInvalido: {e}")
        return
    comprobar(False, f"{texto}: no fallo")


def producto(sku, final, regular, stock="IN_STOCK", tipo="simple", nombre="Producto", url="p", descuento=None):
    minimo = {"final_price": {"value": final, "currency": "EUR"}, "regular_price": {"value": regular, "currency": "EUR"}}
    if descuento is not None:
        minimo["discount"] = {"percent_off": descuento}
    return {"sku": sku, "name": nombre, "url_key": url, "type_id": tipo, "stock_status": stock,
            "price_range": {"minimum_price": minimo}}


def variante(sku, final, regular, stock="IN_STOCK", etiqueta="2Kg Vainilla", atributos=None, descuento=None):
    return {"attributes": atributos if atributos is not None else [{"label": etiqueta}],
            "product": producto(sku, final, regular, stock, descuento=descuento)}


def catalogo(items, total=None, paginas=1):
    return {"total_count": len(items) if total is None else total, "items": items,
            "page_info": {"page_size": 5000, "current_page": 1, "total_pages": paginas}}


def valida(items, **kw):
    return motor.validar(catalogo(items, **kw), DIA)


print(f"base de usar y tirar: {_tmp}")

print("1) una fila por SKU vendible (los tres tipos del catalogo real)")
filas = valida([
    producto("SIMPLE-1", 19.89, 34.90, nombre="Sucralosa en polvo"),
    producto("PACK-1", 27.77, 47.89, stock="OUT_OF_STOCK", tipo="bundle", nombre="Pack - Multivitamínico 360º"),
    {**producto("PADRE-1", 59.99, 89.99, tipo="configurable", nombre="Evowhey protein"),
     "variants": [variante("VAR-1", 59.99, 89.99, etiqueta="2Kg Vainilla"),
                  variante("VAR-2", 17.99, 27.99, stock="OUT_OF_STOCK", etiqueta="500g Fresa")]},
])
por_sku = {f["sku"]: f for f in filas}
comprobar(len(filas) == 4, f"4 filas vendibles (salieron {len(filas)})")
comprobar(set(por_sku) == {"SIMPLE-1", "PACK-1", "VAR-1", "VAR-2"}, "los SKU son los vendibles")
comprobar(por_sku["PACK-1"]["centimos"] == 2777 and por_sku["PACK-1"]["padre"] is None,
          "un bundle es una fila con su propio precio")
comprobar(all(por_sku[s]["padre"] == "PADRE-1" for s in ("VAR-1", "VAR-2")), "las variantes apuntan al padre")
comprobar(por_sku["SIMPLE-1"]["centimos"] == 1989 and por_sku["SIMPLE-1"]["tachado_centimos"] == 3490, "céntimos enteros")
comprobar(por_sku["VAR-1"]["nombre"] == "Evowhey protein 2Kg Vainilla", "nombre de variante = padre + etiqueta")
comprobar(c.normalizar("Albúmina de huevo") == "albumina de huevo", "nombre sin acentos para /buscar")

print("2) lo que no se puede tragar")
esperar_error(lambda: valida([producto("A", 1.0, 1.0)], total=99), "!= total_count", "items != total_count")
esperar_error(lambda: valida([producto("A", 1.0, 1.0), producto("A", 2.0, 2.0)]), "repetidos", "SKU repetidos")
esperar_error(lambda: valida([{**producto("P", 5.0, 5.0, tipo="configurable"), "variants": []}]),
              "no trae variantes", "configurable sin variantes")
esperar_error(lambda: valida([{**producto("D", 1.0, 1.0, tipo="bundle"), "variants": [variante("D-1", 1.0, 1.0)]}]),
              "forma desconocida", "tipo raro con variantes: forma desconocida")
esperar_error(lambda: valida([producto("C", 1.0, 1.0)], paginas=2), "2 paginas", "respuesta paginada")
sin_precio = producto("B", 1.0, 1.0)
sin_precio.pop("price_range")
esperar_error(lambda: valida([sin_precio]), "sin final_price", "producto sin price_range")
nulo = producto("E", 1.0, 1.0)
nulo["price_range"]["minimum_price"]["final_price"]["value"] = None
esperar_error(lambda: valida([nulo]), "sin final_price", "precio nulo")
negativo = producto("F", 1.0, 1.0)
negativo["price_range"]["minimum_price"]["final_price"]["value"] = -3.5
esperar_error(lambda: valida([negativo]), "no es un importe valido", "precio negativo")
ilocal = producto("G", 1.0, 1.0)
ilocal["price_range"]["minimum_price"]["final_price"]["value"] = "carísimo"
esperar_error(lambda: valida([ilocal]), "ilegible", "precio ilegible")
sin_stock = producto("H", 1.0, 1.0)
sin_stock["stock_status"] = None
esperar_error(lambda: valida([sin_stock]), "stock ausente", "stock ausente")
raro = producto("I", 1.0, 1.0)
raro["stock_status"] = "QUIZAS"
esperar_error(lambda: valida([raro]), "stock ausente o desconocido", "stock desconocido")
sin_moneda = producto("J", 1.0, 1.0)
sin_moneda["price_range"]["minimum_price"]["final_price"]["currency"] = None
esperar_error(lambda: valida([sin_moneda]), "moneda ausente", "moneda ausente")

print("3) dos fotos completas y su diferencia")
con = c.conectar()
c.crear_esquema(con)
c.guardar_foto(con, "2026-10-15", 4, valida([
    producto("X", 10.00, 20.00, nombre="Baja"),
    producto("Y", 20.00, 20.00, nombre="Sube"),
    producto("Z", 30.00, 30.00, stock="OUT_OF_STOCK", nombre="Vuelve"),
    producto("W", 40.00, 40.00, nombre="Fuera"),
]))
c.guardar_foto(con, "2026-10-16", 4, valida([
    producto("X", 8.00, 20.00, nombre="Baja"),
    producto("Y", 22.00, 25.00, nombre="Sube"),
    producto("Z", 30.00, 30.00, stock="IN_STOCK", nombre="Vuelve"),
    producto("N", 50.00, 50.00, nombre="Nueva"),
]))
d = c.cambios(con, "2026-10-15", "2026-10-16")
comprobar([f["sku"] for f in d["bajadas"]] == ["X"], "detecta una bajada")
comprobar([f["sku"] for f in d["subidas"]] == ["Y"], "detecta una subida")
comprobar([f["sku"] for f in d["tachado"]] == ["Y"], "detecta el tachado cambiado")
comprobar([f["sku"] for f in d["vuelven"]] == ["Z"], "detecta que vuelve el stock")
comprobar([f["sku"] for f in d["nuevas"]] == ["N"], "detecta una alta")
comprobar([f["sku"] for f in d["fuera"]] == ["W"], "detecta una baja")
comprobar("bajadas" in motor.resumen(con, "2026-10-15", "2026-10-16"), "el resumen nombra los cambios")

print("4) una escritura fallida no deja restos")
filas16 = con.execute("SELECT count(*) n FROM precios WHERE fecha = '2026-10-16'").fetchone()["n"]
malas = valida([producto("K", 1.0, 1.0), producto("L", 2.0, 2.0)])
malas[-1] = {**malas[-1], "sku": None}  # la ultima fila revienta DESPUES de escribir las anteriores
try:
    c.guardar_foto(con, "2026-10-17", 2, malas)
    comprobar(False, "una fila con SKU nulo tenia que fallar")
except Exception:
    comprobar(True, "una fila con SKU nulo falla")
comprobar(con.execute("SELECT count(*) n FROM fotos WHERE fecha = '2026-10-17'").fetchone()["n"] == 0,
          "la transaccion a medias se deshace entera (ni foto)")
comprobar(con.execute("SELECT count(*) n FROM precios WHERE fecha = '2026-10-17'").fetchone()["n"] == 0,
          "ni precios")
try:
    c.guardar_foto(con, "2026-10-16", 4, valida([producto("Y", 22.00, 25.00, nombre="Sube")]))
    comprobar(False, "repetir la foto del mismo dia tenia que fallar")
except Exception:
    comprobar(True, "repetir la foto del mismo dia falla")
comprobar(con.execute("SELECT count(*) n FROM precios WHERE fecha = '2026-10-16'").fetchone()["n"] == filas16,
          "las filas de ese dia siguen intactas")
comprobar(con.execute("SELECT count(*) n FROM fotos").fetchone()["n"] == 2, "siguen habiendo 2 fotos, no 3")

print("5) el nombre no repite la variante")
comprobar(c.etiqueta({"nombre": "Evowhey protein 2Kg Vainilla", "variante": "2Kg Vainilla"})
          == "Evowhey protein 2Kg Vainilla", "etiqueta() no añade la variante dos veces")
comprobar(c.etiqueta({"nombre": "Pack - Multivitamínico 360º", "variante": None}) == "Pack - Multivitamínico 360º",
          "un pack se queda con su nombre")

print("6) el bot: buscar y seguir (sin Telegram: la API se sustituye por una lista)")
import bot  # noqa: E402

bot.api = lambda *a, **k: _sin_red()  # until a check swaps in its recorder below
enviados = []
bot.api = lambda token, method, data, timeout=40, photo=None: enviados.append((method, data)) or {}
bot.pace = lambda *a: None
bot.command("t", 42, "private", "baja")
comprobar(enviados[-1][0] in ("sendMessage", "sendPhoto") and "f|X" in str(enviados[-1][1].get("reply_markup")),
          "un texto con un único resultado abre la ficha directamente")
bot.command("t", 42, "private", "/seguir baja")
with bot.subs_db() as s:
    comprobar(s.execute("SELECT sku FROM suscripciones WHERE chat = 42").fetchall() == [("X",)], "/seguir apunta el SKU")
bot.command("t", 42, "private", "/mis")
comprobar("Sigues 1 producto." in enviados[-1][1]["text"] and "8,00 €" in str(enviados[-1][1]["reply_markup"]), "/mis lo lista con su precio (en el botón)")

print("7) el resumen por suscriptor")
enviados.clear()
bot.maybe_digest("t")
comprobar(not enviados, "el primer arranque solo apunta la foto: no manda atrasos")
with bot.subs_db() as s_:
    s_.execute("DELETE FROM estado WHERE clave='resumen:42'")  # seguir lo marcó en la última foto: aquí se prueba el envío
bot.set_setting(42, "modo", "todo")  # "Cualquier cambio": the default only speaks for good prices
comprobar(bot.send_digests("t", "2026-10-15", "2026-10-16") == 1 and len(enviados) == 1, "un mensaje por suscriptor")
texto = enviados[0][1]["text"]
comprobar("10,00 € → <b>8,00 €</b> (-20 %)" in texto and "⬇️ BAJAN" in texto and "🏆" not in texto and "MÍNIMOS" not in texto,
          f"lleva su cambio y, con historial corto, no afirma mínimo: {texto!r}")
comprobar("Sube" not in texto, "y solo lo que sigue")
comprobar(texto.endswith("👉 /mis para ver todo"), "pie con /mis")

print("8) v2: €/kg, importes, objetivo, ajustes, resumen agrupado, historial")
comprobar(bot.unit_price(1999, 1000) == "19,99 €/kg", "1 kg → €/kg")
comprobar(bot.unit_price(5999, 2000) == "30,00 €/kg", "2 kg → €/kg")
comprobar(bot.unit_price(1000, None) is None and bot.unit_price(1000, 0) is None and bot.unit_price(0, 500) is None,
          "sin cantidad neta → nada (ni NaN ni 0)")
comprobar(bot.unit_price(1000, 227) == "44,05 €/kg", "227 g → €/kg")
comprobar([bot.parse_amount(x) for x in ("abc", "0", "-5", "999999", "49,90", "49.90", "50 €", "")]
          == [None, None, None, None, 4990, 4990, 5000, None], "importes escritos")
text, kb, png = bot.product_card(42, "Y")
comprobar("NaN" not in text and "/100 g" not in text and "/kg" not in text and "⬆️" in text and "Tachado en la web" in text and "ref." not in text and "fotos" not in text,
          f"ficha sin peso: {text!r}")
comprobar([b["callback_data"] for row in kb["inline_keyboard"] for b in row if "callback_data" in b][:5]
          == ["f|Y", "o|Y", "c|Y", "i|n"], "botones de la ficha (sin 30d/90d; Todo solo con más de 30 días)")
comprobar(bot.set_target(42, "Y", 2000) is None and "🎯 Te aviso a 20,00 €" in bot.product_card(42, "Y")[0]
          and "🎯" in str(bot.mine_page(42)[1]), "objetivo en ficha y /mis (y sigue el producto)")
una = bot.product_card(42, "N")
comprobar(una[2] is None and "50,00 €" in una[0] and "sin cambios" not in una[0], "una sola foto: ficha sin gráfica ni error")
comprobar(bot.chart_range("N", 30)[1] is None, "una sola foto: gráfica omitida")
fuera = bot.product_card(42, "W")[0]
comprobar("Falta desde el 16/10" in fuera and "Estos precios" not in fuera and "Falta desde" not in text,
          f"producto que salió del catálogo: {fuera!r}")
h = bot.history_text("Y")
comprobar("16/10 · ⬆️" in h and "Sin cambios" not in h, f"historial: {h!r}")
comprobar("vuelve el stock" in bot.history_text("Z") and "Sin cambios" in bot.history_text("W"), "historial de stock y sin cambios")
items = bot.digest_data(con, "2026-10-15", "2026-10-16")
base = {**bot.DEFAULTS, "modo": "todo"}  # the old tests below talk about drops: that is "Cualquier cambio"
# historial corto (2 fotos): nada es "mínimo visto" todavía
for k in items:
    items[k]["base"], items[k]["fotos"] = 700, 20
comprobar(bot.build_digest("2026-10-16", ["X", "Y"], items, base, {}).count("•") == 2
          and bot.build_digest("2026-10-16", ["X", "Y"], items, {**base, "modo": "minimos"}, {}) is None,
          "Cualquier cambio: la bajada y la subida; Solo buenos precios: ninguna (no es un mínimo)")
comprobar("⬆️ SUBEN" in bot.build_digest("2026-10-16", ["X", "Y"], items, {**base, "modo": "todo"}, {}), "Todo: trae la subida")
comprobar(bot.build_digest("2026-10-16", ["X", "Y"], items, {**base, "pausa": 1}, {}) is None, "pausa: nada")
comprobar(bot.build_digest("2026-10-16", ["Y"], items, {**base, "modo": "minimos"}, {}) is None, "nada que avisar → nada")
def fila_d(nombre, prev, ahora, base, fotos=20, ps="IN_STOCK", ns="IN_STOCK", pr=2000, nr=2000):
    return {"nombre": nombre, "prev": prev, "prev_raw": prev, "ahora": ahora, "prev_stock": ps, "ahora_stock": ns,
            "base": base, "fotos": fotos, "prev_ref": pr, "ahora_ref": nr}


pequeno = {"P": fila_d("Pequeña", 10000, 9950, 5000)}  # an ordinary drop, far above its low
comprobar(bot.build_digest("2026-10-16", ["P"], pequeno, {**base, "modo": "todo"}, {}) is None
          and bot.build_digest("2026-10-16", ["P"], pequeno, {**base, "modo": "todo", "umbral": 0}, {}) is not None
          and bot.build_digest("2026-10-16", ["X"], items, {**base, "umbral": 10}, {}) is not None,
          "umbral: -0,5 % se ignora con 1 %, pasa con Nada; -20 % pasa el 10 %")
bajo = {"B": fila_d("Bajo", 10000, 8000, 9000)}
corto = {"B": fila_d("Bajo", 10000, 8000, 9000, fotos=7)}
txt_bajo = bot.build_digest("2026-10-16", ["B"], bajo, base, {})
comprobar("🏆 LO MÁS BARATO VISTO" in txt_bajo and "BAJAN" not in txt_bajo, f"bajada bajo su mínimo: sección ⬇️: {txt_bajo!r}")
comprobar("BAJAN" in bot.build_digest("2026-10-16", ["B"], corto, base, {}), "con <14 fotos con stock es una bajada normal")
comprobar(bot.build_digest("2026-10-16", ["B"], bajo, {**base, "modo": "minimos"}, {}) is not None
          and bot.build_digest("2026-10-16", ["B"], corto, {**base, "modo": "minimos"}, {}) is None
          and bot.build_digest("2026-10-16", ["B"], {"B": fila_d("Bajo", 10000, 8000, 7000)}, {**base, "modo": "minimos"}, {}) is None,
          "Mínimos: solo bajadas por debajo del mínimo visto, y con historial suficiente")
mixto = {"B": fila_d("Bajo", 10000, 8000, 9000), "C": fila_d("Corriente", 10000, 9000, 5000)}
txt = bot.build_digest("2026-10-16", ["C", "B"], mixto, base, {"C": 9500})
comprobar(txt.index("TU PRECIO") < txt.index("LO MÁS BARATO VISTO") if "LO MÁS BARATO VISTO" in txt else False,
          "orden: objetivo primero")
txt = bot.build_digest("2026-10-16", ["C", "B"], mixto, base, {})
comprobar(txt.index("LO MÁS BARATO VISTO") < txt.index("BAJAN"), "orden: mínimos vistos antes que el resto")
ref = {"R": fila_d("Referencia", 1000, 1000, 800, pr=1503, nr=1512), "S": fila_d("Sin cambio", 1000, 1000, 800, pr=1503, nr=1503),
       "T": fila_d("Cambia todo", 1000, 900, 800, pr=1503, nr=1512)}
ref["V"] = fila_d("Vuelve", 1000, 1000, 800, ps="OUT_OF_STOCK", pr=1503, nr=1503)
comprobar(bot.build_digest("2026-10-16", ["R", "S"], ref, {**base, "umbral": 10, "modo": "minimos"}, {}) is None
          and bot.build_digest("2026-10-16", ["R"], ref, base, {}) is None,
          "C: un cambio del tachado de HSN no envía un aviso por sí solo (ningún modo)")
txt = bot.build_digest("2026-10-16", ["R", "S", "V"], ref, {**base, "umbral": 10, "modo": "minimos"}, {})
comprobar(txt is not None and "tachado en la web 15,03 € → 15,12 €" in txt and "Sin cambio" not in txt and "VUELVE" in txt,
          f"C: el tachado sale como línea neutra cuando el aviso es por otra cosa: {txt!r}")
comprobar("tachado en la web" not in (bot.build_digest("2026-10-16", ["T"], ref, base, {}) or ""),
          "si cambia también el precio, no hay línea de referencia")
comprobar(bot.build_digest("2026-10-16", ["S"], ref, base, {}) is None, "una referencia alta que no cambia no avisa")
sigue = {"M": fila_d("Minimo", 1001, 1000, 1000), "W": fila_d("Ref", 1000, 1000, 800, pr=1503, nr=1512)}
comprobar("LO MÁS BARATO VISTO" in (bot.build_digest("2026-10-16", ["M"], sigue, base, {}) or ""),
          "3: entrar en el mínimo (1001 → 1000, mínimo 1000) avisa aunque no llegue al 1 %")
comprobar(bot.build_digest("2026-10-16", ["P"], pequeno, {**base, "modo": "todo"}, {}) is None,
          "3: una bajada corriente de -0,5 % sigue sin pasar el umbral")
reponer = {"A": fila_d("Repone", 1000, 1000, 1000, ps="OUT_OF_STOCK", pr=1500, nr=1600)}
txt = bot.build_digest("2026-10-16", ["A"], reponer, base, {}) or ""
comprobar("tachado en la web 15,00 € → 16,00 €" in txt and "LO MÁS BARATO VISTO" in txt,
          f"N2: el tachado sale junto a un aviso de mínimo: {txt!r}")
txt = bot.build_digest("2026-10-16", ["A"], reponer, base, {"A": 1000}) or ""
comprobar("tachado en la web" in txt and "TU PRECIO" in txt, f"N2: y junto a un objetivo cumplido: {txt!r}")
comprobar(bot.build_digest("2026-10-16", ["W"], sigue, base, {}) is None, "N2: el tachado solo sigue sin avisar")
pack = {"K": {**fila_d("Pack", None, 800, 900), "prev_raw": 900}}
comprobar(bot.build_digest("2026-10-16", ["K"], pack, {**base, "modo": "todo"}, {}) is None, "pack distinto: ni bajada ni subida")
comprobar("✅ VUELVE" in bot.build_digest("2026-10-16", ["Z"], items, {**base, "modo": "minimos"}, {}) and
          "✅ VUELVE" in bot.build_digest("2026-10-16", ["Z"], items, {**base, "stock": 0}, {}), "vuelta de stock: en los dos modos")
obj = bot.build_digest("2026-10-16", ["X", "Y"], items, {**base, "modo": "todo"}, {"X": 800})
comprobar(obj.split("\n", 1)[1].lstrip().startswith("<b>🎯 ¡TU PRECIO!</b>") and obj.count("Baja") == 1,
          f"objetivo abre el mensaje: {obj!r}")
many = {f"S{i}": fila_d("Producto muy largo " + "x" * 60, 10000, 5000 + i, 9000) for i in range(50)}
big = bot.build_digest("2026-10-16", list(many), many, base, {})
comprobar(len(big) < 4096 and "… y más: /mis" in big, f"50 productos caben en 4096 ({len(big)})")
bot.set_setting(42, "modo", "todo")
comprobar(bot.get_settings(42)["modo"] == "todo" and not bot.set_setting(42, "modo", "x") and not bot.set_setting(42, "pausa", 5),
          "ajustes: valores válidos solamente")
enviados.clear()
bot.callback("t", {"id": "1", "data": "zz|1", "message": {"chat": {"id": 42, "type": "private"}, "message_id": 1}})
comprobar("ya no vale" in enviados[-1][1]["text"], "botón viejo → Ese botón ya no vale")
enviados.clear()
bot.command("t", 42, "private", "/borrar")
with bot.subs_db() as s:
    comprobar(all(s.execute(f"SELECT count(*) FROM {t} WHERE chat=42").fetchone()[0] == 0
                  for t in ("suscripciones", "ajustes", "objetivos")), "/borrar limpia seguimientos, ajustes y objetivos")
    s.execute("INSERT INTO suscripciones VALUES (77, 'X', 'x')")
    s.execute("INSERT INTO ajustes (chat, modo) VALUES (77, 'todo')")
    s.execute("INSERT INTO objetivos VALUES (77, 'X', 100)")
    s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen:77', '2026-10-15')")


_send_real, _wait_real = bot.send, bot.interruptible_wait


def ahora_403(*a, **k):
    raise bot.TelegramError(403, "sendMessage")


bot.send = ahora_403
bot.send_digests("t", "2026-10-15", "2026-10-16")
with bot.subs_db() as s:
    comprobar(all(s.execute(f"SELECT count(*) FROM {t} WHERE chat=77").fetchone()[0] == 0
                  for t in ("suscripciones", "ajustes", "objetivos")), "403 borra las tres tablas del chat")

print("9) regresiones de QA: precio cero, base ilegible, 403 interactivo")
import shutil  # noqa: E402
import sqlite3  # noqa: E402


def contar(chat):
    with bot.subs_db() as s:
        return [s.execute(f"SELECT count(*) FROM {t} WHERE chat=?", (chat,)).fetchone()[0]
                for t in ("suscripciones", "ajustes", "objetivos")]


def sembrar(chat):
    with bot.subs_db() as s:
        s.execute("INSERT OR REPLACE INTO suscripciones VALUES (?, 'X', 'x')", (chat,))
        s.execute("INSERT OR REPLACE INTO ajustes (chat, modo) VALUES (?, 'todo')", (chat,))  # these tests talk about drops
        s.execute("INSERT OR REPLACE INTO objetivos VALUES (?, 'X', 100)", (chat,))


# 9a) precio cero: ni build_digest ni maybe_digest ni main() caen
bot.send = _send_real
cero = {"Z0": fila_d("Cero", 0, 100, 0)}
txt = bot.build_digest("2026-10-16", ["Z0"], cero, base, {})
comprobar(txt is None or "ZeroDivision" not in txt, "build_digest con antes=0 no divide")
txt = bot.build_digest("2026-10-16", ["Z0"], cero, {**base, "modo": "todo"}, {})
comprobar(txt is not None and "0,00 € → <b>1,00 €</b>" in txt and "%" not in txt.split("SUBEN")[1].split("\n")[1],
          f"subida desde 0: línea sin porcentaje: {txt!r}")
cero_db = c.BASE.with_name("cero.sqlite")
with sqlite3.connect(c.BASE) as src, sqlite3.connect(cero_db) as dst:
    src.backup(dst)
with sqlite3.connect(cero_db) as z:
    z.execute("UPDATE precios SET centimos = 0 WHERE sku = 'X' AND fecha = '2026-10-15'")
base_real = c.BASE
c.BASE = cero_db
bot.api = lambda token, method, data, timeout=40, photo=None: enviados.append((method, data)) or {}
sembrar(78)
with bot.subs_db() as s:
    s.execute("UPDATE ajustes SET modo = 'todo' WHERE chat = 78")  # 0 → 8 € is a rise, so ask for rises
    s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen', '2026-10-15')")
    s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen:78', '2026-10-15')")
enviados.clear()
try:
    bot.maybe_digest("t")
    comprobar(any(d.get("chat_id") == 78 for _, d in enviados), "maybe_digest con antes=0 entrega y no lanza")
except ZeroDivisionError:
    comprobar(False, "maybe_digest con antes=0 lanzó ZeroDivisionError")


def api_main(token, method, data, timeout=40, photo=None):
    if method == "getWebhookInfo":
        return {}
    if method == "getUpdates":
        bot.STOP.set()
        return []
    return {}


with bot.subs_db() as s:
    s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen', '2026-10-15')")
bot.api = api_main
os.environ["HSN_BOT_TOKEN"] = "t"
bot.STOP.clear()
try:
    comprobar(bot.main() == 0, "main() sobrevive a un precio cero y sale limpio")
except ZeroDivisionError:
    comprobar(False, "main() cayó con ZeroDivisionError")
bot.STOP.clear()
bot.api = lambda token, method, data, timeout=40, photo=None: enviados.append((method, data)) or {}
bot.send = _send_real

# 9b) base ilegible: el callback y el comando avisan, y al volver la base todo sigue sin reiniciar
c.BASE = base_real.with_name("no-existe.sqlite")


def api_sin_base(token, method, data, timeout=40, photo=None):
    if method != "getUpdates":
        enviados.append((method, data))
        return {}
    return [{"update_id": 1, "message": {"text": "/start", "chat": {"id": 42, "type": "private"}}}]


enviados.clear()
bot.api = api_sin_base
bot.interruptible_wait = lambda seconds: bot.STOP.set()  # the wait after the first error ends the loop
bot.main()
comprobar(enviados[-1][0] == "sendMessage" and "no puedo" in enviados[-1][1]["text"], "main() contesta aunque falte la base de precios")
bot.STOP.clear()
bot.interruptible_wait = _wait_real
bot.api = lambda token, method, data, timeout=40, photo=None: enviados.append((method, data)) or {}
for dato in ("s|X", "g|X|30"):
    enviados.clear()
    bot.callback("t", {"id": "1", "data": dato, "message": {"chat": {"id": 42, "type": "private"}, "message_id": 1}})
    comprobar(enviados and enviados[-1][0] == "sendMessage"
              and enviados[-1][1]["text"] == "Ahora no puedo, prueba en un minuto.",
              f"callback {dato} con base ilegible avisa en español")
enviados.clear()
bot.command("t", 42, "private", "/hoy")
comprobar(enviados and enviados[-1][1]["text"] == "Ahora no puedo, prueba en un minuto.",
          "comando con base ilegible avisa en español")
c.BASE = base_real
enviados.clear()
bot.callback("t", {"id": "1", "data": "s|X", "message": {"chat": {"id": 42, "type": "private"}, "message_id": 1}})
comprobar(enviados and enviados[-1][0] in ("sendMessage", "sendPhoto") and "No puedo leer" not in str(enviados[-1][1]),
          "al volver la base, el mismo callback funciona sin reiniciar")

# 9c) 403 interactivo limpia; otros errores no
bot.api = lambda token, method, data, timeout=40, photo=None: enviados.append((method, data)) or {}


def lanzar(codigo):
    def f(*a, **k):
        raise bot.TelegramError(codigo, "sendMessage")
    return f


sembrar(79)
comprobar(contar(79) == [1, 1, 1], "preparado: 1/1/1")
bot.send = lanzar(403)
bot.command("t", 79, "private", "/mis")
comprobar(contar(79) == [0, 0, 0], "403 en command('/mis') borra suscripciones, ajustes y objetivos")
sembrar(79)
bot.callback("t", {"id": "1", "data": "s|X", "message": {"chat": {"id": 79, "type": "private"}, "message_id": 1}})
comprobar(contar(79) == [0, 0, 0], "403 en un callback borra las tres tablas")
sembrar(79)
bot.send = lanzar(500)
try:
    bot.command("t", 79, "private", "/mis")
except bot.TelegramError:
    pass
bot.callback("t", {"id": "1", "data": "s|X", "message": {"chat": {"id": 79, "type": "private"}, "message_id": 1}})
bot.send = lanzar(429)
try:
    bot.command("t", 79, "private", "/mis")
except bot.TelegramError:
    pass
comprobar(contar(79) == [1, 1, 1], "otros errores (500, 429) no borran nada")
bot.send = _send_real
with bot.subs_db() as s:
    for t in ("suscripciones", "ajustes", "objetivos"):
        s.execute(f"DELETE FROM {t} WHERE chat IN (78, 79)")

print("10) v3: lo que dice HSN, la ficha honesta, /hoy, ayuda, huecos en la gráfica, respaldo")
from datetime import date, timedelta  # noqa: E402

# 10a) motor: cantidad neta estructurada y porcentaje de HSN
at = lambda *etq: [{"label": e, "code": cd} for cd, e in etq]  # noqa: E731
comprobar(motor.contenido_g(at(("content_weight", "1Kg"), ("flavour", "Mango"))) == 1000, "content_weight 1Kg → 1000 g")
comprobar(motor.contenido_g(at(("content_weight", "150g"))) == 150 and motor.contenido_g(at(("content_weight", "1,5 kg"))) == 1500,
          "150g y 1,5 kg")
comprobar(motor.contenido_g(at(("content_weight", "2 x 500g"))) is None and motor.contenido_g(at(("content_size", "1Kg"))) is None
          and motor.contenido_g(None) is None and motor.contenido_g(at(("content_weight", "0g"))) is None,
          "ambiguo, otro atributo, ausente o cero → None")
comprobar(motor.contenido_g(at(("content_weight", "1Kg"), ("content_weight", "500g"))) is None
          and motor.contenido_g(at(("content_weight", "1Kg"), ("content_weight", "1kg"))) == 1000,
          "dos pesos distintos → None; el mismo repetido → vale")
f = valida([{**producto("PD", 10.0, 20.0, tipo="configurable", nombre="Pack 2 x 500g"),
             "variants": [variante("PD-1", 10.0, 20.0, atributos=at(("content_weight", "1Kg")), descuento=50.02),
                          variante("PD-2", 10.0, 10.0, etiqueta="Sin peso")]}])
comprobar(f[0]["percent_off"] == 50.02 and f[0]["contenido_g"] == 1000 and f[1]["percent_off"] is None and f[1]["contenido_g"] is None,
          "la fila lleva el % de HSN y la cantidad; sin ellos, None")

# 10b) migración: una base vieja gana las columnas con NULL y se completa sin tocar nada más
vieja = c.BASE.with_name("vieja.sqlite")
with sqlite3.connect(vieja) as v:
    v.executescript(c.ESQUEMA.replace("  percent_off     REAL,\n  contenido_g     INTEGER,\n", ""))
    v.execute("INSERT INTO fotos VALUES ('2026-10-16','x',1,1,1)")
    v.execute("INSERT INTO precios (sku, fecha, centimos, tachado_centimos, moneda, stock) VALUES ('PD-1','2026-10-16',1000,2000,'EUR','IN_STOCK')")
c.BASE = vieja
mig = c.conectar()
c.crear_esquema(mig)
c.crear_esquema(mig)  # idempotente
cols = {r[1] for r in mig.execute("PRAGMA table_info(precios)")}
comprobar({"percent_off", "contenido_g"} <= cols, "la migración añade las dos columnas")
r0 = mig.execute("SELECT * FROM precios").fetchone()
comprobar(r0["percent_off"] is None and r0["contenido_g"] is None and r0["centimos"] == 1000, "las filas viejas quedan en NULL")
comprobar(c.completar_foto(mig, "2026-10-16", f) == 1, "completar_foto rellena la fila que existe")
r0 = mig.execute("SELECT * FROM precios").fetchone()
comprobar(r0["percent_off"] == 50.02 and r0["contenido_g"] == 1000 and r0["centimos"] == 1000, "rellena % y cantidad, nada más")
comprobar(c.completar_foto(mig, "2026-10-16", f) == 0, "repetir no cambia nada")
mig.close()
c.BASE = base_real

# 10c) historial sintético de 20 fotos para las etiquetas
hist = c.BASE.with_name("hist.sqlite")
c.BASE = hist
h = c.conectar()
c.crear_esquema(h)
D0 = date(2026, 9, 20)
dias = [(D0 + timedelta(days=i)).isoformat() for i in range(20)]
D = dias[-1]
PRIMERO_CORTO = dias[13]  # SHORT solo existe los últimos 7 días
for d in dias:
    h.execute("INSERT INTO fotos VALUES (?, ?, 10, 10, 1)", (d, d + "T08:00:00"))
rows_sku = {}


def poner(sku, nombre, d, cent, ref, stock="IN_STOCK", pc=None, g=None):
    h.execute("INSERT OR IGNORE INTO productos (sku, padre, nombre, nombre_norm, variante, url, visto) VALUES (?,?,?,?,?,?,?)",
              (sku, None, nombre, c.normalizar(nombre), None, "u", d))
    h.execute("INSERT INTO precios VALUES (?,?,?,?,?,?,?,?)", (sku, d, cent, ref, "EUR", stock, pc, g))


for i, d in enumerate(dias):
    ultimo = d == D
    poner("EQ", "Igual", d, 1000 if (ultimo or i == 5) else 1200, 2000)          # hoy = su mínimo previo
    poner("LOW", "Mínimo nuevo", d, 900 if ultimo else (1000 if i == 5 else 1300), 2000)
    poner("HI", "Más caro", d, 1004 if ultimo else (1000 if i == 5 else 1300), 2000)
    poner("OUT", "Agotado siempre", d, 5337, 5337, stock="OUT_OF_STOCK")
    poner("NOREF", "Sin descuento", d, 700, 700)
    poner("PCT", "Con porcentaje", d, 680, 1512, pc=50.02, g=1000)
    poner("PK", "Pack 2 x 500g", d, 1000, 1500, g=1000)
    poner("NOG", "Sin peso", d, 1000, 1500)
    poner("CAMBIO", "Pack cambiado", d, 1000 if ultimo else 500, 1000, g=1000 if ultimo else 500)
    if d >= PRIMERO_CORTO:
        poner("SHORT", "Historia corta", d, 900 if ultimo else 1000, 2000)
h.commit()
h.close()
BAJA = lambda sku: bot.product_card(42, sku)[0]  # noqa: E731

t = BAJA("EQ")
comprobar("🟰 Igual que lo más barato visto" in t and "El más barato que he visto" not in t and "más caro" not in t, f"precio = mínimo previo → 🟰: {t!r}")
t = BAJA("LOW")
comprobar("🏆 El más barato que he visto" in t and "El 08/10 costaba 13,00 €" in t, f"por debajo → ⬇️: {t!r}")
t = BAJA("HI")
comprobar("⬆️ 0,04 € más caro que lo más barato visto (10,00 €" in t, f"por encima → ↑ con la diferencia: {t!r}")
t = BAJA("OUT")
comprobar("❌ <b>Agotado</b>" in t and "ℹ️" not in t and "Más barato" not in t and "más barato" not in t and "Lo más barato" not in t,
          f"agotado todas las fotos: ❌ y ⚪, sin afirmar nada: {t!r}")
t = BAJA("SHORT")
comprobar("ℹ️ Llevo 7 días mirándolo" in t and "🟰" not in t and "🏆 El más barato que he visto" in t and "Lo más barato visto:" not in t,
          f"menos de 14 fotos con stock: ⚪ con la cuenta: {t!r}")
t = BAJA("NOREF")
comprobar("Sin precio tachado en la web" in t and "Tachado en la web:" not in t, f"referencia = precio: {t!r}")
t = BAJA("PCT")
comprobar("Tachado en la web: 15,12 € (-50 %)" in t and "6,80 €/kg" in t, f"usa el % que guardó HSN y €/kg de content_weight: {t!r}")
t = BAJA("PK")
comprobar("10,00 €/kg" in t and "20,00 €/kg" not in t and "5,00 €/kg" not in t, f"Pack 2 x 500g con content_weight 1 kg → 10 €/kg: {t!r}")
comprobar("/kg" not in BAJA("NOG"), "sin content_weight no hay €/kg")
t = BAJA("CAMBIO")
comprobar("ℹ️ Llevo 1 día mirándolo" in t and "⬇️" not in t and "costaba" not in t, f"pack distinto bajo el mismo SKU: sin falsa ganga: {t!r}")
for sku in ("EQ", "OUT", "SHORT"):
    low = BAJA(sku).lower()
    comprobar(not any(w in low for w in ("trampa", "mienten", "ilegal", "antes")), f"ficha {sku} sin palabras vetadas")

# 10d) /hoy: con historial largo clasifica contra el mínimo visto; con corto, contra la foto anterior
t, kb = bot.today_page(dias[-2], D, 0)
linea = {n: x for n in ("Mínimo nuevo", "Más caro", "Historia corta", "Igual") for x in t.split("\n") if f" {n}:" in x}
comprobar("Bajan hoy" in t and "🏆 Mínimo nuevo" in linea["Mínimo nuevo"] and "🏆" not in linea["Más caro"]
          and "🏆" not in linea["Historia corta"] and "🏆 Igual" in linea["Igual"],
          f"D: /hoy son las bajadas de hoy, con 🏆 solo en los que entran en su mínimo (con 20 fotos también): {t!r}")
c.BASE = base_real
t, kb = bot.today_page("2026-10-15", "2026-10-16", 0)
comprobar("Bajan hoy</b> respecto a ayer: 1 producto con stock" in t and "⚪" not in t and "fotos" not in t, f"/hoy con historial corto lo dice: {t!r}")

# 10e) el digest real con una referencia que cambia y un precio que no
c.BASE = hist
h = c.conectar()
h.execute("UPDATE precios SET tachado_centimos = 1503 WHERE sku = 'NOG' AND fecha = ?", (dias[-2],))
h.execute("UPDATE precios SET tachado_centimos = 1512 WHERE sku = 'NOG' AND fecha = ?", (D,))
h.commit()
h.close()
with bot.db_readonly() as ro:
    it = bot.digest_data(ro, dias[-2], D)
txt = bot.build_digest(D, ["NOG", "EQ"], it, dict(bot.DEFAULTS), {})
comprobar(txt is not None and "tachado en la web 15,03 € → 15,12 €" in txt, f"digest real: línea neutra de referencia: {txt!r}")
it2 = it["CAMBIO"]
comprobar(it2["prev"] is None and bot.build_digest(D, ["CAMBIO"], it, {**dict(bot.DEFAULTS), "modo": "todo"}, {}) is None,
          "digest real: cambio de pack bajo el mismo SKU no es una bajada")
txt = bot.build_digest(D, ["LOW"], it, dict(bot.DEFAULTS), {})
comprobar(txt is not None and "LO MÁS BARATO VISTO" in txt, f"digest real: nuevo mínimo visto: {txt!r}")
c.BASE = base_real

# 10f) menú de ayuda
enviados.clear()
bot.command("t", 42, "private", "/ayuda")
kb = enviados[-1][1]["reply_markup"]["inline_keyboard"]
comprobar([b["callback_data"] for row in kb for b in row] == ["i|1", "i|2", "i|3", "i|4"]
          and [b["text"] for row in kb for b in row] == ["📖 Cómo leer una ficha", "🏷️ El precio tachado",
                                                          "🔔 Cómo funcionan los avisos", "🔒 Qué datos guardo"],
          "/ayuda: 4 botones")
msg = {"chat": {"id": 42, "type": "private"}, "message_id": 7}
for k in "1234":
    enviados.clear()
    bot.callback("t", {"id": "1", "data": f"i|{k}", "message": msg})
    ed = [d for m, d in enviados if m == "editMessageText"]
    texto = ed[-1]["text"]
    comprobar(len(ed) == 1 and ed[0]["message_id"] == 7 and len(texto.split("\n")) <= 8
              and ed[0]["reply_markup"]["inline_keyboard"][0][0]["text"] == "⬅️ Volver", f"i|{k} edita en su sitio, ≤ 8 líneas")
    comprobar(not any(w in texto.lower() for w in ("trampa", "mienten", "ilegal", "antes", "vendido por")), f"i|{k} sin palabras vetadas")
enviados.clear()
bot.callback("t", {"id": "1", "data": "i|2", "message": msg})
comprobar("Es el precio que HSN pone tachado en su web" in enviados[-1][1]["text"] and "PVPR" in enviados[-1][1]["text"]
          and "de verdad" not in enviados[-1][1]["text"], "texto del tachado: neutral y con PVPR (HSN lo llama así)")
enviados.clear()
bot.callback("t", {"id": "1", "data": "i|0", "message": msg})
comprobar(enviados[-1][0] == "editMessageText" and "Escríbeme qué buscas" in enviados[-1][1]["text"]
          and len(enviados[-1][1]["reply_markup"]["inline_keyboard"]) == 4, "⬅️ Volver devuelve el menú")
enviados.clear()
bot.callback("t", {"id": "1", "data": "i|n", "message": msg})
comprobar(enviados[-1][0] == "sendMessage" and "Escríbeme qué buscas" in enviados[-1][1]["text"], "❓ de la ficha abre el menú como mensaje nuevo")
enviados.clear()
bot.callback("t", {"id": "1", "data": "i|9", "message": msg})
comprobar("ya no vale" in enviados[-1][1]["text"], "tema desconocido → Ese botón ya no vale")
comprobar("i|n" in str(bot.card_keyboard(42, "X")), "la ficha lleva el botón ❓")

# 10f2) v5, simplicidad: /start, búsqueda única, trampa de 🎯, /mis, /ajustes, pie de fecha
c.BASE = hist
enviados.clear()
bot.command("t", 43, "private", "/start")
ini = enviados[-1][1]
comprobar(len(ini["text"].split("\n")) <= 9 and "1️⃣" in ini["text"] and "3️⃣" in ini["text"]
          and len(ini["reply_markup"]["inline_keyboard"]) == 4, f"/start: 3 pasos, ≤ 9 líneas, 4 botones: {ini['text']!r}")
enviados.clear()
bot.command("t", 43, "private", "igual")
comprobar(enviados[-1][0] in ("sendMessage", "sendPhoto") and "Igual" in str(enviados[-1][1]) and "resultado" not in str(enviados[-1][1]),
          "búsqueda con un único producto: abre la ficha")
bot.command("t", 43, "private", "m")
comprobar("productos" in enviados[-1][1]["text"], "varios productos: lista")
comprobar("1 producto</b>" in bot.search_page("Sin descuento")[0], "1 producto, en singular")
bot.WAITING["43"] = ("EQ", 10 ** 12)
enviados.clear()
bot.command("t", 43, "private", "igual")
comprobar("Igual" in str(enviados[-1][1]) and "43" not in bot.WAITING, "🎯 y luego una palabra: es una búsqueda")
bot.WAITING["43"] = ("EQ", 10 ** 12)
enviados.clear()
bot.command("t", 43, "private", "abc1")
comprobar("Escribe solo el precio" not in enviados[-1][1]["text"] and "43" not in bot.WAITING,
          "4: 🎯 y un texto que no es un importe («abc1»): se cancela el aviso y se busca")
bot.WAITING.pop("43", None)
t_s, k_s = bot.settings_page(43)
comprobar(len(k_s["inline_keyboard"]) == 3 and "1 %" not in t_s and "Ignoro" not in t_s and bot.get_settings(43)["umbral"] == 1,
          f"/ajustes: 3 filas, sin umbral, 1 % por defecto: {t_s!r}")
comprobar(not bot.set_setting(43, "umbral", 5), "el umbral ya no se puede cambiar desde botones")
t_m, k_m = bot.mine_page(43)
with bot.subs_db() as s_:
    s_.execute("INSERT OR REPLACE INTO suscripciones VALUES (43, 'EQ', 'x')")
t_m, k_m = bot.mine_page(43)
comprobar("Sigues 1 producto." in t_m and "Igual" in str(k_m) and t_m.count("Igual") == 0
          and all(sym in t_m for sym in ("⬇️", "⬆️", "🏆", "❌", "🎯", "🚫")), f"/mis: la lista son los botones y la leyenda lo explica: {t_m!r}")
with bot.subs_db() as s_:
    s_.execute("DELETE FROM suscripciones WHERE chat=43")
# fresca: sin pie; vieja: la línea ⚠️
fresca = c.BASE.with_name("fresca.sqlite")
c.BASE = fresca
fr = c.conectar()
c.crear_esquema(fr)
hoy_, ayer_ = date.today(), date.today() - timedelta(days=1)
for d_ in (ayer_, hoy_):
    fr.execute("INSERT INTO fotos VALUES (?, ?, 1, 1, 1)", (d_.isoformat(), d_.isoformat() + "T07:15:00"))
    fr.execute("INSERT OR IGNORE INTO productos (sku, padre, nombre, nombre_norm, variante, url, visto) VALUES ('F',NULL,'Fresco','fresco',NULL,'u',?)", (d_.isoformat(),))
    fr.execute("INSERT INTO precios VALUES ('F',?,1000,1500,'EUR','IN_STOCK',NULL,NULL)", (d_.isoformat(),))
fr.commit()
fr.close()
t_f = bot.product_card(43, "F")[0]
comprobar("Precios del" not in t_f and "07:15" not in t_f and "⚠️" not in t_f and "Hay stock" in t_f, f"datos frescos: sin pie: {t_f!r}")
lineas_f = [x for x in t_f.split("\n") if x]
comprobar(len(lineas_f) <= 7 and "<code>" not in t_f and "ref." not in t_f and "fotos" not in t_f, f"ficha ≤ 7 líneas, sin SKU: {t_f!r}")
c.BASE = hist
comprobar("⚠️ Estos precios son de hace" in bot.product_card(43, "EQ")[0], "datos viejos: línea ⚠️")
comprobar(all("g|" not in b.get("callback_data", "") for row in bot.card_keyboard(43, "EQ")["inline_keyboard"] for b in row),
          "📈 Todo no sale con 20 días de historia")
c.BASE = base_real
comprobar([x for x, _ in bot.COMMANDS] == ["mis", "hoy", "ajustes", "ayuda"], "menú de comandos: mis, hoy, ajustes, ayuda")
enviados.clear()
bot.command("t", 43, "private", "/seguir igual")
comprobar(len(enviados) == 1 and "reply_markup" not in enviados[0][1], "/seguir: solo texto, sin teclado de ficha")
bot.command("t", 43, "private", "/borrar")

# 10g) gráfica (matplotlib): un día sin foto o un cambio de stock rompe la línea; PNG real; texto si falla
import graficas  # noqa: E402


def fila(dia, cent, stock="IN_STOCK", ref=None):
    return {"fecha": f"2026-10-{dia:02d}", "centimos": cent, "tachado_centimos": ref, "stock": stock, "percent_off": None}


def tramos(filas):
    return len(graficas._runs([{"day": datetime.strptime(f["fecha"], "%Y-%m-%d"), "ok": f["stock"] == "IN_STOCK"}
                               for f in filas]))


hueco = [fila(1, 100, ref=150), fila(2, 120, ref=150), fila(3, 120, ref=150), fila(7, 90, ref=150), fila(8, 95, ref=150)]
comprobar(tramos(hueco) == 2, "hueco de días sin foto → dos tramos, no una línea plana")
comprobar(tramos(hueco[:3]) == 1, "días seguidos → una sola línea")
comprobar(tramos([fila(1, 100), fila(2, 100, "OUT_OF_STOCK"), fila(3, 100)]) == 3, "agotado → tramo aparte")
for nombre_g, filas_g in (("hueco", hueco), ("agotado", [fila(1, 100, ref=150), fila(2, 100, "OUT_OF_STOCK", 150), fila(3, 90, ref=150)]),
                          ("sin PVPR", [fila(1, 100), fila(2, 90)]), ("todo agotado", [fila(1, 100, "OUT_OF_STOCK"), fila(2, 90, "OUT_OF_STOCK")])):
    png_g = bot.chart("Producto de prueba", filas_g, "Todo")
    comprobar(png_g is not None and png_g[:4] == b"\x89PNG", f"gráfica PNG: {nombre_g}")
comprobar(bot.chart("x", [fila(1, 100)], "Todo") is None, "una sola foto: sin gráfica")
real_diario = graficas.diario
graficas.diario = lambda *a: (_ for _ in ()).throw(RuntimeError("sin matplotlib"))
comprobar(bot.chart("x", hueco, "Todo") is None, "si dibujar falla → None, sin excepción")
comprobar("Hoy 0,95 €" in bot.chart_fallback(hueco) and "mínimo 0,90 €" in bot.chart_fallback(hueco), "texto de respaldo con las cifras")
caption_g, png_g = bot.chart_range("Y", None)
comprobar(png_g is None and "Hoy 22,00 €" in caption_g, f"chart_range sin gráfica cae a texto: {caption_g!r}")
graficas.diario = real_diario
caption_g, png_g = bot.chart_range("Y", None)
comprobar(png_g is not None and "Hoy" not in caption_g, "chart_range con gráfica: PNG y pie sin texto de respaldo")

# 10g2) «🧾 Tú lo pagaste»: solo el chat del dueño
with bot.subs_db() as s:
    s.executemany("INSERT INTO compras VALUES ('P1',?,?,?,'Y','Sube',?,?,?,'[]')",
                  [(0, "2021-03-04", 0, 1, 3000, 3000), (1, "2022-06", 1, 2, 2500, 2400), (2, "2024-08-22", 0, 4, 2402, 2402),
                   (3, "2026-01-05", 0, 4, 2262, 2262), (4, "2026-06-29", 0, 2, 2791, 2791), (5, "2026-06-29", 0, 1, 0, 0)])
dueno = bot.OWNER_CHAT
txt_d, kb_d, _ = bot.product_card(dueno, "Y")
comprobar("🧾 Tú lo pagaste: 27,91 € (06/2026) · tu mínimo 22,62 € (01/2026)" in txt_d and txt_d.count("🧾") == 1,
          f"dueño: una línea, el último precio y su mínimo: {txt_d!r}")
comprobar(" 0,00 €" not in txt_d, f"las líneas gratis (0 €) no cuentan: {txt_d!r}")
comprobar("z|Y" in str(kb_d), "dueño: botón 🧾 Tus compras")
txt_o, kb_o, _ = bot.product_card(42, "Y")
comprobar("🧾" not in txt_o and "z|Y" not in str(kb_o), "otro chat: ni línea ni botón")
lineas_min = bot.purchase_lines([{"fecha": "2020-01", "cantidad": 1, "centimos": 900}] + [{"fecha": f"2024-0{i}", "cantidad": 1, "centimos": 2000} for i in range(1, 5)])
comprobar(lineas_min[-1].endswith("(01/2020) ← tu mínimo") and len(lineas_min) == 5, f"mínimo antiguo se añade aparte: {lineas_min}")
comprobar(bot.purchases(dueno, "N") == [] and bot.purchase_lines([]) == [], "sin compras: nada")
enviados.clear()
bot.send = _send_real
bot.callback("t", {"id": "1", "data": "z|Y", "message": {"chat": {"id": 42, "type": "private"}, "message_id": 1}})
comprobar(enviados[-1][0] == "sendMessage" and "ya no vale" in enviados[-1][1]["text"], "botón 🧾 pulsado desde otro chat: no vale")
enviados.clear()
bot.callback("t", {"id": "1", "data": "z|Y", "message": {"chat": {"id": dueno, "type": "private"}, "message_id": 1}})
comprobar(enviados[-1][0] == "sendMessage" and "tus compras" in enviados[-1][1]["text"] or enviados[-1][0] == "sendPhoto",
          f"botón 🧾 desde el dueño responde: {enviados[-1][0]}")
png_c = bot.purchases_chart(dueno, "Y")[1]
comprobar(png_c is not None and png_c[:4] == b"\x89PNG", "gráfica de compras: PNG")
comprobar(bot.purchases_chart(42, "Y") is None, "gráfica de compras: None para otro chat")
uno = graficas.compras("x", [{"fecha": "2026-06", "cantidad": 1, "precio": 10.0}], None, None)
comprobar(uno[:4] == b"\x89PNG", "gráfica de compras con una sola compra")

# 10h) respaldo: el control cubre ajustes y objetivos
import respaldo  # noqa: E402

with bot.subs_db() as s:
    s.execute("INSERT OR REPLACE INTO suscripciones VALUES (91, 'X', 'x')")
    s.execute("INSERT OR REPLACE INTO ajustes (chat) VALUES (91)")
    s.execute("INSERT OR REPLACE INTO objetivos VALUES (91, 'X', 100)")
respaldo.MOUNT, respaldo.BACKUPS = c.RAIZ_DATOS / "disco", c.RAIZ_DATOS / "disco" / "hsnstore"  # never the real the backup volume
(c.RAIZ_DATOS / "disco").mkdir(exist_ok=True)
respaldo.os.path.ismount = lambda p: True
destino = respaldo.BACKUPS / "copia-subs.sqlite"
respaldo.backup_subs(destino)
with sqlite3.connect(destino) as cp:
    comprobar(all(cp.execute(f"SELECT count(*) FROM {t} WHERE chat=91").fetchone()[0] == 1
                  for t in respaldo.SUBS_TABLES if t != "compras"), "la copia lleva suscripciones, ajustes y objetivos")
    comprobar(cp.execute("SELECT count(*) FROM compras").fetchone()[0] == 6 and "compras" in respaldo.SUBS_TABLES,
              "la copia lleva las compras (y el respaldo comprueba su número de filas)")
with sqlite3.connect(respaldo.SUBS) as sc:
    for t in ("suscripciones", "ajustes", "objetivos"):
        sc.execute(f"DELETE FROM {t} WHERE chat=91")

# 10i) palabras vetadas en el código del bot
fuente = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.py"), encoding="utf-8").read().lower()
comprobar(not any(w in fuente for w in ("trampa", "mienten", "ilegal", "antes")), "bot.py no contiene las palabras vetadas")

print("11) v6: los seis fallos de la revisión de Codex")
# 1) resumen: se da por entregado solo tras enviarlo; lo pendiente se reintenta
with bot.subs_db() as s:
    s.execute("DELETE FROM estado")
    for t in ("suscripciones", "ajustes", "objetivos"):
        s.execute(f"DELETE FROM {t}")
sembrar(81)
with bot.subs_db() as s:
    s.execute("DELETE FROM objetivos")
    s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen', '2026-10-15')")
    s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen:81', '2026-10-15')")
real_send = _send_real
intentos = []


def send_falla(token, chat, tipo, texto, *a, **k):
    intentos.append(chat)
    raise bot.TelegramError(500, "sendMessage")


bot.send = send_falla
bot.maybe_digest("t")
bot.maybe_digest("t")
with bot.subs_db() as s:
    marca = s.execute("SELECT valor FROM estado WHERE clave='resumen'").fetchone()[0]
comprobar(len(intentos) == 2 and marca == "2026-10-15", f"envío fallido: no se marca y se reintenta ({intentos}, marca {marca})")
bot.send = real_send
enviados.clear()
bot.maybe_digest("t")
with bot.subs_db() as s:
    marca = s.execute("SELECT valor FROM estado WHERE clave='resumen'").fetchone()[0]
comprobar(any(d.get("chat_id") == 81 for _, d in enviados) and marca == "2026-10-16", "al volver la red se entrega y se marca la fecha")
enviados.clear()
bot.maybe_digest("t")
comprobar(not enviados, "ya entregado: no se repite")

# 2) --desde-fichero: la fecha de captura viaja con la respuesta; sin fecha se rechaza
c.guardar_respuesta(b"{}", "2026-10-14")
comprobar(c.fecha_de_respuesta() == "2026-10-14", "la respuesta guardada lleva su fecha")
antigua = c.RAIZ_ESTADO / "vieja.json"
antigua.write_bytes(b"{}")
comprobar(c.fecha_de_respuesta(antigua) is None and motor.main(["--desde-fichero", str(antigua)]) == 1,
          "respuesta sin fecha: se rechaza (no se publica como de hoy)")

# 3) objetivo: solo al entrar en «con stock y <= objetivo»
def obj(prev, ahora, ps="IN_STOCK", ns="IN_STOCK", ajustes={**base, "modo": "minimos"}):
    f = fila_d("Obj", prev, ahora, 9000, ps=ps, ns=ns)
    return bot.build_digest("2026-10-16", ["O"], {"O": f}, ajustes, {"O": 900})


comprobar("TU PRECIO" in (obj(1000, 800) or ""), "objetivo: entra bajo el objetivo → avisa")
comprobar(obj(800, 850) is None and obj(800, 800) is None, "objetivo: subida o mismo precio ya dentro → no repite")
comprobar("TU PRECIO" in (obj(800, 800, ps="OUT_OF_STOCK", ajustes={**base, "stock": 0}) or ""),
          "objetivo: vuelve el stock a un precio bajo el objetivo → avisa aunque no quieras avisos de stock")

# 4) foto rechazada por Telegram → sale la ficha en texto con los mismos botones
metodos = []


def api_foto(token, method, data, timeout=40, photo=None):
    metodos.append((method, data.get("reply_markup")))
    if method == "sendPhoto":
        raise bot.TelegramError(400, "sendPhoto")
    return {}


api_antes = bot.api
bot.api = api_foto
teclado = {"inline_keyboard": [[{"text": "x", "callback_data": "f|X"}]]}
bot.send("t", 42, "private", "ficha", teclado, photo=b"png")
comprobar([m for m, _ in metodos] == ["sendPhoto", "sendMessage"] and metodos[1][1] == teclado, "sendPhoto 400 → texto con los mismos botones")
metodos.clear()


def api_403(token, method, data, timeout=40, photo=None):
    raise bot.TelegramError(403, method)


bot.api = api_403
try:
    bot.send("t", 42, "private", "ficha", teclado, photo=b"png")
    comprobar(False, "sendPhoto 403 debe propagarse")
except bot.TelegramError as e:
    comprobar(e.code == 403, "sendPhoto 403 se propaga (limpieza intacta)")
bot.api = api_antes

# 5) historial: otro tamaño de pack no es una rebaja
with sqlite3.connect(c.BASE) as hc:
    hc.execute("DELETE FROM precios WHERE sku='PK'")
    hc.execute("DELETE FROM productos WHERE sku='PK'")
    cols = [r[1] for r in hc.execute("PRAGMA table_info(productos)")]
    hc.execute(f"INSERT INTO productos ({','.join(cols)}) SELECT {','.join(repr('PK') if k == 'sku' else k for k in cols)} FROM productos WHERE sku='X'")
    for dia, cent, g in (("2026-10-15", 800, 1000), ("2026-10-16", 400, 500)):
        hc.execute("INSERT INTO precios (sku, fecha, centimos, stock, contenido_g) VALUES ('PK', ?, ?, 'IN_STOCK', ?)", (dia, cent, g))
hp = bot.history_text("PK")
comprobar("%" not in hp, f"historial: cambio de pack sin porcentaje: {hp!r}")

# 6) bajada en el resumen: solo con stock
agotada = bot.build_digest("2026-10-16", ["O"], {"O": fila_d("Obj", 1000, 800, 9000, ns="OUT_OF_STOCK")}, {**base, "modo": "minimos"}, {})
comprobar(agotada is None, f"bajada de un producto agotado: no se anuncia: {agotada!r}")

print("12) v6.1: lo que quedaba de la segunda revisión")
# 1) un resumen pendiente de la foto D no se pierde cuando llega D+1
def foto_nueva(dia, ant, x_cent):
    with sqlite3.connect(c.BASE) as hc:
        hc.execute("INSERT INTO fotos (fecha, captura_ts, total_count, filas, ok) SELECT ?, captura_ts, total_count, filas, 1 FROM fotos WHERE fecha=?", (dia, ant))
        cols = [r[1] for r in hc.execute("PRAGMA table_info(precios)") if r[1] != "id"]
        lista = ",".join(cols)
        hc.execute(f"INSERT INTO precios ({lista}) SELECT {','.join(repr(dia) if k == 'fecha' else k for k in cols)} FROM precios WHERE fecha=?", (ant,))
        hc.execute("UPDATE precios SET centimos=?, stock='IN_STOCK' WHERE sku='X' AND fecha=?", (x_cent, dia))


with bot.subs_db() as s:
    s.execute("DELETE FROM estado")
    for t in ("suscripciones", "ajustes", "objetivos"):
        s.execute(f"DELETE FROM {t}")
sembrar(83)
with bot.subs_db() as s:
    s.execute("DELETE FROM objetivos")
    s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen', '2026-10-16')")
    s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen:83', '2026-10-16')")
foto_nueva("2026-10-17", "2026-10-16", 777)
bot.send = send_falla
bot.maybe_digest("t")
foto_nueva("2026-10-18", "2026-10-17", 777)  # llega D+1 sin cambio de precio, con D sin entregar
bot.send = real_send
enviados.clear()
bot.maybe_digest("t")
textos = [d.get("text", "") for _, d in enviados if d.get("chat_id") == 83]
with bot.subs_db() as s:
    marca = s.execute("SELECT valor FROM estado WHERE clave='resumen'").fetchone()[0]
comprobar(any("7,77" in t for t in textos) and marca == "2026-10-18",
          f"resumen fallido de D se entrega aunque llegue D+1 ({len(textos)} envíos, marca {marca})")

# A) --fecha imposible: error controlado y ninguna foto
antes_fotos = con.execute("SELECT count(*) FROM fotos").fetchone()[0]
valido = c.RAIZ_ESTADO / "valido.json"  # una respuesta buena: lo único malo es el día
valido.write_text(json.dumps({"data": {"products": catalogo([producto("X", 8.00, 8.00, nombre="Baja")])}}))
comprobar(motor.main(["--desde-fichero", str(valido), "--fecha", "2026-13-01"]) == 1
          and con.execute("SELECT count(*) FROM fotos WHERE fecha='2026-13-01'").fetchone()[0] == 0
          and con.execute("SELECT count(*) FROM fotos").fetchone()[0] == antes_fotos,
          "--fecha 2026-13-01: error controlado y sin foto")

# B) una repetición antigua no pisa los datos nuevos del producto, pero guarda sus precios
nombre_ahora = con.execute("SELECT nombre, visto FROM productos WHERE sku='X'").fetchone()
c.guardar_foto(con, "2026-10-01", 1, motor.validar(catalogo([producto("X", 5.00, 5.00, nombre="NombreViejo")]), "2026-10-01"))
despues = con.execute("SELECT nombre, visto FROM productos WHERE sku='X'").fetchone()
comprobar(tuple(despues) == tuple(nombre_ahora) and con.execute("SELECT count(*) FROM precios WHERE sku='X' AND fecha='2026-10-01'").fetchone()[0] == 1,
          f"repetición antigua: metadatos nuevos intactos y precio histórico guardado ({tuple(nombre_ahora)} → {tuple(despues)})")

# C) forget(chat) borra también su marca del resumen
with bot.subs_db() as s:
    s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen:84', '2026-10-17'), ('resumen:85', '2026-10-17')")
bot.forget(84)
with bot.subs_db() as s:
    claves = {r[0] for r in s.execute("SELECT clave FROM estado")}
comprobar("resumen:84" not in claves and "resumen:85" in claves and "resumen" in claves, f"forget borra resumen:<chat> y solo ese ({sorted(claves)})")

print("13) v6.2: el progreso del resumen es por chat (fixture de Codex, ronda 3)")
with bot.subs_db() as s:
    s.execute("DELETE FROM estado")
    for t_ in ("suscripciones", "ajustes", "objetivos"):
        s.execute(f"DELETE FROM {t_}")
sembrar(42)
sembrar(43)
with bot.subs_db() as s:
    s.execute("DELETE FROM objetivos")
foto_nueva("2026-10-21", "2026-10-18", 1000)
with bot.subs_db() as s:
    s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen', '2026-10-21')")
    s.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen:42', '2026-10-21'), ('resumen:43', '2026-10-21')")
entregas, intentos43, falla43 = [], [], [True]


def send_dos(token, chat, tipo, texto, *a, **k):
    if chat == 43:
        intentos43.append(chat)
        if falla43[0]:
            raise bot.TelegramError(500, "sendMessage")  # a 5xx is retried; a 4xx is skipped (see 14)
    entregas.append((chat, "22/10" if "22/10" in texto else "23/10" if "23/10" in texto else "?"))


def marca_de(clave):
    with bot.subs_db() as s:
        r = s.execute("SELECT valor FROM estado WHERE clave=?", (clave,)).fetchone()
    return r[0] if r else None


bot.send = send_dos
foto_nueva("2026-10-22", "2026-10-21", 800)
bot.maybe_digest("t")
foto_nueva("2026-10-23", "2026-10-22", 600)
bot.maybe_digest("t")
bot.maybe_digest("t")
comprobar([e for e in entregas if e[0] == 42] == [(42, "22/10"), (42, "23/10")],
          f"42 recibe 22/10 y 23/10 aunque 43 falle ({entregas})")
comprobar(len(intentos43) == 3 and not any(e[0] == 43 for e in entregas),
          f"43 reintenta 22/10 en cada pasada ({len(intentos43)} intentos, sin entregas)")
comprobar(marca_de("resumen:42") == "2026-10-23" and marca_de("resumen:43") == "2026-10-21" and marca_de("resumen") == "2026-10-21",
          f"marcas: 42={marca_de('resumen:42')}, 43={marca_de('resumen:43')}, global={marca_de('resumen')}")
falla43[0] = False
entregas.clear()
bot.maybe_digest("t")
comprobar(entregas == [(43, "22/10"), (43, "23/10")], f"43 se recupera y recibe 22/10 y 23/10, 42 sin duplicados ({entregas})")
comprobar(marca_de("resumen") == "2026-10-23" and marca_de("resumen:43") == "2026-10-23", "global = mínimo de los chats = 23/10")
entregas.clear()
bot.maybe_digest("t")
comprobar(not entregas, "ya entregado: no se repite")
bot.send = real_send

print("14) v7: fallos y mejoras de las revisiones frescas de Codex y Opus")
import socket  # noqa: E402
import urllib.error  # noqa: E402

_open_real = urllib.request.OpenerDirector.open


def _open_local(self, fullurl, *a, **k):  # the motor's redirect-less opener: only 127.0.0.1 (a test server) is reachable
    if not (fullurl if isinstance(fullurl, str) else fullurl.full_url).startswith("http://127.0.0.1"):
        _sin_red()
    return _open_real(self, fullurl, *a, **k)


urllib.request.OpenerDirector.open = _open_local
c.BASE = V7 = c.BASE.with_name("v7.sqlite")
v7 = c.conectar()
c.crear_esquema(v7)


def f7(sku, cent, ref=None, stock="IN_STOCK", padre=None, nombre=None, variante=None, g=None, tipo=None, url=None):
    nombre = nombre or sku
    completo = f"{nombre} {variante}" if variante else nombre
    return {"sku": sku, "padre": padre, "nombre": completo, "nombre_norm": c.normalizar(completo), "variante": variante,
            "url": url if url is not None else f"marcas/{(padre or sku).lower()}", "centimos": cent, "tachado_centimos": ref,
            "moneda": "EUR", "stock": stock, "percent_off": None, "contenido_g": g, "tipo": tipo}


def foto7(dia, *filas):
    c.guardar_foto(v7, dia, len(filas), [{**f, "visto": dia} for f in filas])


def sub7(chat, sku="RET", marca=None, modo="minimos"):
    with bot.subs_db() as s_:
        s_.execute("INSERT OR REPLACE INTO suscripciones VALUES (?, ?, 'x')", (chat, sku))
        s_.execute("INSERT OR REPLACE INTO ajustes (chat, modo) VALUES (?, ?)", (chat, modo))
        if marca:
            s_.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES (?, ?)", (f"resumen:{chat}", marca))


def ultima(chat):
    with bot.subs_db() as s_:
        r_ = s_.execute("SELECT valor FROM estado WHERE clave=?", (f"resumen:{chat}",)).fetchone()
    return r_[0] if r_ else None


def limpio():
    with bot.subs_db() as s_:
        s_.execute("DELETE FROM estado")
        for t_ in ("suscripciones", "ajustes", "objetivos"):
            s_.execute(f"DELETE FROM {t_}")
    bot.WAITING.clear()


limpio()
BOT_API = lambda token, method, data, timeout=40, photo=None: enviados.append((method, data)) or {}  # noqa: E731
bot.api = BOT_API
bot.send = real_send

# 1) un producto que sale de la web y vuelve (Codex 1, Opus 8)
foto7("2026-09-01", f7("RET", 1000, nombre="Vuelve"), f7("PKG", 1000, g=1000))
foto7("2026-09-02", f7("OTRO", 500), f7("PKG", 1000, g=1000))
foto7("2026-09-03", f7("RET", 800, nombre="Vuelve"), f7("OTRO", 500), f7("PKG", 600, g=500))
foto7("2026-09-04", f7("RET", 2000, nombre="Vuelve"), f7("OTRO", 500), f7("PKG", 600, g=500),
      f7("OOSX", 800, stock="OUT_OF_STOCK"), f7("INX", 800))
with bot.db_readonly() as ro:
    it = bot.digest_data(ro, "2026-09-02", "2026-09-03")
    sale = bot.digest_data(ro, "2026-09-01", "2026-09-02")
DEF = dict(bot.DEFAULTS)
t_obj = bot.build_digest("2026-09-03", ["RET"], it, DEF, {"RET": 900})
t_vuelve = bot.build_digest("2026-09-03", ["RET"], it, DEF, {})
t_sale = bot.build_digest("2026-09-02", ["RET"], sale, DEF, {})
comprobar("RET" in it and t_obj is not None and "TU PRECIO" in t_obj and t_vuelve is not None and "VUELVE" in t_vuelve,
          f"1: vuelve a la web por debajo de su objetivo / con stock: se avisa ({t_obj!r})")
comprobar(t_sale is not None and "YA NO ESTÁ" in t_sale and "YA NO ESTÁ" in (bot.build_digest("2026-09-02", ["RET"], sale, {**DEF, "modo": "todo"}, {}) or ""),
          "1/C: 🚫 ya no está en la web, en los dos modos")

# 2) chats nuevos y sin marca empiezan en la última foto; un 4xx avanza, un 5xx reintenta (Opus 1)
limpio()
with bot.subs_db() as s_:
    s_.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen', '2026-09-01')")
sub7(101)                                  # sin marca: nuevo
sub7(102, marca="2026-09-01")
sub7(103, marca="2026-09-01")
with bot.subs_db() as s_:
    s_.execute("INSERT INTO objetivos VALUES (102, 'RET', 900)")
    s_.execute("INSERT INTO objetivos VALUES (103, 'RET', 900)")
    s_.execute("INSERT INTO objetivos VALUES (101, 'RET', 900)")
envios7 = []


def send7(token, chat, tipo, texto, *a, **k):
    envios7.append(chat)
    if chat == 102:
        raise bot.TelegramError(400, "sendMessage")
    if chat == 103:
        raise bot.TelegramError(500, "sendMessage")


bot.send = send7
bot.maybe_digest("t")
bot.maybe_digest("t")
comprobar(101 not in envios7 and ultima(101) == "2026-09-04", f"2: chat sin marca: nada atrasado, empieza en la última foto ({ultima(101)})")
comprobar(ultima(102) == "2026-09-04" and envios7.count(102) == 2, f"2: un 400 avanza la marca del chat y no se reintenta (una vez por fecha) ({envios7.count(102)} intentos, marca {ultima(102)})")
comprobar(ultima(103) == "2026-09-01" and envios7.count(103) == 2, f"2: un 5xx se reintenta ({envios7.count(103)} intentos, marca {ultima(103)})")
with bot.subs_db() as s_:
    s_.execute("INSERT OR REPLACE INTO estado (clave, valor) VALUES ('resumen:110', '2026-08-01')")
bot.send = real_send
bot.follow(110, "RET")
comprobar(ultima(110) == "2026-09-04", f"2: el primer seguir de un chat pone su marca en la última foto, no en una marca vieja ({ultima(110)})")

# 3) un toque viejo (answerCallbackQuery rechazado) ejecuta igual su acción
def api_viejo(token, method, data, timeout=40, photo=None):
    if method == "answerCallbackQuery":
        raise bot.TelegramError(400, method)
    enviados.append((method, data))
    return {}


bot.api = api_viejo
enviados.clear()
bot.callback("t", {"id": "1", "data": "s|RET", "message": {"chat": {"id": 110, "type": "private"}, "message_id": 1}})
comprobar(any(m in ("sendMessage", "sendPhoto") for m, _ in enviados), "3: toque viejo (400 al contestar): la acción se ejecuta")
bot.api = BOT_API

# 3b) 🔔 en un chat lleno: el teclado no cambia (Telegram contesta 400) y la explicación llega igual
def api_igual(token, method, data, timeout=40, photo=None):
    if method == "editMessageReplyMarkup":
        raise bot.TelegramError(400, method)
    enviados.append((method, data))
    return {}


with bot.subs_db() as s_:
    s_.executemany("INSERT INTO suscripciones VALUES (150, ?, 'x')", [(f"L{n_}",) for n_ in range(bot.MAX_SUBS)])
bot.api = api_igual
enviados.clear()
bot.callback("t", {"id": "1", "data": "f|RET", "message": {"chat": {"id": 150, "type": "private"}, "message_id": 1}})
comprobar(any("Ya sigues" in d.get("text", "") for _, d in enviados), "3b: el tope de productos se explica aunque el teclado no cambie")
bot.api = BOT_API

# 4) el aviso 🎯 pendiente
bot.WAITING["110"] = ("RET", 10 ** 12)
bot.unfollow(110, "RET")
comprobar("110" not in bot.WAITING, "4: dejar de seguir borra el aviso pendiente de ese SKU")
text_t, kb_t = bot.target_menu(110, "RET")
comprobar(any(b["callback_data"] == "x|RET" and "Cancelar" in b["text"] for r_ in kb_t["inline_keyboard"] for b in r_),
          "4: el aviso lleva ✖️ Cancelar")
bot.WAITING["110"] = ("RET", 10 ** 12)
enviados.clear()
bot.callback("t", {"id": "1", "data": "x|RET", "message": {"chat": {"id": 110, "type": "private"}, "message_id": 5}})
comprobar("110" not in bot.WAITING and any(m == "editMessageReplyMarkup" for m, _ in enviados), "4: Cancelar borra la espera y quita los botones")
enviados.clear()
bot.callback("t", {"id": "1", "data": "o|RET", "message": {"chat": {"id": -110, "type": "group"}, "message_id": 5}})
comprobar("-110" not in bot.WAITING and "escribe" not in enviados[-1][1]["text"].lower() and "Cancelar" not in str(enviados[-1][1]),
          "4: en un grupo no se pide escribir (solo botones)")

# 5) los botones de objetivo guardan lo que muestran
bot.follow(110, "RET")
text_t, kb_t = bot.target_menu(110, "RET")
b10 = [b for r_ in kb_t["inline_keyboard"] for b in r_ if b["callback_data"].startswith("k|RET|") and "-10 %" in b["text"]][0]
comprobar(b10["callback_data"] == "k|RET|1800" and "18,00 €" in b10["text"], f"5: el botón lleva los céntimos que muestra ({b10})")
foto7("2026-09-05", f7("RET", 5000, nombre="Vuelve"), f7("OOSX", 800, stock="OUT_OF_STOCK"), f7("INX", 800))      # el precio cambia después de abrir el menú
bot.callback("t", {"id": "1", "data": b10["callback_data"], "message": {"chat": {"id": 110, "type": "private"}, "message_id": 6}})
comprobar(bot.get_target(110, "RET") == 1800, f"5: se guarda 18,00 € aunque el precio ya sea otro ({bot.get_target(110, 'RET')})")

# 6) 🎯 ¡cumplido! solo con stock
bot.set_target(110, "OOSX", 900)
bot.set_target(110, "INX", 900)
comprobar("cumplido" not in bot.product_card(110, "OOSX")[0] and "Agotado" in bot.product_card(110, "OOSX")[0]
          and "cumplido" in bot.product_card(110, "INX")[0], "6: cumplido solo si hay stock")

# 7) 🏆 y mínimos
def base7(fotos, minimo=800, maximo=1000):
    return {"minimo": minimo, "maximo": maximo, "fecha": "2026-10-01", "fotos": fotos}


def ficha7(price, fotos, stock="IN_STOCK", looked=None, **kw):
    return bot.honest_lines({"centimos": price, "tachado_centimos": None, "percent_off": None, "stock": stock,
                             "fecha": "2026-10-20"}, base7(fotos, **kw), looked if looked is not None else fotos + 1)


l12, l13 = "\n".join(ficha7(900, 12)), "\n".join(ficha7(900, 13))
comprobar("Llevo 13 días" in l12 and "Con 14" in l12 and "⬆️" not in l12 and "ℹ️" not in l13 and "⬆️" in l13,
          f"7: sin salto en el día 14 (13 antes + hoy): {l12!r} / {l13!r}")
comprobar("🏆" not in l12 + l13 + "\n".join(ficha7(900, 12, stock="OUT_OF_STOCK")) and "📉 Mínimo visto" in l12,
          "7: 🏆 no marca un mínimo pasado cuando hoy está más caro")
comprobar("🏆 El más barato" in "\n".join(ficha7(700, 13)) and "Siempre" in "\n".join(ficha7(900, 13, minimo=900, maximo=900)),
          "7: 🏆 solo cuando hoy es el mínimo; «Siempre» solo si todo lo visto es igual")
# /mis: un producto que no se mueve no lleva 🏆 (era <=)
c.BASE = hist
sub7(120, "NOREF", modo="minimos")
sub7(120, "EQ", modo="minimos")
t_m, k_m = bot.mine_page(120)
bs = {b["callback_data"]: b["text"] for r_ in k_m["inline_keyboard"] for b in r_}
comprobar("🏆" not in bs["s|NOREF"] and "🏆" in bs["s|EQ"], f"7: /mis: ni trofeo en lo plano ni cuenta con <=: {bs}")
c.BASE = V7

# C) 10 → 8 (avisa) → 10 → 8 (avisa otra vez) → 8 (calla)
dias_r = [f"2026-08-{i:02d}" for i in range(1, 18)]
serie = [1000] * 13 + [800, 1000, 800, 800]
for d_, p_ in zip(dias_r, serie):
    foto7(d_, f7("REC", p_, nombre="Promo"))
with bot.db_readonly() as ro:
    avisos = [bot.build_digest(d_, ["REC"], bot.digest_data(ro, a_, d_), DEF, {}) is not None
              for a_, d_ in zip(dias_r[12:], dias_r[13:])]
comprobar(avisos == [True, False, True, False], f"C: 10→8 avisa, →10 calla, →8 avisa otra vez, 8 se queda y calla ({avisos})")
t_hoy, _ = bot.today_page(dias_r[14], dias_r[15], 0)
comprobar("🏆" in t_hoy and "Promo" in t_hoy, f"C/D: /hoy marca 🏆 con la misma regla ({t_hoy!r})")
t_hoy2, _ = bot.today_page(dias_r[15], dias_r[16], 0)
comprobar("Promo" not in t_hoy2, "C/D: el día que se queda en 8 € no es una bajada")

# 8) gráficas
filas_pk = [{"fecha": "2026-09-01", "centimos": 1000, "contenido_g": 1000}, {"fecha": "2026-09-03", "centimos": 600, "contenido_g": 500},
            {"fecha": "2026-09-04", "centimos": 600, "contenido_g": 500}]
comprobar([r_["fecha"] for r_ in bot.pack_rows(filas_pk)] == ["2026-09-03", "2026-09-04"], "8: la gráfica solo traza el tamaño actual")
pintadas = []
real_diario = graficas.diario
graficas.diario = lambda nombre, rows, periodo: pintadas.append(rows) or real_diario(nombre, rows, periodo)
cap_g, png_g = bot.chart_range("PKG", None)
comprobar(png_g is not None and len(pintadas[-1]) == 2 and all(r_["contenido_g"] == 500 for r_ in pintadas[-1]),
          "8: chart_range lleva contenido_g y descarta el otro tamaño")
graficas.diario = real_diario
textos = []
real_png = graficas._png
graficas._png = lambda fig: textos.append([t_.get_text() for t_ in fig.axes[0].texts]) or real_png(fig)
hoy_s, ayer_s, viejo_s = date.today().isoformat(), (date.today() - timedelta(days=1)).isoformat(), "2026-09-04"
graficas.diario("x", [{"fecha": ayer_s, "centimos": 700, "tachado_centimos": None, "stock": "IN_STOCK", "percent_off": None},
                      {"fecha": hoy_s, "centimos": 600, "tachado_centimos": None, "stock": "IN_STOCK", "percent_off": None}], "P")
graficas.diario("x", [{"fecha": "2026-09-03", "centimos": 700, "tachado_centimos": None, "stock": "IN_STOCK", "percent_off": None},
                      {"fecha": viejo_s, "centimos": 600, "tachado_centimos": None, "stock": "IN_STOCK", "percent_off": None}], "P")
comprobar(any(x.startswith("hoy ") for x in textos[0]) and any(x.startswith("04/09 ") for x in textos[1])
          and not any(x.startswith("hoy ") for x in textos[1]), f"8: el último punto lleva su fecha si no es la foto de hoy ({textos})")
graficas._png = real_png
c.BASE = base_real
llamadas = []
real_compras = graficas.compras
graficas.compras = lambda *a: llamadas.append(a) or real_compras(*a)
with bot.subs_db() as s_:
    s_.execute("INSERT OR REPLACE INTO compras VALUES ('P2',0,'2026-01-05',0,'W','Fuera',1,3000,3000,'[]')")
bot.purchases_chart(bot.OWNER_CHAT, "W")
graficas.compras = real_compras
comprobar(llamadas and llamadas[-1][-1] == "el 15/10", f"8: compras: la línea de precio dice de cuándo es ({llamadas[-1][-1:]})")
c.BASE = V7

# 9) motor
class Resp:
    def __init__(self, cuerpo):
        self.cuerpo = cuerpo

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.cuerpo


abrir_real, url_real = motor.abrir, motor.URL
motor.abrir = lambda peticion: Resp(b"<html>cambio de forma</html>")
crudo = motor.bajar("2026-09-30")
comprobar(crudo == b"<html>cambio de forma</html>" and c.leer_respuesta() == crudo and c.fecha_de_respuesta() == "2026-09-30",
          "9: la respuesta y su fecha se guardan nada más llegar, antes de interpretarla")
v7.execute("DELETE FROM intentos")
comprobar(motor.main([]) == 1 and c.leer_respuesta() == b"<html>cambio de forma</html>" and c.fecha_de_respuesta() == c.hoy()
          and c.intento_de_hoy(v7, c.hoy()) is not None, "9: una respuesta que no se deja interpretar queda guardada con su día y gasta el intento")
import io  # noqa: E402


def http_error(codigo, cuerpo=b""):
    return urllib.error.HTTPError(motor.URL, codigo, "x", {}, io.BytesIO(cuerpo))


def lanza(exc):
    def f(peticion):
        raise exc
    return f


comprobar(motor._SinRedireccion().redirect_request(None, None, 302, "Found", {}, "http://x/otra") is None,
          "9: el manejador de redirecciones no sigue ninguna (sin socket)")
motor.abrir = lanza(http_error(302))
try:
    motor.bajar("2026-09-30")
    comprobar(False, "9: una redirección tenía que contar como fallo")
except motor.DatoInvalido as e:
    comprobar("HTTP 302" in str(e), f"9: redirección = intento fallido, respuesta sintética ({e})")

moneda = producto("USD1", 10.0, 12.0)
moneda["price_range"]["minimum_price"]["final_price"]["currency"] = "USD"
esperar_error(lambda: valida([moneda]), "distinta de EUR", "9: moneda que no es EUR")
regular = producto("USD2", 10.0, 12.0)
regular["price_range"]["minimum_price"]["regular_price"]["currency"] = "GBP"
esperar_error(lambda: valida([regular]), "distinta de EUR", "9: tachado en otra moneda")

buena = json.dumps({"data": {"products": catalogo([producto("OK1", 5.0, 5.0, nombre="Bueno")])}}).encode()


def sin_dns(peticion):
    raise urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))


def corte(peticion):
    raise urllib.error.URLError(ConnectionResetError(104, "reset"))


v7.execute("DELETE FROM intentos")
motor.abrir = sin_dns
comprobar(motor.main([]) == 1 and c.intento_de_hoy(v7, c.hoy()) is None, "9: sin DNS nunca llegó a HSN: la petición del día sigue sin usar")
motor.abrir = lambda peticion: Resp(buena)
comprobar(motor.main([]) == 0 and c.captura_de_hoy(v7, c.hoy()) is not None, "9: y el siguiente intento del mismo día sí descarga")
v7.execute("DELETE FROM fotos WHERE fecha=?", (c.hoy(),))
v7.execute("DELETE FROM precios WHERE fecha=?", (c.hoy(),))
v7.execute("DELETE FROM intentos")
motor.abrir = corte
comprobar(motor.main([]) == 1 and c.intento_de_hoy(v7, c.hoy()) is not None, "9: un corte con la conexión ya abierta sí gasta el intento")
v7.execute("DELETE FROM intentos WHERE 1=1")
for nombre_, exc in (("timeout al conectar o enviar", urllib.error.URLError(TimeoutError("timed out"))),
                     ("timeout sin envolver", TimeoutError("timed out"))):
    motor.abrir = lanza(exc)
    comprobar(motor.main([]) == 1 and c.intento_de_hoy(v7, c.hoy()) is not None, f"N1: {nombre_} gasta el intento")
    v7.execute("DELETE FROM intentos WHERE 1=1")
for nombre_, exc in (("rechazada", ConnectionRefusedError(111, "refused")), ("red inalcanzable", OSError(101, "unreachable"))):
    motor.abrir = lanza(urllib.error.URLError(exc))
    comprobar(motor.main([]) == 1 and c.intento_de_hoy(v7, c.hoy()) is None, f"N1: {nombre_} deja el día sin usar")
    v7.execute("DELETE FROM intentos WHERE 1=1")
c.guardar_respuesta(b"vieja", "2026-10-22")
motor.abrir = lanza(http_error(503, b"new error response"))
comprobar(motor.main([]) == 1 and c.leer_respuesta() == b"new error response" and c.fecha_de_respuesta() == c.hoy()
          and c.captura_de_hoy(v7, c.hoy()) is None and c.intento_de_hoy(v7, c.hoy()) is not None,
          "4: el cuerpo y el día de un HTTP 503 se guardan, sin foto y gastando el intento")
motor.abrir = abrir_real
v7.execute("DELETE FROM intentos WHERE 1=1")

# A, B, 10) buscar por producto, la ficha con variante y el enlace, «desde» en los packs
foto7("2026-09-06",
      f7("EVO-1", 5999, padre="EVO", nombre="Evowhey protein", variante="2Kg Vainilla"),
      f7("EVO-2", 3299, padre="EVO", nombre="Evowhey protein", variante="1Kg Fresa"),
      f7("EVO-3", 1799, padre="EVO", nombre="Evowhey protein", variante="500g Chocolate", stock="OUT_OF_STOCK"),
      f7("EVC-1", 4999, padre="EVC", nombre="Evocasein protein", variante="1Kg Cookies"),
      f7("EVC-2", 2999, padre="EVC", nombre="Evocasein protein", variante="500g Vainilla"),
      f7("CREA", 1999, nombre="Creatina simple"),
      f7("BUN", 2777, nombre="Pack multivitamínico", tipo="bundle"),
      f7("LARGO-1", 1000, padre="LARGO", nombre="N" * 90, variante="500g Sabor muy especial"),
      f7("LARGO-2", 1000, padre="LARGO", nombre="N" * 90, variante="1Kg Otro sabor"),
      f7("RARO", 1000, nombre="Raro", url="con espacio/y ñ"))
bot.send = real_send
t_b, k_b = bot.search_page("protein")
botones = [(b["text"], b["callback_data"]) for r_ in k_b["inline_keyboard"] for b in r_]
comprobar(t_b.startswith("<b>2 productos") and botones == [("Evocasein protein · 2", "p|EVC"), ("Evowhey protein · 3", "p|EVO")],
          f"B: un botón por producto, no por sabor ({botones})")
t_v, k_v, _ = bot.search_reply(110, "evowhey")
comprobar("Evowhey protein" in t_v and [b["text"] for r_ in k_v["inline_keyboard"] for b in r_] == ["1Kg Fresa", "2Kg Vainilla", "500g Chocolate"],
          "B: un solo producto con varias opciones va directo a sus variantes (sabor · tamaño)")
t_c, k_c, _ = bot.search_reply(110, "evowhey vainilla")
comprobar(t_c.startswith("<b>Evowhey protein</b>\n📦 2Kg Vainilla") and "💶 <b>59,99 €</b>" in t_c, f"B: una sola variante va directa a la ficha ({t_c!r})")
enviados.clear()
bot.callback("t", {"id": "1", "data": "p|EVO", "message": {"chat": {"id": 110, "type": "private"}, "message_id": 1}})
comprobar("s|EVO-1" in str(enviados[-1][1]["reply_markup"]), "B: tocar el producto abre sus variantes")
comprobar(bot.search_reply(110, "creatina simple")[0].startswith("<b>Creatina simple</b>"), "B: un producto sin variantes va a su ficha")
url_btn = [b for r_ in k_c["inline_keyboard"] for b in r_ if "url" in b]
comprobar(url_btn == [{"text": "🛒 Ver en HSN", "url": "https://www.hsnstore.com/marcas/evo"}], f"A: botón 🛒 Ver en HSN ({url_btn})")
comprobar(not any("url" in b for r_ in bot.card_keyboard(110, "RARO")["inline_keyboard"] for b in r_), "A: una URL rara no produce botón (Telegram rechazaría el teclado)")
t_l, k_l = bot.variants_page("LARGO")
largo = [b["text"] for r_ in k_l["inline_keyboard"] for b in r_]
comprobar(largo == ["1Kg Otro sabor", "500g Sabor muy especial"], f"10: variantes de un nombre largo: se ve el sabor ({largo})")
with bot.subs_db() as s_:
    s_.execute("INSERT OR REPLACE INTO suscripciones VALUES (110, 'LARGO-1', 'x'), (110, 'BUN', 'x')")
t_m, k_m = bot.mine_page(110)
mis = [b["text"] for r_ in k_m["inline_keyboard"] for b in r_]
largo_m = [x for x in mis if "500g Sabor muy especial" in x]
comprobar(largo_m and len(largo_m[0]) <= 60 and any("desde 27,77 €" in x for x in mis), f"10/E: /mis recorta el nombre y no el sabor; packs «desde» ({mis})")
comprobar("💶 <b>desde 27,77 €</b>" in bot.product_card(110, "BUN")[0], "E: la ficha de un pack dice «desde»")

# C) /ajustes: dos modos y pausa; lo enviado coincide con lo prometido
t_s, k_s = bot.settings_page(130)
cbs = [b["callback_data"] for r_ in k_s["inline_keyboard"] for b in r_]
comprobar(cbs == ["a|m|minimos", "a|m|todo", "a|p|1"] and "Solo buenos precios" in str(k_s) and "Cualquier cambio" in str(k_s),
          f"C: /ajustes = 2 modos + pausa ({cbs})")
with bot.subs_db() as s_:
    s_.execute("INSERT OR REPLACE INTO ajustes (chat, modo) VALUES (131, 'bajadas')")
comprobar(bot.get_settings(131)["modo"] == "minimos" and bot.DEFAULTS["modo"] == "minimos", "C: el modo antiguo «si baja» pasa al nuevo por defecto")
comprobar(not bot.set_setting(131, "stock", 0) and not bot.set_setting(131, "modo", "bajadas"), "C: ya no hay interruptor de stock ni modo intermedio")
calla = bot.build_digest("2026-09-16", ["B1", "B2", "B3"], {
    "B1": fila_d("Baja normal", 1000, 900, 800), "B2": fila_d("Sube", 1000, 1100, 800), "B3": fila_d("Se agota", 1000, 1000, 800, ns="OUT_OF_STOCK")},
    DEF, {})
habla = bot.build_digest("2026-09-16", ["B1", "B2", "B3"], {
    "B1": fila_d("Baja normal", 1000, 900, 800), "B2": fila_d("Sube", 1000, 1100, 800), "B3": fila_d("Se agota", 1000, 1000, 800, ns="OUT_OF_STOCK")},
    {**DEF, "modo": "todo"}, {})
comprobar(calla is None and "BAJAN" in habla and "SUBEN" in habla and "SE AGOTÓ" in habla, "C: por defecto callan bajadas normales, subidas y agotados; «Cualquier cambio» los trae")
bot.follow(140, "CREA")
w1 = bot.follow(141, "EVO-1")
with bot.subs_db() as s_:
    s_.execute("INSERT OR REPLACE INTO ajustes (chat, modo) VALUES (142, 'todo')")
w2 = bot.follow(142, "EVC-1")
comprobar("más bajo visto" in w1 and "stock" in w1 and "cambia su precio" not in w1 and "cambia su precio" in w2,
          f"C: el texto de seguir dice lo que se envía en cada modo ({w1!r} / {w2!r})")
comprobar("más bajo visto" in bot.help_text() and "3️⃣" in bot.help_text() and "evowhey chocolate" in bot.help_text(), "C/B: la ayuda dice lo mismo y su ejemplo da una lista corta")

# respaldo: al disco de copias, validado por sí mismo
import shutil  # noqa: E402,F811

respaldo.trash = lambda p: p.unlink(missing_ok=True)
respaldo.MOUNT, respaldo.BACKUPS = c.RAIZ_DATOS / "disco2", c.RAIZ_DATOS / "disco2" / "hsnstore"
respaldo.MOUNT.mkdir(exist_ok=True)
c.BASE = V7
os.path.ismount = lambda p: False
try:
    respaldo.create()
    comprobar(False, "respaldo: sin disco montado tenía que negarse")
except RuntimeError as e:
    comprobar("not a mounted" in str(e) and not respaldo.BACKUPS.exists(), f"respaldo: se niega si el destino no está montado ({e})")
os.path.ismount = lambda p: True
respaldo.BACKUPS.mkdir()
for n_ in range(1, 10):
    shutil.copy(V7, respaldo.BACKUPS / f"2026-01-0{n_}.sqlite")
dst = respaldo.create()
quedan = sorted(p_.name for p_ in respaldo.BACKUPS.iterdir())
comprobar(dst.name == "2026-09-06.sqlite" and len([x for x in quedan if not x.endswith(".bot.sqlite")]) == 7 and "2026-09-06.bot.sqlite" in quedan and not any(x.endswith(".tmp") for x in quedan),
          f"respaldo: 7 generaciones, sin restos de preparación ({quedan})")
with respaldo.closing(respaldo.open_readonly(dst)) as cp:
    respaldo.verify_prices(cp, "2026-09-06")
mala = respaldo.BACKUPS / "mala.sqlite"
shutil.copy(dst, mala)
with sqlite3.connect(mala) as mc:
    mc.execute("DELETE FROM precios WHERE sku='CREA' AND fecha='2026-09-06'")
try:
    with respaldo.closing(respaldo.open_readonly(mala)) as cp:
        respaldo.verify_prices(cp, "2026-09-06")
    comprobar(False, "respaldo: una copia a la que le faltan filas tenía que fallar")
except RuntimeError as e:
    comprobar("holds" in str(e), f"respaldo: la copia se valida contra sí misma ({e})")
c.BASE = V7

v7.close()
con.close()
print()
print("FALLOS:" if fallos else "TODO OK", fallos or "")
raise SystemExit(1 if fallos else 0)
