#!/usr/bin/env python3
"""Import purchase history from the operator's signed-in Chrome session."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import suppress
from datetime import date

import comun as c

HOST = "https://www.hsnstore.com"
HISTORY = HOST + "/sales/order/history"
SESSION = c.setting("HSN_BROWSER_SESSION", "hsn-compras")
CDP_PORT = c.setting("HSN_CDP_PORT", "9222")
QUERY = ("{ customer { orders(pageSize: 200) { total_count items { number items { product_sku product_name "
         "quantity_ordered product_sale_price { value } discounts { label amount { value } } } } } } }")
DATES_JS = r"""(()=>{const t=document.body.innerText,o={};
for(const b of t.split(/pedido #/i).slice(1)){const m=b.match(/^(\d+)/),d=b.slice(0,400).match(/Realizado\s+(\d+)\/(\d+)\/(\d+)/);
 if(m&&!o[m[1]])o[m[1]]=d?[+d[1],+d[2],+d[3]]:null}
return JSON.stringify({o:o,months:[...document.querySelectorAll("select[name=month] option")].map(e=>+e.value),
 years:[...document.querySelectorAll("select[name=year] option")].map(e=>+e.value),url:location.href})})()"""
ME_JS = ("(async()=>{const r=await fetch('/graphql',{method:'POST',credentials:'include',headers:{'content-type':"
         "'application/json'},body:JSON.stringify({query:'{customer{firstname}}'})});"
         "return JSON.stringify(!!(await r.json()).data?.customer)})()")  # the history page can render while logged out
GRAPHQL_JS = ("(async()=>{const r=await fetch('/graphql',{method:'POST',credentials:'include',"
              "headers:{'content-type':'application/json'},body:JSON.stringify({query:%s})});"
              "return JSON.stringify(await r.json())})()" % json.dumps(QUERY))
FILLED_JS = ("JSON.stringify(document.querySelector('#form-login-username').value.length>0"
             "&&document.querySelector('#form-login-password').value.length>0)")
OPEN_LOGIN_JS = ("[...document.querySelectorAll('button')].find(b=>b.offsetParent&&"
                 "/^Iniciar sesi.n o registrarse/.test(b.innerText.trim())).click()")


def ab(*args: str, tolerate: bool = False) -> str:
    """One agent-browser command in our own session; returns its stdout."""
    env = {**os.environ, "AGENT_BROWSER_SESSION": SESSION}
    r = subprocess.run(["agent-browser", *args], capture_output=True, text=True, timeout=120, env=env)
    if r.returncode and not tolerate:
        raise RuntimeError(f"agent-browser {args[0]} failed: {(r.stderr or r.stdout)[-200:]}")
    return r.stdout.strip()


def ev(js: str):
    out = ab("eval", js).splitlines()[-1]
    return json.loads(json.loads(out))


def goto(url: str) -> None:
    ab("open", url)
    time.sleep(1.5)


def login() -> None:
    """The run's single login attempt: Chrome autofills the form (accept its suggestion if it did not), then Enter."""
    goto(HOST + "/customer/account/login")
    ab("eval", OPEN_LOGIN_JS)
    ab("wait", "#form-login-password")
    ab("click", "#form-login-username")
    time.sleep(1.5)
    if not ev(FILLED_JS):
        ab("press", "ArrowDown")
        ab("press", "Enter")
        time.sleep(1)
    if not ev(FILLED_JS):
        raise SystemExit("HSN session is logged out and Chrome did not autofill the login form")
    ab("focus", "#form-login-password")
    ab("press", "Enter")
    time.sleep(4)


def effective(unit: float, qty: int, discounts: list[list]) -> int:
    """Unit price in cents after the line's promos (2x1 etc.), never negative."""
    return max(0, round((unit * qty - sum(a for _, a in discounts)) / qty * 100))


def tab_ids() -> set[str]:
    return {t["tabId"] for t in json.loads(ab("tab", "list", "--json"))["data"]["tabs"]}


def open_history(auto_login: bool) -> tuple[set[str], dict]:
    """Open the history page in a new tab of Chrome; with `auto_login`, renew a logged-out session (one attempt)."""
    ab("connect", CDP_PORT)
    before = tab_ids()
    ab("tab", "new", HISTORY)
    mine = tab_ids() - before  # close exactly the tab we opened, whatever the page navigated to
    try:
        time.sleep(2)
        probe = ev(DATES_JS)
        if auto_login and not (probe["years"] and ev(ME_JS)):
            login()
            for _ in range(3):  # right after a login HSN bounces the history page to the account page; it opens on a later try
                goto(HISTORY)
                time.sleep(2)
                probe = ev(DATES_JS)
                if probe["years"]:
                    break
                goto(HOST + "/customer/account")
                time.sleep(2)
        if not (probe["years"] and ev(ME_JS)):
            raise SystemExit("HSN session is logged out in Chrome and " + (
                "the one autofill login attempt did not log in" if auto_login
                else "the daily check (compras.py --check) did not renew it"))
    except BaseException:
        close_tabs(mine)
        raise
    return mine, probe


def close_tabs(tabs: set[str]) -> None:
    for tab in tabs:
        ab("tab", "close", tab, tolerate=True)


def rebuild() -> tuple[int, int]:
    mine, probe = open_history(auto_login=False)
    try:
        orders = ev(GRAPHQL_JS)["data"]["customer"]["orders"]
        found: dict[str, tuple[int, int, int | None]] = {}  # pedido -> (year, month, day or None)
        for year in probe["years"]:
            goto(f"{HISTORY}?year={year}&search_keyword=&limit=50")
            for month in ev(DATES_JS)["months"]:
                goto(f"{HISTORY}?year={year}&month={month}&search_keyword=&limit=50")
                for pedido, d in ev(DATES_JS)["o"].items():
                    if pedido not in found or d:  # the "last order" banner repeats on every page: first sight wins
                        if d and d[1] == month:
                            found[pedido] = (2000 + d[2], d[1], d[0])
                        elif pedido not in found and not d:
                            found[pedido] = (year, month, None)
    finally:
        close_tabs(mine)
    rows = []
    for order in orders["items"]:
        if order["number"] not in found:
            raise RuntimeError(f"order {order['number']} not listed in the history pages")
        y, m, d = found[order["number"]]
        if not 2020 <= y <= date.today().year:
            raise RuntimeError(f"order {order['number']}: year {y} outside 2020-today")
        fecha = f"{y}-{m:02d}-{d:02d}" if d else f"{y}-{m:02d}"
        for n, it in enumerate(order["items"]):
            unit, qty = it["product_sale_price"]["value"], it["quantity_ordered"]
            disc = [[x["label"], x["amount"]["value"]] for x in it["discounts"] or []]
            rows.append((order["number"], n, fecha, 0 if d else 1, it["product_sku"], it["product_name"], qty,
                         round(unit * 100), effective(unit, qty, disc), json.dumps(disc, ensure_ascii=False)))
    if len(order_ids := {r[0] for r in rows}) != orders["total_count"]:
        raise RuntimeError(f"{len(order_ids)} orders read, HSN says {orders['total_count']}")
    with sqlite3.connect(c.RAIZ_DATOS / "bot.sqlite", timeout=10) as con:
        con.executescript(c.COMPRAS_SCHEMA)
        con.execute("DELETE FROM compras")
        con.executemany("INSERT INTO compras VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    os.chmod(c.RAIZ_DATOS / "bot.sqlite", 0o600)
    return len(order_ids), len(rows)


def cli() -> int:
    parser = argparse.ArgumentParser(description="Import HSN purchases from a signed-in Chrome session.")
    parser.add_argument("--check", action="store_true", help="Check the session and renew it once if needed.")
    args = parser.parse_args()
    try:
        if args.check:  # daily: renew the HSN session (the only place that logs in, so one attempt a day)
            close_tabs(open_history(auto_login=True)[0])
            print("HSN session ok")
        else:
            print("orders %d, lines %d" % rebuild())
    except (RuntimeError, OSError, subprocess.SubprocessError, sqlite3.Error, KeyError, ValueError) as e:
        print(f"compras failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    finally:
        with suppress(OSError, subprocess.SubprocessError):
            ab("close", tolerate=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
