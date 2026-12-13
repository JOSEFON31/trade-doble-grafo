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


# ================================================================ cartera "narrativa" (papel), 2026-12-10
# Juan: "para mí un 42 % es bueno, aplícalo ya, que lo use en papel". En 36 grupos con graduada, la primera en
# graduarse fue la que más subió el 42 % de las veces (azar 28 %). Comprar justo al graduarse atrae rugs (la
# recién nacida perdió 20 de 20 así), por eso espera 15 min y exige que la moneda siga entera.
from dataclasses import dataclass  # noqa: E402

ESQUEMA = """
CREATE TABLE IF NOT EXISTS narr_clave (mint TEXT PRIMARY KEY, k1 TEXT, k2 TEXT, created_ts INTEGER);
CREATE INDEX IF NOT EXISTS narr_k1 ON narr_clave (k1);
CREATE INDEX IF NOT EXISTS narr_k2 ON narr_clave (k2);
CREATE TABLE IF NOT EXISTS narr_vistos (mint TEXT PRIMARY KEY, ts INTEGER, motivo TEXT);
CREATE TABLE IF NOT EXISTS narr_pos (
  id INTEGER PRIMARY KEY, mint TEXT UNIQUE, symbol TEXT, ts INTEGER, sol REAL, entrada REAL, grupo INTEGER,
  resto REAL DEFAULT 1, cobrado REAL DEFAULT 0, pico REAL, max_mult REAL DEFAULT 1, etapa TEXT DEFAULT 'inicial',
  estado TEXT DEFAULT 'abierta', ts_salida INTEGER, motivo TEXT);
CREATE TABLE IF NOT EXISTS narr_estado (k TEXT PRIMARY KEY, v REAL);
"""


@dataclass
class ReglasNarrativa:
    capital: float = 10.0
    apuesta: float = 1.0          # 2026-12-11 Juan: 1 SOL por compra
    min_grupo: int = 3            # la moneda + ≥ 2 copias del mismo nombre en 72 h
    espera_min: float = 15        # tras graduarse: los rugs vacían el pool a los 2–5 min
    ventana_h: float = 12         # las copias suelen salir horas después
    min_mc: float = 25_000
    fresco_s: float = 300         # solo decide con un precio de los últimos 5 min
    min_frac_grad: float = 0.5    # sigue valiendo ≥ 50 % de lo que valía al graduarse
    max_mc_dato: float = 5e7      # más que eso en una recién graduada es un dato roto (VIDA, AU79…)
    meta: float = 1.5             # 2026-12-11 Juan: al +50 % saca lo invertido + ganancia
    venta_meta: float = 0.8       # 80 % × 1,5 = 1,2: recupera el SOL invertido + 20 %; el 20 % queda de lotería
    stop: float = 0.6             # antes de la meta: sale si cae 40 %
    horas_sin_2x: float = 72
    loteria_trail_desde: float = 10.0
    loteria_dias: float = 30
    muerta: float = 0.02


class Narrativa:
    def __init__(self, db, costo=None, reglas: ReglasNarrativa | None = None):
        self.db, self.costo, self.r = db, costo, reglas or ReglasNarrativa()
        db.executescript(ESQUEMA)
        if not db.execute("SELECT 1 FROM narr_estado WHERE k='v2'").fetchone():
            # 2026-12-10: las 3 primeras compras usaron un precio de hasta 4 h (el de la graduación): se anulan
            db.execute("UPDATE narr_pos SET estado='anulada', motivo=COALESCE(motivo, '') || ' · anulada: precio viejo'")
            db.execute("DELETE FROM narr_vistos WHERE motivo IN ('entra', 'cayó (¿rug?)', 'cayó tras graduarse')")
            db.execute("INSERT OR REPLACE INTO narr_estado VALUES ('caja', ?)", (self.r.capital,))
            db.execute("INSERT INTO narr_estado VALUES ('v2', 1)")
            db.commit()
        if not db.execute("SELECT 1 FROM narr_estado WHERE k='v3'").fetchone():
            # 2026-12-13: una sola lectura rota (BEAT a $39 cuando valía ~1,4 M) cerró la lotería en 0.
            # Se reabren las loterías "perdidas" cuya moneda sigue viva; la del precio actual decide desde aquí.
            try:
                db.execute("UPDATE narr_pos SET estado='abierta', resto=1-?, ts_salida=NULL, motivo=NULL "
                           "WHERE estado='cerrada' AND motivo='lotería perdida' AND mint IN "
                           "(SELECT n.mint FROM narr_pos n JOIN pf_coins p ON p.mint=n.mint "
                           " WHERE p.mc > ? * n.entrada)", (self.r.venta_meta, self.r.muerta * 5))
            except sqlite3.OperationalError:
                pass  # sin pf_coins (pruebas aisladas)
            db.execute("INSERT INTO narr_estado VALUES ('v3', 1)")
            db.commit()

    def caja(self) -> float:
        r = self.db.execute("SELECT v FROM narr_estado WHERE k='caja'").fetchone()
        if r is None:
            self.db.execute("INSERT INTO narr_estado VALUES ('caja', ?)", (self.r.capital,))
            return self.r.capital
        return r[0]

    def _claves(self, limite: int = 3000) -> None:
        filas = self.db.execute("SELECT mint, symbol, name, created_ts FROM pf_coins WHERE mint NOT IN "
                                "(SELECT mint FROM narr_clave) AND created_ts>0 LIMIT ?", (limite,)).fetchall()
        self.db.executemany("INSERT OR IGNORE INTO narr_clave VALUES (?,?,?,?)",
                            [(m, clave(s), clave(n), ct) for m, s, n, ct in filas])

    def grupo(self, mint: str) -> list[tuple]:
        """Monedas con el mismo nombre normalizado (por ticker o por nombre) lanzadas en ±72 h."""
        f = self.db.execute("SELECT k1, k2, created_ts FROM narr_clave WHERE mint=?", (mint,)).fetchone()
        if not f:
            return []
        ks = [k for k in {f[0], f[1]} if k and len(k) >= 3]
        if not ks:
            return []
        q = ",".join("?" * len(ks))
        return self.db.execute(
            f"SELECT c.mint, c.created_ts, (SELECT MIN(ts) FROM pf_fotos WHERE mint=c.mint AND complete=1) "
            f"FROM narr_clave c WHERE (c.k1 IN ({q}) OR c.k2 IN ({q})) AND ABS(c.created_ts-?)<=?",
            (*ks, *ks, f[2], VENTANA_S)).fetchall()

    def ciclo(self, ahora: int, sol: float) -> int:
        r = self.r
        self.caja()
        self._claves()
        cands = self.db.execute(
            "SELECT p.mint, p.symbol, p.mc, p.max_mc, g.grad, p.mc_ts FROM pf_coins p JOIN "
            "(SELECT mint, MIN(ts) AS grad FROM pf_fotos WHERE complete=1 GROUP BY mint) g ON g.mint=p.mint "
            "WHERE p.mint NOT IN (SELECT mint FROM narr_vistos) AND g.grad BETWEEN ? AND ?",
            (ahora - r.ventana_h * 3600, ahora - r.espera_min * 60)).fetchall()
        n = 0
        for mint, sym, mc, max_mc, grad, mc_ts in cands:
            if ahora - (mc_ts or 0) > r.fresco_s:
                continue  # precio viejo: el radar lo refresca antes del próximo ciclo (por_refrescar)
            motivo = self._evaluar(mint, mc, max_mc, grad)
            if motivo == "espera":
                continue  # aún sin copias: puede que salgan más tarde
            self.db.execute("INSERT OR REPLACE INTO narr_vistos VALUES (?,?,?)", (mint, ahora, motivo))
            if motivo == "entra" and self.caja() >= r.apuesta - 1e-9:
                c = self.costo("graduada", r.apuesta * sol, mc, sol) / 2 if self.costo else 0.0
                self.db.execute("INSERT OR IGNORE INTO narr_pos (mint, symbol, ts, sol, entrada, grupo, pico) "
                                "VALUES (?,?,?,?,?,?,?)", (mint, sym, ahora, r.apuesta, mc * (1 + c),
                                                            len(self.grupo(mint)), mc))
                self.db.execute("UPDATE narr_estado SET v=v-? WHERE k='caja'", (r.apuesta,))
                n += 1
        # las que vencieron la ventana sin copias quedan vistas
        self.db.execute("INSERT OR IGNORE INTO narr_vistos SELECT mint, ?, 'sin copias' FROM "
                        "(SELECT mint, MIN(ts) AS grad FROM pf_fotos WHERE complete=1 GROUP BY mint) "
                        "WHERE grad < ?", (ahora, ahora - r.ventana_h * 3600))
        return n

    def por_refrescar(self, ahora: int, limite: int = 60) -> list[str]:
        """Candidatas (graduadas en la ventana, aún sin decidir) cuyo precio tiene más de 5 min."""
        r = self.r
        return [x[0] for x in self.db.execute(
            "SELECT p.mint FROM pf_coins p JOIN "
            "(SELECT mint, MIN(ts) AS grad FROM pf_fotos WHERE complete=1 GROUP BY mint) g ON g.mint=p.mint "
            "WHERE p.mint NOT IN (SELECT mint FROM narr_vistos) AND g.grad BETWEEN ? AND ? AND COALESCE(p.mc_ts, 0)<? "
            "ORDER BY g.grad DESC LIMIT ?",
            (ahora - r.ventana_h * 3600, ahora - r.espera_min * 60, ahora - r.fresco_s + 60, limite))]

    def _evaluar(self, mint, mc, max_mc, grad) -> str:
        r = self.r
        if not mint.endswith("pump"):
            return "no es pump.fun"  # la idea de Juan es solo para pump.fun (GAIA era de Meteora)
        if (max_mc or 0) > r.max_mc_dato:
            return "dato roto"
        g = self.grupo(mint)
        otras = [x for x in g if x[0] != mint and x[2] is not None and x[2] < grad]
        if otras:
            return "no fue la primera graduada"
        if not mc or mc < r.min_mc:
            return "cayó (¿rug?)"
        f = self.db.execute("SELECT mc FROM pf_fotos WHERE mint=? AND ts>=? ORDER BY ts LIMIT 1",
                            (mint, grad)).fetchone()
        if f and f[0] and mc < r.min_frac_grad * f[0]:
            return "cayó tras graduarse"
        if len(g) < r.min_grupo:
            return "espera"
        return "entra"

    def actualizar(self, c, ahora, sol_usd):
        e = self.r
        for pid, ts, sol, entrada, resto, cobrado, pico, mx, etapa in self.db.execute(
                "SELECT id, ts, sol, entrada, resto, cobrado, pico, max_mult, etapa FROM narr_pos "
                "WHERE estado='abierta' AND mint=?", (c["mint"],)).fetchall():
            if self._lectura_rota(pid, c["mc"]):
                continue  # caída >95 % en una sola lectura: se espera la siguiente para confirmarla
            m = c["mc"] / entrada
            pico, mx = max(pico, c["mc"]), max(mx, m)
            neto = 1 - (self.costo("graduada", sol * resto * m * sol_usd, c["mc"], sol_usd) / 2 if self.costo else 0)
            vende, motivo = 0.0, None
            if etapa == "inicial":
                if m >= e.meta:
                    vende, etapa = e.venta_meta, "loteria"
                elif m <= e.stop:
                    vende, motivo = resto, "stop"
                elif ahora - ts >= e.horas_sin_2x * 3600:
                    vende, motivo = resto, f"sin llegar a x{e.meta:g} en {e.horas_sin_2x:.0f} h"
            else:
                if m <= e.muerta:
                    vende, motivo, neto = resto, "lotería perdida", 0.0
                elif mx >= e.loteria_trail_desde and c["mc"] <= pico * 0.5:
                    vende, motivo = resto, f"lotería cobrada (pico x{mx:.0f})"
                elif ahora - ts >= e.loteria_dias * 86400:
                    vende, motivo = resto, "lotería vencida (30 días)"
            if vende:
                cobro = sol * vende * m * neto
                cobrado += cobro
                resto -= vende
                self.db.execute("UPDATE narr_estado SET v=v+? WHERE k='caja'", (cobro,))
            if motivo or resto <= 1e-9:
                self.db.execute("UPDATE narr_pos SET resto=0, cobrado=?, pico=?, max_mult=?, etapa=?, estado='cerrada', "
                                "ts_salida=?, motivo=? WHERE id=?", (cobrado, pico, mx, etapa, ahora, motivo, pid))
            else:
                self.db.execute("UPDATE narr_pos SET resto=?, cobrado=?, pico=?, max_mult=?, etapa=? WHERE id=?",
                                (resto, cobrado, pico, mx, etapa, pid))

    def _lectura_rota(self, pid: int, mc: float) -> bool:
        """True si mc cae >95 % frente a la lectura anterior y aún no se confirmó con una segunda lectura."""
        ku, ks = f"ult:{pid}", f"sosp:{pid}"
        ult = self.db.execute("SELECT v FROM narr_estado WHERE k=?", (ku,)).fetchone()
        sosp = self.db.execute("SELECT v FROM narr_estado WHERE k=?", (ks,)).fetchone()
        if ult and ult[0] and (mc or 0) < 0.05 * ult[0] and not sosp:
            self.db.execute("INSERT OR REPLACE INTO narr_estado VALUES (?, ?)", (ks, mc or 0))
            return True
        self.db.execute("DELETE FROM narr_estado WHERE k=?", (ks,))
        self.db.execute("INSERT OR REPLACE INTO narr_estado VALUES (?, ?)", (ku, mc or 0))
        return False

    def abiertas(self) -> list[str]:
        return [x[0] for x in self.db.execute("SELECT mint FROM narr_pos WHERE estado='abierta'")]

    def estado_json(self) -> dict:
        caja = self.caja()
        ab, valor = [], 0.0
        for sym, ts, sol, entrada, resto, cobrado, mx, etapa, mc, grupo in self.db.execute(
                "SELECT n.symbol, n.ts, n.sol, n.entrada, n.resto, n.cobrado, n.max_mult, n.etapa, p.mc, n.grupo "
                "FROM narr_pos n LEFT JOIN pf_coins p ON p.mint=n.mint WHERE n.estado='abierta' ORDER BY n.ts DESC"):
            v = sol * resto * ((mc or entrada) / entrada)
            valor += v
            ab.append({"symbol": sym, "ts": ts, "valor": v, "cobrado": cobrado, "max_mult": mx, "etapa": etapa,
                       "grupo": grupo})
        k = self.db.execute("SELECT COUNT(*), SUM(cobrado>sol), SUM(cobrado), SUM(sol) FROM narr_pos "
                            "WHERE estado='cerrada'").fetchone()
        ult = [dict(zip(("symbol", "ts_salida", "sol", "cobrado", "max_mult", "motivo", "grupo"), x))
               for x in self.db.execute("SELECT symbol, ts_salida, sol, cobrado, max_mult, motivo, grupo FROM narr_pos "
                                        "WHERE estado='cerrada' ORDER BY ts_salida DESC LIMIT 20")]
        motivos = dict(self.db.execute("SELECT motivo, COUNT(*) FROM narr_vistos GROUP BY motivo").fetchall())
        r = self.r
        return {"capital_ini": r.capital, "caja": caja, "valor_abiertas": valor, "total": caja + valor,
                "abiertas": ab, "cerradas": k[0] or 0, "ganadoras": k[1] or 0, "ultimas": ult, "evaluadas": motivos,
                "reglas": f"primera graduada de un grupo de ≥{r.min_grupo} monedas con el mismo nombre (72 h); "
                          f"entra {r.espera_min:.0f} min–{r.ventana_h:.0f} h tras graduarse si vale ≥{r.min_mc / 1000:.0f}k "
                          f"y ≥{r.min_frac_grad:.0%} de lo que valía al graduarse; {r.apuesta:g} SOL por compra; "
                          f"en x{r.meta:g} vende {r.venta_meta:.0%} (recupera lo invertido + "
                          f"{r.meta * r.venta_meta - 1:.0%}), {1 - r.venta_meta:.0%} lotería; "
                          f"stop −{1 - r.stop:.0%}, {r.horas_sin_2x:.0f} h"}
