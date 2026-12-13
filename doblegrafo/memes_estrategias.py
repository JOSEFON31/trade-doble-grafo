"""Torneo de estrategias de memecoins y probabilidad de x100 (solo simulación).

Cada estrategia = (cuándo entrar) × (cómo salir) × (cuánto apostar):

Entradas: rebote tras caída, momentum, contagio de narrativa, pico de Reddit del token,
pico de Reddit de la narrativa, Wikipedia, tokens recién nacidos y el grafo combinado.
Salidas: fija (TP/SL/horas), escalonada (vende 1/3 en x2, 1/3 en x4 y el resto con
trailing) y trailing puro.
Tamaño: fracción fija del capital (10 %, 25 %, 50 %), todo dentro (100 %, una posición)
y Kelly fraccional estimado SOLO con las operaciones de entrenamiento.

Para cada combinación: las salidas se eligen en entrenamiento; se mide fuera de muestra;
se compara con entradas al azar en los mismos tokens (mismas salidas, mismo número de
operaciones); y con las operaciones fuera de muestra se hace un Monte Carlo a 1 año para
estimar P(x100), P(x10) y P(perder ≥ 90 %), con y sin una tasa de rug por operación (los
datos solo traen tokens que sobrevivieron, así que sin rugs el Monte Carlo es optimista).
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from statistics import fmean

from .memes import (Costos, Grafo, H, Mercado, Umbrales, filtro_antirug)

# ================================================================ salidas
@dataclass(frozen=True)
class Salida:
    modo: str = "fija"        # fija | escalonada | trailing
    tp: float = 1.0           # fija: toma de ganancia
    sl: float = 0.3           # stop inicial
    horas: int = 72           # salida por tiempo
    trail: float = 0.35       # trailing desde el máximo (escalonada / trailing)

    def tag(self) -> str:
        if self.modo == "fija":
            return f"fija tp{self.tp:g} sl{self.sl:g} {self.horas}h"
        return f"{self.modo} sl{self.sl:g} trail{self.trail:g} {self.horas}h"


SALIDAS = ([Salida("fija", tp, sl, h) for tp in (0.5, 1.0, 3.0) for sl in (0.2, 0.35) for h in (24, 72, 168)] +
           [Salida("escalonada", 0, sl, h, tr) for sl in (0.25, 0.4) for h in (72, 168) for tr in (0.3, 0.5)] +
           [Salida("trailing", 0, sl, h, tr) for sl in (0.25, 0.4) for h in (72, 168) for tr in (0.3, 0.5)])
TRAMOS = ((2.0, 1 / 3), (4.0, 1 / 3))  # escalonada: múltiplo de entrada y fracción que se vende


def trade(tk, k_dec: int, usd: float, s: Salida, c: Costos) -> tuple[float, int] | None:
    """Compra a la apertura siguiente; devuelve (retorno neto sobre `usd`, índice de salida)."""
    k = k_dec + 1
    if k >= len(tk.close) or usd <= 0:
        return None
    imp = c.impacto(tk, k, usd)
    if imp > c.max_impacto:
        return None
    e = tk.open[k] * (1 + c.slip_extra) * (1 + imp)
    fin = min(len(tk.close) - 1, k + s.horas)
    resto, cobrado, txs = 1.0, 0.0, 2  # fracción viva, múltiplo cobrado, transacciones
    pico = e
    stop = e * (1 - s.sl)
    tramos = list(TRAMOS) if s.modo == "escalonada" else []
    ks = fin
    for j in range(k, fin + 1):
        o = tk.open[j] if j > k else e
        if tk.low[j] <= stop:
            cobrado += resto * min(o, stop) / e
            resto, ks = 0.0, j
            break
        if s.modo == "fija" and tk.high[j] >= e * (1 + s.tp):
            cobrado += resto * max(o, e * (1 + s.tp)) / e
            resto, ks = 0.0, j
            break
        while tramos and tk.high[j] >= e * tramos[0][0]:
            mult, frac = tramos.pop(0)
            vende = min(frac, resto)
            cobrado += vende * max(o, e * mult) / e
            resto -= vende
            txs += 1
        pico = max(pico, tk.high[j])
        if s.modo in ("escalonada", "trailing"):
            stop = max(stop, pico * (1 - s.trail))
    if resto > 0:
        cobrado += resto * tk.close[fin] / e
    imp_out = c.impacto(tk, ks, usd * cobrado)
    neto = usd * cobrado * (1 - c.slip_extra) * (1 - min(imp_out, 0.9)) * (1 - c.fee_dex) ** 2
    neto -= txs * c.fee_fijo_usd
    return neto / usd - 1, ks


# ================================================================ entradas
def _ret(c, k, h):
    return c[k] / c[k - h] - 1 if k - h >= 0 and c[k - h] > 0 else 0.0


ENTRADAS = ("rebote", "momentum", "contagio", "reddit", "reddit_narrativa", "wiki", "nuevos", "grafo", "azar")


def candidatos(g: Grafo, t0: int, t1: int, u: Umbrales, cada: int = 1) -> dict[str, list]:
    """Para cada entrada, lista de (t, i) con enfriamiento de 24 h por token."""
    m = g.m
    out = {e: [] for e in ENTRADAS}
    ultimo = {e: {} for e in ENTRADAS}

    def add(e, t, i):
        if t - ultimo[e].get(i, -10 ** 9) >= 24:
            out[e].append((t, i))
            ultimo[e][i] = t

    for i, tk in enumerate(m.tokens):
        nace = tk.t0 if tk.t0 > 48 else None  # nació dentro del periodo (no es un pool viejo reindexado)
        for t in range(max(t0, tk.t0 + 1), min(t1, tk.t0 + len(tk.close) - 1), cada):
            k = t - tk.t0
            if nace is not None and 2 <= k <= 24 and _ret(tk.close, k, k) > 0.5 and \
                    sum(tk.vol[max(0, k - 2):k + 1]) > 0:
                add("nuevos", t, i)
            if k < 72:
                continue
            if t % 6 == 0:
                add("azar", t, i)
            s = g.disparos(i, t, u)
            if not s:
                continue
            for e in ("momentum", "contagio", "reddit", "reddit_narrativa", "wiki"):
                if e in s:
                    add(e, t, i)
            if "caida" in s:
                add("rebote", t, i)
            if g.puntaje(i, s) > 0:
                add("grafo", t, i)
    for e in out:
        out[e].sort()
    return out


# ================================================================ cartera con tamaño
def cartera(g: Grafo, ev: list, s: Salida, c: Costos, capital: float, frac: float, max_pos: int,
            elegir=None) -> dict:
    caja, abiertas, rets = capital, [], []
    pico, caida = capital, 0.0
    for t, i in ev:
        for p in [p for p in abiertas if p[0] <= t]:
            caja += p[1] * (1 + p[2])
            abiertas.remove(p)
        eq = caja + sum(p[1] for p in abiertas)
        pico, caida = max(pico, eq), max(caida, 1 - eq / pico if pico else 0)
        if len(abiertas) >= max_pos or (elegir and not elegir()):
            continue
        usd = min(frac * eq, caja)
        if usd < 10 * c.fee_fijo_usd:
            continue
        tk = g.m.tokens[i]
        r = trade(tk, t - tk.t0, usd, s, c)
        if r is None:
            continue
        caja -= usd
        abiertas.append((tk.t0 + r[1], usd, r[0]))
        rets.append(r[0])
    for p in abiertas:
        caja += p[1] * (1 + p[2])
    pico = max(pico, caja)
    caida = max(caida, 1 - caja / pico)
    return {"mult": caja / capital, "caida": caida, "n": len(rets), "rets": rets}


def kelly(rets: list[float]) -> float:
    """Fracción de Kelly para apuestas con retorno r (pérdida acotada): maximiza E[log(1+f r)]."""
    if not rets or fmean(rets) <= 0:
        return 0.0
    mejor, fm = -1e18, 0.0
    for f in [x / 100 for x in range(1, 101)]:
        v = sum(math.log(max(1 + f * r, 1e-9)) for r in rets)
        if v > mejor:
            mejor, fm = v, f
    return fm


def montecarlo(rets: list[float], ops_año: float, frac: float, p_rug: float = 0.0, reps: int = 4000,
               semilla: int = 1) -> dict:
    """Compone operaciones sorteadas (con reemplazo) de las fuera de muestra durante 1 año."""
    if not rets or ops_año <= 0:
        return {"p_x100": 0.0, "p_x10": 0.0, "p_ruina90": 0.0, "mediana": 1.0}
    rng = random.Random(semilla)
    n = max(1, int(round(ops_año)))
    finales = []
    for _ in range(reps):
        eq = 1.0
        for _ in range(n):
            r = -1.0 if rng.random() < p_rug else rng.choice(rets)
            eq *= max(1 + frac * r, 0.0)
            if eq < 1e-4:
                break
        finales.append(eq)
    finales.sort()
    return {"p_x100": sum(f >= 100 for f in finales) / reps, "p_x10": sum(f >= 10 for f in finales) / reps,
            "p_ruina90": sum(f <= 0.1 for f in finales) / reps, "mediana": finales[reps // 2]}


# ================================================================ torneo
TAMAÑOS = (("10 %", 0.10, 5), ("25 %", 0.25, 4), ("50 %", 0.50, 2), ("todo dentro", 1.0, 1), ("kelly/2", None, 4))


def torneo(m: Mercado, frac_entreno: float = 0.6, capital: float = 150.0, cost: Costos | None = None,
           u: Umbrales | None = None, max_top10: float = 50.0, p_rug: float = 0.05, azar_reps: int = 100,
           min_liq_hoy: float = 30_000, log=print) -> dict:
    cost = cost or Costos()
    u = u or Umbrales()
    keep = [tk for tk in m.tokens if filtro_antirug(tk, max_top10=max_top10, min_liq_hoy=min_liq_hoy)[0]]
    m = Mercado(m.ts0, m.n, keep, m.gdelt, m.wiki, m.reddit_narr)
    corte = int(m.n * frac_entreno)
    g = Grafo(m)
    g.aprender_comovimiento(corte)
    # crédito del grafo combinado: solo entrenamiento (como en memes.experimento)
    from .memes import Salidas
    horizonte = max(s.horas for s in SALIDAS) + 1  # purga: el entrenamiento no ve velas de la prueba
    g.aprender_credito(g.eventos(0, corte - 73, u), Salidas(1.0, 0.3, 72), cost)
    log(f"{len(m.tokens)} tokens; corte {time.strftime('%Y-%m-%d', time.gmtime(m.hora(corte)))}")
    cand_tr = candidatos(g, 0, corte - horizonte, u)
    cand_te = candidatos(g, corte, m.n, u)
    dias_te = (m.n - corte) / 24
    filas = []
    rng = random.Random(11)
    for e in ENTRADAS:
        if e == "azar":
            continue
        ev_tr, ev_te = cand_tr[e], cand_te[e]
        if len(ev_tr) < 5 or len(ev_te) < 3:
            filas.append({"entrada": e, "nota": f"pocas señales (entreno {len(ev_tr)}, prueba {len(ev_te)})"})
            continue
        # salida elegida en entrenamiento con tamaño 25 %
        mejor = max(SALIDAS, key=lambda s: math.log(max(cartera(g, ev_tr, s, cost, capital, 0.25, 4)["mult"], 1e-6)))
        tr = cartera(g, ev_tr, mejor, cost, capital, 0.25, 4)
        kf = kelly(tr["rets"]) / 2
        for nombre, frac, mp in TAMAÑOS:
            f = kf if frac is None else frac
            if f <= 0:
                filas.append({"entrada": e, "salida": mejor.tag(), "tamaño": nombre,
                              "nota": "Kelly = 0: en entrenamiento no tiene ventaja"})
                continue
            r_tr = cartera(g, ev_tr, mejor, cost, capital, f, mp)
            r_te = cartera(g, ev_te, mejor, cost, capital, f, mp)
            p = r_te["n"] / max(1, len(cand_te["azar"]))
            azar = sorted(cartera(g, cand_te["azar"], mejor, cost, capital, f, mp,
                                  elegir=lambda: rng.random() < p)["mult"] for _ in range(azar_reps))
            pct = sum(a < r_te["mult"] for a in azar) / len(azar)
            ops_año = r_te["n"] / dias_te * 365
            mc0 = montecarlo(r_te["rets"], ops_año, f if mp == 1 else f, 0.0)
            mcr = montecarlo(r_te["rets"], ops_año, f, p_rug)
            filas.append({"entrada": e, "salida": mejor.tag(), "tamaño": nombre if frac else f"kelly/2={f:.2f}",
                          "x_entreno": round(r_tr["mult"], 2), "x_prueba": round(r_te["mult"], 2),
                          "caida_prueba": round(r_te["caida"], 3), "ops_prueba": r_te["n"],
                          "azar_mediana": round(azar[len(azar) // 2], 2), "percentil_vs_azar": round(pct, 2),
                          "ret_medio_trade_prueba": round(fmean(r_te["rets"]), 4) if r_te["rets"] else None,
                          "mc_sin_rug": {k: round(v, 3) for k, v in mc0.items()},
                          "mc_con_rug": {k: round(v, 3) for k, v in mcr.items()}})
        log(f"  {e}: salida {mejor.tag()}, prueba {len(ev_te)} señales")
    # azar puro como estrategia de referencia (sin señal), 25 %
    ref = sorted(cartera(g, cand_te["azar"], Salida("fija", 1.0, 0.3, 72), cost, capital, 0.25, 4,
                         elegir=lambda: rng.random() < 0.1)["mult"] for _ in range(azar_reps))
    fecha = lambda t: time.strftime("%Y-%m-%d", time.gmtime(m.hora(t)))
    return {"periodo": {"inicio": fecha(0), "corte": fecha(corte), "fin": fecha(m.n - 1)},
            "tokens": len(m.tokens), "max_top10": max_top10, "capital_usd": capital, "p_rug": p_rug,
            "costos": asdict(cost), "azar_puro_25pct_mediana": round(ref[len(ref) // 2], 3), "filas": filas}


def informe(r: dict) -> str:
    L = [f"# Torneo de estrategias de memecoins ({r['periodo']['inicio']} → {r['periodo']['fin']}, "
         f"corte {r['periodo']['corte']})", "",
         f"{r['tokens']} tokens (top 10 holders ≤ {r['max_top10']} %), capital {r['capital_usd']} USD. "
         f"x = capital final / inicial. Monte Carlo a 1 año con las operaciones fuera de muestra; "
         f"'con rug' añade {r['p_rug']:.0%} de operaciones que pierden todo.", "",
         "| entrada | salida | tamaño | x entreno | x prueba | caída | ops | azar (med.) | pct vs azar | "
         "P(x100) | P(x10) | P(−90 %) | P(x100) con rug | P(−90 %) con rug |",
         "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for f in r["filas"]:
        if "nota" in f:
            L.append(f"| {f['entrada']} | {f.get('salida', '')} | {f.get('tamaño', '')} | {f['nota']} |"
                     + " |" * 10)
            continue
        a, b = f["mc_sin_rug"], f["mc_con_rug"]
        L.append(f"| {f['entrada']} | {f['salida']} | {f['tamaño']} | {f['x_entreno']} | {f['x_prueba']} | "
                 f"{f['caida_prueba']:.0%} | {f['ops_prueba']} | {f['azar_mediana']} | {f['percentil_vs_azar']} | "
                 f"{a['p_x100']:.1%} | {a['p_x10']:.1%} | {a['p_ruina90']:.1%} | {b['p_x100']:.1%} | "
                 f"{b['p_ruina90']:.1%} |")
    L += ["", f"Azar puro (sin señal, 25 %): mediana x{r['azar_puro_25pct_mediana']}."]
    return "\n".join(L) + "\n"


def main(argv=None) -> int:
    from .memes import cargar_mercado
    from .memes_datos import data_dir
    ap = argparse.ArgumentParser(prog="trader-memes-torneo")
    ap.add_argument("--capital", type=float, default=150.0, help="USD (≈ 1 SOL)")
    ap.add_argument("--fee-fijo", type=float, default=0.10)
    ap.add_argument("--max-top10", type=float, default=50.0)
    ap.add_argument("--p-rug", type=float, default=0.05)
    ap.add_argument("--recolectados", action="store_true")
    ap.add_argument("--salida", default="")
    a = ap.parse_args(argv)
    carpeta = data_dir()
    r = torneo(cargar_mercado(carpeta, a.recolectados), capital=a.capital,
               cost=Costos(fee_fijo_usd=a.fee_fijo), max_top10=a.max_top10, p_rug=a.p_rug,
               min_liq_hoy=0 if a.recolectados else 30_000)
    out = Path(a.salida) if a.salida else carpeta / "torneo_memes.json"
    out.write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
    txt = informe(r)
    out.with_suffix(".md").write_text(txt, encoding="utf-8")
    print(txt)
    return 0


if __name__ == "__main__":
    sys.exit(main())
