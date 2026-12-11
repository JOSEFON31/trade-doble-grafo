"""Grafo de narrativas de pump.fun (idea de Juan, 2026-12-10).

"Cuando una moneda va a pegar, salen muchas monedas con el mismo nombre, la misma narrativa, el mismo meme; por lo
general la primera, o la primera que se gradúa, es la que pega."

Agrupa las monedas que vio el radar por nombre/ticker parecido (nodos = monedas, aristas = mismo nombre
normalizado o mismo ticker; los grupos son las componentes conexas) y mide, solo con datos ya guardados:
  1. ¿la que más subió del grupo es la primera que se lanzó? ¿la primera que se graduó? (contra el azar: 1/tamaño);
  2. ¿pegan más las monedas que tienen copias que las que no?;
  3. la señal operable: comprar la original en el momento en que aparece su 3.ª copia, ¿cuánto rinde después?

Uso: python -m doblegrafo.memes_narrativa [ruta/a/radar.db]
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

VENTANA_S = 72 * 3600          # copias: lanzadas dentro de 3 días de la primera
PEGO_MC = 1_000_000            # "pegó": llegó a 1 M de market cap
RELLENO = {"the", "coin", "token", "official", "real", "og", "sol", "solana", "pump", "fun", "on", "of", "a"}


def clave(texto: str | None) -> str:
    """Nombre normalizado: sin acentos, emojis, $, espacios ni palabras de relleno ("The Real PEPE coin" → "pepe")."""
    if not texto:
        return ""
    t = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()
    palabras = [w for w in re.split(r"[^a-z0-9]+", t) if w and w not in RELLENO]
    return "".join(palabras)[:24]


class _UF:
    def __init__(self):
        self.p = {}

    def raiz(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def unir(self, a, b):
        self.p[self.raiz(a)] = self.raiz(b)


def grupos(monedas: list[dict]) -> list[list[dict]]:
    """Componentes conexas del grafo moneda–nombre. Claves de < 3 letras no unen (demasiado genéricas)."""
    uf = _UF()
    por_clave: dict[str, str] = {}
    for m in monedas:
        uf.raiz(m["mint"])
        for k in {clave(m.get("symbol")), clave(m.get("name"))}:
            if len(k) >= 3:
                if k in por_clave:
                    uf.unir(m["mint"], por_clave[k])
                else:
                    por_clave[k] = m["mint"]
    out = defaultdict(list)
    for m in monedas:
        out[uf.raiz(m["mint"])].append(m)
    res = []
    for g in out.values():
        g.sort(key=lambda m: m["created_ts"])
        t0 = g[0]["created_ts"]
        res.append([m for m in g if m["created_ts"] - t0 <= VENTANA_S])
    return res


def cargar(db: sqlite3.Connection) -> list[dict]:
    grad = dict(db.execute("SELECT mint, MIN(ts) FROM pf_fotos WHERE complete=1 GROUP BY mint").fetchall())
    out = []
    for mint, sym, name, ct, mx, comp in db.execute(
            "SELECT mint, symbol, name, created_ts, max_mc, complete FROM pf_coins "
            "WHERE created_ts>0 AND mint LIKE '%pump'"):
        out.append({"mint": mint, "symbol": sym, "name": name, "created_ts": ct, "max_mc": mx or 0.0,
                    "grad_ts": grad.get(mint) or (None if not comp else None)})
    return out


def mc_en(db, mint: str, ts: int) -> float | None:
    r = db.execute("SELECT mc FROM pf_fotos WHERE mint=? AND ts<=? ORDER BY ts DESC LIMIT 1", (mint, ts)).fetchone()
    return r[0] if r else None


def max_desde(db, mint: str, ts: int) -> float | None:
    r = db.execute("SELECT MAX(mc) FROM pf_fotos WHERE mint=? AND ts>=?", (mint, ts)).fetchone()
    return r[0] if r and r[0] else None


def analizar(db: sqlite3.Connection, ejemplos: int = 15) -> dict:
    monedas = cargar(db)
    gs = grupos(monedas)
    con_copias = [g for g in gs if len(g) >= 3]
    solas = [g[0] for g in gs if len(g) == 1]
    res = {"monedas": len(monedas), "grupos_3_o_mas": len(con_copias), "solas": len(solas)}

    # 1) ¿quién gana dentro del grupo?
    prim_lanz = prim_grad = con_grad = 0
    azar = 0.0
    for g in con_copias:
        top = max(g, key=lambda m: m["max_mc"])
        azar += 1 / len(g)
        prim_lanz += top is g[0]
        graduadas = [m for m in g if m["grad_ts"]]
        if graduadas:
            con_grad += 1
            prim_grad += top is min(graduadas, key=lambda m: m["grad_ts"])
    n = max(len(con_copias), 1)
    res["gana_la_primera_lanzada"] = round(prim_lanz / n, 3)
    res["gana_la_primera_graduada"] = round(prim_grad / max(con_grad, 1), 3)
    res["grupos_con_graduada"] = con_grad
    res["azar_esperado"] = round(azar / n, 3)

    # 2) ¿pegan más las que tienen copias?
    def tasa(ms):
        return round(sum(m["max_mc"] >= PEGO_MC for m in ms) / max(len(ms), 1), 4)
    res["pego_sola"] = tasa(solas)
    res["pego_original_con_copias"] = tasa([g[0] for g in con_copias])
    res["pego_copias"] = tasa([m for g in con_copias for m in g[1:]])

    # 3) señal operable: comprar la original cuando nace la 3.ª copia
    mults = []
    for g in con_copias:
        t3 = g[2]["created_ts"]
        mc = mc_en(db, g[0]["mint"], t3)
        mx = max_desde(db, g[0]["mint"], t3)
        if mc and mx:
            mults.append(mx / mc)
    mults.sort()
    res["senal_original_al_3a_copia"] = {
        "n": len(mults), "mediana_max_mult": round(mults[len(mults) // 2], 2) if mults else None,
        "x2_o_mas": round(sum(x >= 2 for x in mults) / max(len(mults), 1), 3),
        "x5_o_mas": round(sum(x >= 5 for x in mults) / max(len(mults), 1), 3)}

    con_copias.sort(key=lambda g: -max(m["max_mc"] for m in g))
    res["ejemplos"] = [{"nombre": clave(g[0]["symbol"]) or g[0]["symbol"], "copias": len(g),
                        "orden": [(m["symbol"], round(m["max_mc"])) for m in g[:6]]} for g in con_copias[:ejemplos]]
    return res


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    ruta = Path(argv[0]) if argv else None
    if ruta is None:
        from .memes_datos import data_dir
        ruta = data_dir() / "vivo" / "radar.db"
    db = sqlite3.connect(f"file:{ruta}?mode=ro", uri=True)
    print(json.dumps(analizar(db), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
