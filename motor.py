#!/usr/bin/env python3
"""Motor del monitor de precios de HSN: UNA peticion al dia y una foto completa en SQLite.

Capture rules:
  - una sola peticion al dia, sin reintentos por HTTP;
  - el intento se apunta ANTES de salir a internet (asi el timer y una ejecucion a mano no pueden
    hacer dos descargas el mismo dia);
  - la validacion va antes de escribir y la foto entra entera o no entra nada;
  - un intento fallido nunca toca la foto valida.

Uso:  python3 motor.py                    la foto del dia, si toca
      python3 motor.py --resumen          solo imprime el resumen; no pide nada
      python3 motor.py --desde-fichero [ruta] [--fecha AAAA-MM-DD]
                                          reprocesa una respuesta ya guardada (por defecto la ultima);
                                          no pide nada a HSN: sirve para arreglar un fallo de codigo
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import re
import socket
import urllib.error
import urllib.request
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import comun as c

URL = "https://www.hsnstore.com/graphql"
TIMEOUT = 240  # measured: 52 s for the whole catalogue; the timer allows for a slow day
AGENTE = "hsn-precios/0.1 (consulta diaria del catalogo publico)"
STOCKS = {"IN_STOCK", "OUT_OF_STOCK"}

QUERY = """
query Catalogo($size: Int!, $page: Int!) {
  products(search: "", pageSize: $size, currentPage: $page) {
    total_count
    page_info { page_size current_page total_pages }
    items {
      uid sku name url_key type_id status visibility stock_status
      price_range {
        minimum_price {
          regular_price { value currency }
          final_price { value currency }
          discount { percent_off }
        }
      }
      ... on ConfigurableProduct {
        variants {
          attributes { label code value_index }
          product {
            sku stock_status
            price_range {
              minimum_price {
                regular_price { value currency }
                final_price { value currency }
                discount { percent_off }
              }
            }
          }
        }
      }
    }
  }
}
"""


class DatoInvalido(Exception):
    """The answer cannot be trusted, so it is not written."""


class SinRespuesta(DatoInvalido):
    """The request never reached HSN (no DNS, connection refused, no route): it does not use up the day's request."""


class _SinRedireccion(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None  # urllib then raises HTTPError(3xx): a redirect is that day's failed attempt, not a second request


def abrir(peticion):
    return urllib.request.build_opener(_SinRedireccion).open(peticion, timeout=TIMEOUT)


def no_llego(motivo: object) -> bool:
    # Only errors that prove nothing was sent. A timeout never does (urllib wraps send-phase timeouts too).
    return isinstance(motivo, (socket.gaierror, ConnectionRefusedError)) or (
        isinstance(motivo, OSError) and motivo.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN))


def bajar(fecha: str) -> bytes:
    """The one request of the day. The raw answer and its day are saved right here, before anyone parses it."""
    cuerpo = json.dumps({"query": QUERY, "variables": {"size": 5000, "page": 1}}).encode()
    peticion = urllib.request.Request(
        URL, data=cuerpo, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": AGENTE})
    try:
        with abrir(peticion) as r:
            crudo = r.read()
    except urllib.error.HTTPError as e:
        try:
            c.guardar_respuesta(e.read(), fecha)  # the error body is kept too; it is never parsed into a snapshot
        except Exception:
            pass
        raise DatoInvalido(f"HTTP {e.code}") from None
    except urllib.error.URLError as e:
        raise (SinRespuesta if no_llego(e.reason) else DatoInvalido)(f"red: {type(e.reason).__name__}") from None
    except Exception as e:
        raise DatoInvalido(f"red: {type(e).__name__}") from None
    c.guardar_respuesta(crudo, fecha)  # kept so a code bug can be replayed without asking HSN again
    return crudo


def catalogo_de(crudo: bytes) -> dict:
    """The catalogue inside a raw answer, or DatoInvalido: shape problems never leak as other errors."""
    if not crudo.lstrip().startswith(b"{"):
        raise DatoInvalido("la respuesta no es JSON (reto de Cloudflare?)")
    try:
        datos = json.loads(crudo)
    except ValueError:
        raise DatoInvalido("JSON malformado") from None
    if not isinstance(datos, dict):
        raise DatoInvalido("respuesta con forma inesperada")
    if datos.get("errors"):
        raise DatoInvalido(f"GraphQL: {json.dumps(datos['errors'])[:200]}")
    catalogo = (datos.get("data") or {}).get("products")
    if not isinstance(catalogo, dict):
        raise DatoInvalido("la respuesta no trae data.products")
    return catalogo


def importe(minimo: dict, campo: str, donde: str) -> int:
    """Cents from a price field, refusing anything that is not a finite, non-negative amount."""
    valor = (minimo.get(campo) or {}).get("value")
    if valor is None:
        raise DatoInvalido(f"{donde}: sin {campo}")
    try:
        d = Decimal(str(valor))
    except (InvalidOperation, ValueError):
        raise DatoInvalido(f"{donde}: {campo} ilegible ({valor!r})") from None
    if not d.is_finite() or d < 0:
        raise DatoInvalido(f"{donde}: {campo} no es un importe valido ({valor!r})")
    return int((d * 100).to_integral_value(rounding=ROUND_HALF_UP))


def precios_de(producto: dict, donde: str) -> tuple[int, int, str]:
    minimo = ((producto.get("price_range") or {}).get("minimum_price")) or {}
    final = importe(minimo, "final_price", donde)
    regular = importe(minimo, "regular_price", donde)
    moneda = ((minimo.get("final_price") or {}).get("currency") or "").strip()
    if not moneda or len(moneda) > 8:
        raise DatoInvalido(f"{donde}: moneda ausente o rara ({moneda!r})")
    otra = ((minimo.get("regular_price") or {}).get("currency") or moneda).strip()
    if moneda != "EUR" or otra != "EUR":
        raise DatoInvalido(f"{donde}: moneda distinta de EUR ({moneda!r}/{otra!r})")
    return final, regular, moneda


def stock_de(producto: dict, donde: str) -> str:
    stock = (producto.get("stock_status") or "").strip()
    if stock not in STOCKS:
        raise DatoInvalido(f"{donde}: stock ausente o desconocido ({stock!r})")
    return stock


PESO_RE = re.compile(r"\s*(\d+(?:[.,]\d+)?)\s*(kg|g)\s*", re.I)


def contenido_g(atributos: list[dict] | None) -> int | None:
    """Grams of the net quantity from the structured variant attribute code=content_weight (label "1Kg", "150g").

    None when there is no such attribute, it cannot be read as one plain weight, or two attributes disagree:
    the name is never consulted ("Pack 2 x 500g" is whatever HSN's attribute says)."""
    gramos = set()
    for a in atributos or []:
        if a.get("code") != "content_weight":
            continue
        m = PESO_RE.fullmatch(a.get("label") or "")
        if not m:
            return None
        n = Decimal(m[1].replace(",", "."))
        gramos.add(int((n * (1000 if m[2].lower() == "kg" else 1)).to_integral_value(rounding=ROUND_HALF_UP)))
    return gramos.pop() if len(gramos) == 1 and min(gramos | {1}) > 0 else None


def percent_off(producto: dict) -> float | None:
    """HSN's own discount percent for the row, as the API gives it; None when it gives none."""
    minimo = ((producto.get("price_range") or {}).get("minimum_price")) or {}
    valor = (minimo.get("discount") or {}).get("percent_off")
    try:
        d = Decimal(str(valor)) if valor is not None else None
    except (InvalidOperation, ValueError):
        return None
    return float(d) if d is not None and d.is_finite() and 0 <= d <= 100 else None


def fila(producto: dict, padre: dict | None, etiqueta: str | None, fecha: str,
         atributos: list[dict] | None = None) -> dict:
    donde = producto.get("sku") or "?"
    final, regular, moneda = precios_de(producto, donde)
    nombre = (padre or producto).get("name") or ""
    return {
        "sku": producto["sku"],
        "padre": padre["sku"] if padre else None,
        "nombre": f"{nombre} {etiqueta}".strip() if etiqueta else nombre,
        "nombre_norm": c.normalizar(f"{nombre} {etiqueta or ''}"),
        "variante": etiqueta,
        "url": (padre or producto).get("url_key"),
        "centimos": final,
        "tachado_centimos": regular,
        "moneda": moneda,
        "stock": stock_de(producto, donde),
        "percent_off": percent_off(producto),
        "contenido_g": contenido_g(atributos),
        "visto": fecha,
        "tipo": None if padre else producto.get("type_id") or None,
    }


def validar(catalogo: dict, fecha: str) -> list[dict]:
    """One row per sellable SKU: the variants of a configurable product, and the bundle/simple product itself.

    The catalogue carries three types (16/10/2026): configurable with variants, and bundle and simple with a
    price of their own. total_count counts products received, not sellable rows.
    """
    items = catalogo.get("items") or []
    total = catalogo.get("total_count")
    if total is None or len(items) != total:
        raise DatoInvalido(f"items {len(items)} != total_count {total}")
    paginas = (catalogo.get("page_info") or {}).get("total_pages")
    if paginas not in (1, None):
        raise DatoInvalido(f"la respuesta trae {paginas} paginas; se esperaba una")
    filas: list[dict] = []
    for it in items:
        if not it.get("sku"):
            raise DatoInvalido(f"producto sin sku: {it.get('uid')}")
        variantes = it.get("variants") or []
        if it.get("type_id") == "configurable":
            if not variantes:
                raise DatoInvalido(f"{it['sku']} es configurable y no trae variantes")
            for v in variantes:
                producto = v.get("product") or {}
                if not producto.get("sku"):
                    raise DatoInvalido(f"variante sin sku en {it['sku']}")
                etiqueta = " ".join(a.get("label") or "" for a in (v.get("attributes") or [])).strip()
                filas.append(fila(producto, it, etiqueta or None, fecha, v.get("attributes")))
        elif variantes:
            raise DatoInvalido(f"{it['sku']} es {it.get('type_id')} y trae variantes: forma desconocida")
        else:
            filas.append(fila(it, None, None, fecha))
    skus = [f["sku"] for f in filas]
    if len(set(skus)) != len(skus):
        raise DatoInvalido("SKU repetidos en la misma respuesta")
    if not filas:
        raise DatoInvalido("respuesta sin filas vendibles")
    return filas


def resumen(con, desde: str, hasta: str) -> str:
    """One line for the daily notice, from the last two complete photos."""
    d = c.cambios(con, desde, hasta)
    if not d["total"]:
        return f"HSN {hasta}: sin datos que comparar"
    trozos = []
    for clave, titulo in (("bajadas", "bajadas"), ("subidas", "subidas"), ("nuevas", "nuevas"),
                          ("fuera", "fuera"), ("vuelven", "vuelven"), ("se_agotan", "se agotan")):
        if d[clave]:
            trozos.append(f"{len(d[clave])} {titulo}")
    if d["tachado"]:
        trozos.append(f"{len(d['tachado'])} con el tachado cambiado")
    destacadas = sorted(d["bajadas"] + d["subidas"],
                        key=lambda f: abs((f["ahora_centimos"] or 0) - (f["antes_centimos"] or 0)), reverse=True)[:2]
    cola = "".join(f"\n  {c.etiqueta(f)}: {c.euros(f['antes_centimos'])} → {c.euros(f['ahora_centimos'])}"
                   for f in destacadas)
    return f"HSN {desde} → {hasta}: {d['total']} filas, " + ", ".join(trozos or ["sin cambios"]) + cola


def guardar_del_catalogo(con, fecha: str, catalogo: dict) -> str:
    """Validate and store the two last steps, shared by the live run and the replay."""
    filas = validar(catalogo, fecha)
    hecha = c.captura_de_hoy(con, fecha)
    if hecha:  # a replay over today's photo only fills what the columns lacked
        if hecha["total_count"] != catalogo["total_count"] or hecha["filas"] != len(filas):
            raise DatoInvalido(f"la respuesta guardada ({len(filas)} filas) no es la foto de {fecha} ({hecha['filas']})")
        return (f"foto de {fecha} ya existía: completados porcentaje y cantidad en "
                f"{c.completar_foto(con, fecha, filas)} filas de {len(filas)}")
    c.guardar_foto(con, fecha, catalogo["total_count"], filas)
    agotados = sum(1 for f in filas if f["stock"] == "OUT_OF_STOCK")
    return (f"foto de {fecha} guardada: {len(filas)} filas de precio "
            f"({catalogo['total_count']} productos), {agotados} agotados")


def main(argv: list[str]) -> int:
    con = c.conectar()
    try:
        c.crear_esquema(con)

        if "--resumen" in argv:
            fechas = c.fechas_recientes(con, 2)
            print(resumen(con, fechas[1], fechas[0]) if len(fechas) > 1 else "solo hay una foto: nada que comparar")
            return 0

        if "--desde-fichero" in argv:
            i = argv.index("--desde-fichero")
            ruta = argv[i + 1] if len(argv) > i + 1 and not argv[i + 1].startswith("-") else str(c.ULTIMA_RESPUESTA)
            # Replay into the day the answer was asked, never into "today": an old answer must not pass as fresh.
            fecha = argv[argv.index("--fecha") + 1] if "--fecha" in argv[i:] and len(argv) > argv.index("--fecha") + 1 \
                else c.fecha_de_respuesta(ruta)
            try:  # a real calendar day: 2026-13-01 would sort as the newest photo and poison every card
                if not fecha or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fecha):
                    raise ValueError
                date.fromisoformat(fecha)
            except ValueError:
                print(f"el fichero {ruta} no dice de que dia es: pasa --fecha AAAA-MM-DD si de verdad es de ese dia")
                return 1
            try:
                catalogo = catalogo_de(c.leer_respuesta(ruta))
                print(guardar_del_catalogo(con, fecha, catalogo))
            except DatoInvalido as e:
                print(f"el fichero {ruta} tampoco vale: {e}")
                return 1
            except Exception as e:  # never leak a raw traceback to the notice
                print(f"error leyendo {ruta}: {type(e).__name__}: {e}")
                return 1
            return 0

        c.RAIZ_ESTADO.mkdir(parents=True, exist_ok=True)
        with open(c.BLOQUEO, "w") as cerrojo:
            fcntl.flock(cerrojo, fcntl.LOCK_EX)
            fecha = c.hoy()  # fixed inside the lock: a wait across midnight must not shift the day
            if c.captura_de_hoy(con, fecha):
                print(f"ya hay foto de {fecha}: nada que hacer")
                return 0
            if c.intento_de_hoy(con, fecha):
                print(f"ya se intento hoy ({fecha}): no se pide otra vez "
                      f"(si fue un fallo de codigo: arreglalo y usa --desde-fichero)")
                return 0
            id_intento = c.apuntar_intento(con, fecha)
            try:
                mensaje = guardar_del_catalogo(con, fecha, catalogo_de(bajar(fecha)))
            except SinRespuesta as e:  # never reached HSN: the day's request is still unused (the 13:15 run may retry)
                c.cerrar_intento(con, id_intento, "sin_respuesta", str(e))
                print(f"trabajo del {fecha} sin respuesta de HSN, la peticion del dia sigue sin usar: {e}")
                return 1
            except DatoInvalido as e:
                c.cerrar_intento(con, id_intento, "fallo", str(e))
                print(f"trabajo del {fecha} fallido, sin tocar la foto buena: {e}")
                return 1
            except Exception as e:  # anything unexpected still closes the attempt
                c.cerrar_intento(con, id_intento, "fallo", f"{type(e).__name__}: {e}")
                print(f"trabajo del {fecha} fallido, sin tocar la foto buena: {type(e).__name__}: {e}")
                return 1
            c.cerrar_intento(con, id_intento, "ok")
        print(mensaje)
        fechas = c.fechas_recientes(con, 2)
        if len(fechas) > 1:
            print(resumen(con, fechas[1], fechas[0]))
        return 0
    finally:
        con.close()


def cli() -> int:
    parser = argparse.ArgumentParser(description="Capture or summarize the public HSN price catalogue.")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--resumen", action="store_true", help="Summarize the two latest saved snapshots.")
    modes.add_argument("--desde-fichero", nargs="?", const="", metavar="FILE",
                       help="Replay a saved catalogue locally. Defaults to the latest response file.")
    parser.add_argument("--fecha", metavar="YYYY-MM-DD", help="Snapshot date for a local replay.")
    args = parser.parse_args()
    if args.fecha and args.desde_fichero is None:
        parser.error("--fecha requires --desde-fichero")
    if args.resumen:
        return main(["--resumen"])
    if args.desde_fichero is None:
        return main([])
    replay = ["--desde-fichero"]
    if args.desde_fichero:
        replay.append(args.desde_fichero)
    if args.fecha:
        replay.extend(("--fecha", args.fecha))
    return main(replay)


if __name__ == "__main__":
    raise SystemExit(cli())
