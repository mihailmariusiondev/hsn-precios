"""Charts of the bot (matplotlib, Agg, no pyplot: safe in a long-running process). Both return PNG bytes."""

from __future__ import annotations

import io
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import matplotlib
from matplotlib.dates import AutoDateLocator, DateFormatter, YearLocator
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

matplotlib.rcParams.update({"font.family": "DejaVu Sans", "font.size": 13, "axes.edgecolor": "#d5dae0",
                            "axes.spines.top": False, "axes.spines.right": False, "axes.grid": True,
                            "grid.color": "#eef1f4", "grid.linewidth": 1, "xtick.color": "#6b7480",
                            "ytick.color": "#6b7480"})
GREEN, GREY, ORANGE, INK, MUTED, OOS = "#0a7a55", "#9aa3ad", "#e8730c", "#1d2530", "#6b7480", "#b8bec6"


def eur(v: float) -> str:
    return f"{v:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")


def _axis_eur(ax, top: float) -> None:
    ax.set_ylim(0, top * 1.18)
    ax.yaxis.set_major_formatter(lambda v, _: eur(v).replace(",00", ""))


def _png(fig: Figure) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    return buf.getvalue()


def _runs(rows: list[dict]) -> list[list[dict]]:
    """Consecutive photo days with the same stock state: a missing day or a stock change breaks the line."""
    runs: list[list[dict]] = []
    for r in rows:
        if (runs and (r["day"] - runs[-1][-1]["day"]).days == 1 and r["ok"] == runs[-1][-1]["ok"]):
            runs[-1].append(r)
        else:
            runs.append([r])
    return runs


def diario(name: str, rows: list[dict], period: str) -> bytes:
    """rows: dicts fecha, centimos, tachado_centimos, stock, percent_off (ascending, centimos not None)."""
    pts = [{"day": datetime.strptime(r["fecha"], "%Y-%m-%d"), "p": r["centimos"] / 100,
            "ref": (r["tachado_centimos"] or 0) / 100 or None, "ok": r["stock"] == "IN_STOCK", "pct": r["percent_off"]}
           for r in rows]
    fig = Figure(figsize=(10, 6), dpi=130)
    FigureCanvasAgg(fig)
    ax = fig.subplots()
    # HSN's PVPR: only where HSN printed one; broken like the price.
    first = True
    for run in _runs([p for p in pts if p["ref"]]):
        ax.step([p["day"] for p in run], [p["ref"] for p in run], where="post", color=GREY, lw=2, ls=(0, (6, 4)),
                label="PVPR de HSN (tachado)" if first else None)
        if len(run) == 1:
            ax.scatter([run[0]["day"]], [run[0]["ref"]], s=25, color=GREY)
        first = False
    labels = {"ok": "Precio real", "no": "Agotado (último precio)"}
    for run in _runs(pts):
        x, y = [p["day"] for p in run], [p["p"] for p in run]
        col, key = (GREEN, "ok") if run[0]["ok"] else (OOS, "no")
        ax.step(x, y, where="post", color=col, lw=3, label=labels.pop(key, None))
        if run[0]["ok"]:
            ax.fill_between(x, y, step="post", color=GREEN, alpha=0.07)
        if not run[0]["ok"]:  # sold-out days: grey band behind the grey line
            ax.axvspan(x[0], x[-1] + timedelta(days=1), color="#f0f2f4", zorder=0)
        if len(run) == 1 or not run[0]["ok"]:  # an isolated day (or a sold-out day) still shows: hollow dot
            ax.scatter([x[0], x[-1]], [y[0], y[-1]], s=45, facecolor="white", edgecolor=col, lw=2, zorder=4)
    last = pts[-1]
    top = max([p["p"] for p in pts] + [p["ref"] or 0 for p in pts])
    seen = [p for p in pts if p["ok"]] or pts
    lo = min(seen, key=lambda p: p["p"])
    if lo["day"] != last["day"]:
        ax.scatter([lo["day"]], [lo["p"]], s=90, color=GREEN, zorder=5)
        span = (pts[-1]["day"] - pts[0]["day"]).days or 1
        edge = (lo["day"] - pts[0]["day"]).days / span
        ax.annotate(f"mínimo visto\n{eur(lo['p'])}", (lo["day"], lo["p"]), xytext=(0, -46), textcoords="offset points",
                    ha="left" if edge < 0.15 else "right" if edge > 0.85 else "center", color=GREEN, fontsize=12,
                    fontweight="bold")
    ax.scatter([last["day"]], [last["p"]], s=140, color=GREEN if last["ok"] else OOS, edgecolor="white", lw=2, zorder=6)
    # "hoy" only for today's fresh photo; an older last point says its own date
    cuando = "hoy" if last["day"].date() == datetime.now(ZoneInfo("Europe/Madrid")).date() else last["day"].strftime("%d/%m")
    ax.annotate(f"{cuando} {eur(last['p'])}" + ("" if last["ok"] else " · agotado"), (last["day"], last["p"]),
                xytext=(-8, 14), textcoords="offset points", ha="right", color=INK, fontsize=14, fontweight="bold",
                bbox={"boxstyle": "round,pad=0.2", "fc": "white", "ec": "none", "alpha": 0.85})
    if last["ref"]:
        ax.annotate(f"PVPR {eur(last['ref'])}", (last["day"], last["ref"]), xytext=(-8, 8), textcoords="offset points",
                    ha="right", color=MUTED, fontsize=12)
    _axis_eur(ax, top)
    span_days = (pts[-1]["day"] - pts[0]["day"]).days
    ax.xaxis.set_major_locator(AutoDateLocator(minticks=3, maxticks=6 if span_days > 5 else 8))
    ax.xaxis.set_major_formatter(DateFormatter("%d/%m"))
    ax.set_xlim(pts[0]["day"] - timedelta(hours=8), pts[-1]["day"] + timedelta(hours=8))
    pct = last["pct"] if last["pct"] is not None else (100 * (1 - last["p"] / last["ref"]) if last["ref"] else 0)
    ax.set_title(f"{period} · " + (f"HSN anuncia -{round(pct)} % sobre su PVPR" if last["ref"] and last["ref"] > last["p"]
                                   else "HSN no anuncia descuento"), loc="left", color=MUTED, fontsize=13)
    ax.legend(loc="upper left", frameon=False, ncol=3, fontsize=11)
    fig.suptitle(name if len(name) <= 48 else name[:47] + "…", x=0.06, ha="left", fontsize=17, fontweight="bold",
                 color=INK)
    fig.text(0.06, 0.015, "Una foto al día de hsnstore.com · bot no oficial", color=MUTED, fontsize=10)
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    return _png(fig)


def compras(name: str, buys: list[dict], today: float | None, ref: float | None, cuando: str = "hoy") -> bytes:
    """buys: dicts fecha ('YYYY-MM[-DD]'), cantidad, precio (euros, per unit after promos), ascending by date."""
    days = [datetime.strptime(b["fecha"][:7] + "-15", "%Y-%m-%d") if len(b["fecha"]) == 7
            else datetime.strptime(b["fecha"], "%Y-%m-%d") for b in buys]
    price = [b["precio"] for b in buys]
    fig = Figure(figsize=(10, 6), dpi=130)
    FigureCanvasAgg(fig)
    ax = fig.subplots()
    ax.plot(days, price, color=ORANGE, lw=1.5, alpha=0.5)
    ax.scatter(days, price, s=[60 + 25 * b["cantidad"] for b in buys], color=ORANGE, edgecolor="white", lw=1.5,
               zorder=5, label="Lo que pagaste (tamaño = unidades)")
    best, worst, last = price.index(min(price)), price.index(max(price)), len(price) - 1
    roles: dict[int, list[str]] = {}
    for i, text in ((best, "tu mejor compra"), (worst, "la más cara"), (last, "la última")):
        roles.setdefault(i, []).append(text)
    notes = []
    for i in sorted(roles):
        txt = " · ".join(roles[i]) + "\n" + eur(price[i]) + "\n" + days[i].strftime("%m/%Y")
        rel = (days[i] - days[0]).days / ((days[-1] - days[0]).days or 1)
        notes.append(ax.annotate(txt, (days[i], price[i]), xytext=(0, -62 if i == best else 26), textcoords="offset points",
                                 ha="left" if rel < 0.2 else "right" if rel > 0.8 else "center", fontsize=11,
                                 color=ORANGE if i == best else INK, fontweight="bold" if i == best else "normal"))
    top = max(price + [today or 0, ref or 0])
    hlines = []
    if today is not None:
        hlines.append(ax.axhline(today, color=GREEN, lw=2.5))
        ax.text(days[0], today, f" {cuando} {eur(today)}", va="bottom", color=GREEN, fontweight="bold", fontsize=12)
    if ref:
        hlines.append(ax.axhline(ref, color=GREY, lw=2, ls=(0, (6, 4))))
        ax.text(days[0], ref, f" PVPR {cuando} {eur(ref)}", va="bottom", color=MUTED, fontsize=12)
    _axis_eur(ax, top)
    ax.xaxis.set_major_locator(YearLocator())
    ax.xaxis.set_major_formatter(DateFormatter("%Y"))
    ax.set_xlim(days[0] - timedelta(days=45), days[-1] + timedelta(days=45))
    units = sum(b["cantidad"] for b in buys)
    ax.set_title(f"Tus {units} unidades en {len(buys)} {'compra' if len(buys) == 1 else 'compras'} · precio por unidad con promos",
                 loc="left", color=MUTED, fontsize=13)
    ax.legend(loc="lower right", frameon=False)
    fig.suptitle(name if len(name) <= 48 else name[:47] + "…", x=0.06, ha="left", fontsize=17, fontweight="bold",
                 color=INK)
    fig.text(0.06, 0.015, "Tus pedidos de HSN · solo lo ves tú", color=MUTED, fontsize=10)
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    # Labels must not overlap each other or the hoy/PVPR texts: flip a clashing one to the other side.
    renderer = fig.canvas.get_renderer()
    placed = [t.get_window_extent(renderer) for t in ax.texts if t not in notes] + \
             [h.get_window_extent(renderer) for h in hlines]
    for note in notes:
        for _ in range(2):
            box = note.get_window_extent(renderer)
            if any(box.overlaps(o) for o in placed):
                x, y = note.xyann
                note.xyann = (x, -62 if y > 0 else 26)
        placed.append(note.get_window_extent(renderer))
    return _png(fig)
