"""Cartera simulada "rápida" (solo papel), pedida por Juan el 2026-12-08:

    "Que entre y salga rápido en monedas solo nuevas de pump.fun, pero que entre dependiendo del volumen
    de transacción y no tan arriba antes de la graduación."

Cómo funciona:

1. **Vigía**: el radar ya pide `new_pools` a GeckoTerminal cada ~3 min. De ahí se anotan los pools de la
   curva de pump.fun (mint terminado en "pump", par contra SOL) recién creados.
2. **Cada ciclo (~90 s)** se pide UNA vez `pools/multi` con hasta 30 pools (primero los que tenemos
   comprados, luego los vigilados más activos). Trae el market cap y lo operado en los últimos 5 min.
3. **Entrada** (0,5 SOL de una cartera de 10 SOL, una vez por moneda) si la moneda:
   - tiene ≤ 60 min de vida y sigue en la curva;
   - vale entre 3k y 25k USD de market cap, es decir, temprano en la curva;
   - movió ≥ 800 USD y ≥ 15 % de su market cap en 5 min, con ≥ 20 compras de ≥ 8 compradores distintos
     y más compras que ventas (≥ 1,3×), y su precio no viene bajando desde la última mirada.
4. **Salida rápida**: vende todo a +40 %, a −20 % o a los 20 minutos, lo que llegue primero.

Límite honesto: se mira cada ~90 s con datos públicos. Los bots de pump.fun operan en milisegundos, así
que entradas y salidas llegan tarde; los costos (1,25 % de comisión de la curva, deslizamiento) se cobran.
"""
from __future__ import annotations

import calendar
import json
import time
from dataclasses import dataclass

GT = "https://api.geckoterminal.com/api/v2"

SCHEMA = """
CREATE TABLE IF NOT EXISTS rapida_vigia (
    pool TEXT PRIMARY KEY, mint TEXT, symbol TEXT, creado_ts INTEGER, visto_ts INTEGER, ult_ts INTEGER,
    mc REAL, v5 REAL, b5 INTEGER, s5 INTEGER, u5 INTEGER
);
CREATE TABLE IF NOT EXISTS rapida_pos (
    id INTEGER PRIMARY KEY, mint TEXT UNIQUE, pool TEXT, symbol TEXT, ts INTEGER, sol REAL, entrada REAL,
    mc_in REAL, pico REAL, ficha TEXT, estado TEXT DEFAULT 'abierta', ts_salida INTEGER, mult REAL,
    cobrado REAL DEFAULT 0, motivo TEXT
);
CREATE TABLE IF NOT EXISTS rapida_estado (k TEXT PRIMARY KEY, v REAL);
"""


@dataclass
class ReglasRapida:
    capital: float = 10.0
    apuesta: float = 0.5
    min_mc: float = 3000.0        # USD: entra temprano en la curva (2026-12-09, Juan: rango 3k–25k)
    max_mc: float = 25000.0
    max_edad_min: float = 60
    min_v5: float = 800.0         # USD operados en 5 min
    min_giro: float = 0.15        # volumen de 5 min / market cap
    min_compras: int = 20
    min_compradores: int = 8
    min_ratio: float = 1.3        # compras / ventas
    tp: float = 0.40
    sl: float = 0.20
    max_min: float = 20
    quieta_min: float = 5         # 2026-12-09, Juan: tras 5 min dentro, si se apaga la actividad vende todo
    quieta_tx: int = 5            # ... menos de 5 compras+ventas
    quieta_usd: float = 150.0     # ... o menos de 150 USD en los últimos 5 min
    min_sol_real: float = 3.0     # SOL de verdad dentro de la curva (2026-12-09)
    activa: bool = False          # 2026-12-10, Juan (plan A): pausada; 154 ops, 24 % ganadas, media 0,88x
    lote: int = 30                # pools por llamada a pools/multi


def _f(x, d=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def leer_pool(it: dict) -> dict | None:
    """Un pool de GeckoTerminal → datos mínimos. Solo curva de pump.fun contra SOL."""
    a = it.get("attributes") or {}
    rel = it.get("relationships") or {}
    dex = (((rel.get("dex") or {}).get("data") or {}).get("id") or "")
    base = (((rel.get("base_token") or {}).get("data") or {}).get("id") or "")
    nombre = a.get("name") or ""
    if dex != "pump-fun" or not base.startswith("solana_") or not base.endswith("pump") or not nombre.endswith("/ SOL"):
        return None
    tx = ((a.get("transactions") or {}).get("m5") or {})
    try:
        ct = calendar.timegm(time.strptime((a.get("pool_created_at") or "")[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        ct = 0
    return {"pool": a.get("address") or it.get("id", "").replace("solana_", ""), "mint": base[7:],
            "symbol": nombre.split(" / ")[0].strip()[:20], "creado_ts": ct,
            "mc": _f(a.get("market_cap_usd")) or _f(a.get("fdv_usd")),
            "v5": _f(((a.get("volume_usd") or {}).get("m5"))), "b5": int(_f(tx.get("buys"))),
            "s5": int(_f(tx.get("sells"))), "u5": int(_f(tx.get("buyers")))}


class Rapida:
    def __init__(self, db, gt=None, reglas: ReglasRapida | None = None, costo=None, curvas=None):
        self.db = db
        self.gt = gt
        self.curvas = curvas  # pump_curva.Curvas: precio y SOL real leídos del contrato de pump.fun
        self.r = reglas or ReglasRapida()
        self.costo = costo  # costo_ida_vuelta(fase, usd, mc, sol_usd) del radar
        db.executescript(SCHEMA)

    # ---- caja
    def caja(self) -> float:
        r = self.db.execute("SELECT v FROM rapida_estado WHERE k='caja'").fetchone()
        if r is None:
            self.db.execute("INSERT INTO rapida_estado VALUES ('caja', ?)", (self.r.capital,))
            self.db.execute("INSERT OR IGNORE INTO rapida_estado VALUES ('inicio', ?)", (time.time(),))
            return self.r.capital
        return r[0]

    # ---- vigía: pools nuevos que trae el radar
    def ver_nuevos(self, items: list[dict], ahora: int) -> int:
        n = 0
        for it in items or []:
            p = leer_pool(it)
            if not p or not p["creado_ts"] or ahora - p["creado_ts"] > self.r.max_edad_min * 60:
                continue
            cur = self.db.execute(
                "INSERT OR IGNORE INTO rapida_vigia VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (p["pool"], p["mint"], p["symbol"], p["creado_ts"], ahora, ahora, p["mc"], p["v5"], p["b5"],
                 p["s5"], p["u5"]))
            n += cur.rowcount
        return n

    # ---- un ciclo: una llamada a GeckoTerminal
    def ciclo(self, ahora: int, sol_usd: float) -> None:
        self.caja()
        self.db.execute("DELETE FROM rapida_vigia WHERE creado_ts < ? AND pool NOT IN "
                        "(SELECT pool FROM rapida_pos WHERE estado='abierta')", (ahora - self.r.max_edad_min * 60 - 600,))
        abiertas = [r[0] for r in self.db.execute("SELECT pool FROM rapida_pos WHERE estado='abierta' ORDER BY ts")]
        resto = self.r.lote - len(abiertas)
        vig = [r[0] for r in self.db.execute(
            "SELECT pool FROM rapida_vigia WHERE mint NOT IN (SELECT mint FROM rapida_pos) AND creado_ts>=? "
            "ORDER BY v5 DESC, visto_ts DESC LIMIT ?", (ahora - self.r.max_edad_min * 60, max(resto, 0)))]
        pools = abiertas + vig
        if not pools or not self.gt:
            return
        try:
            j = self.gt.get_json(f"{GT}/networks/solana/pools/multi/{','.join(pools[:self.r.lote])}", {})
        except Exception:  # noqa: BLE001 — sin datos este ciclo; la posición sigue con su reloj
            j = None
        vistos = {}
        for it in (j or {}).get("data") or []:
            p = leer_pool(it)
            if p:
                vistos[p["pool"]] = p
        if self.curvas and vistos:  # 2026-12-09: el precio sale del contrato; GeckoTerminal da el volumen
            cur = self.curvas.leer([p["mint"] for p in vistos.values()], sol_usd)
            for p in vistos.values():
                d = cur.get(p["mint"])
                p["sol_real"] = d["sol_real"] if d else None
                if d and not d["completa"] and d["mc"] > 0:
                    p["mc"] = d["mc"]
        for pool in pools:
            p = vistos.get(pool)
            prev = None
            if p:
                prev = self.db.execute("SELECT mc FROM rapida_vigia WHERE pool=?", (pool,)).fetchone()
                self.db.execute("UPDATE rapida_vigia SET ult_ts=?, mc=?, v5=?, b5=?, s5=?, u5=? WHERE pool=?",
                                (ahora, p["mc"], p["v5"], p["b5"], p["s5"], p["u5"], pool))
            if pool in abiertas:
                self.revisar(pool, p, ahora, sol_usd)
            elif p:
                self.quizas_entrar(p, prev[0] if prev else None, ahora, sol_usd)
        self.db.commit()

    def señal(self, p: dict, mc_prev: float | None, ahora: int, sol_usd: float) -> str | None:
        """None si entra; si no, el primer motivo por el que no."""
        r = self.r
        if ahora - p["creado_ts"] > r.max_edad_min * 60:
            return "vieja"
        if not r.min_mc <= p["mc"] <= r.max_mc:
            return "fuera de rango"
        if p["v5"] < r.min_v5 or p["v5"] < r.min_giro * p["mc"]:
            return "poco volumen"
        if p["b5"] < r.min_compras or p["u5"] < r.min_compradores:
            return "pocas compras"
        if p["b5"] < r.min_ratio * max(p["s5"], 1):
            return "más ventas"
        if self.curvas and (p.get("sol_real") is None or p["sol_real"] < r.min_sol_real):
            return "poco SOL real"  # como Lone: compras de bots sin dinero en la curva
        if mc_prev and p["mc"] < mc_prev:
            return "bajando"
        return None

    def quizas_entrar(self, p: dict, mc_prev: float | None, ahora: int, sol_usd: float) -> bool:
        if not self.r.activa:
            return False
        if self.señal(p, mc_prev, ahora, sol_usd) is not None:
            return False
        if self.caja() < self.r.apuesta - 1e-9 or self.db.execute(
                "SELECT 1 FROM rapida_pos WHERE mint=?", (p["mint"],)).fetchone():
            return False
        c = self.costo("curva", self.r.apuesta * sol_usd, p["mc"], sol_usd) / 2 if self.costo else 0.0
        ficha = {k: p[k] for k in ("mc", "v5", "b5", "s5", "u5")}
        ficha["edad_min"] = round((ahora - p["creado_ts"]) / 60, 1)
        self.db.execute("INSERT INTO rapida_pos (mint, pool, symbol, ts, sol, entrada, mc_in, pico, ficha) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", (p["mint"], p["pool"], p["symbol"], ahora, self.r.apuesta,
                                                       p["mc"] * (1 + c), p["mc"], p["mc"], json.dumps(ficha)))
        self.db.execute("UPDATE rapida_estado SET v=v-? WHERE k='caja'", (self.r.apuesta,))
        return True

    def revisar(self, pool: str, p: dict | None, ahora: int, sol_usd: float) -> None:
        fila = self.db.execute("SELECT id, ts, sol, entrada, pico FROM rapida_pos WHERE pool=? AND estado='abierta'",
                               (pool,)).fetchone()
        if not fila:
            return
        pid, ts, sol, entrada, pico = fila
        if p is None:  # sin precio este ciclo: solo vence por tiempo, al último precio conocido
            if ahora - ts < self.r.max_min * 60:
                return
            ult = self.db.execute("SELECT mc FROM rapida_vigia WHERE pool=?", (pool,)).fetchone()
            mc = ult[0] if ult else entrada
        else:
            mc = p["mc"]
        m = mc / entrada
        pico = max(pico, mc)
        quieta = p is not None and (p["b5"] + p["s5"] < self.r.quieta_tx or p["v5"] < self.r.quieta_usd)
        motivo = (f"ganancia +{self.r.tp:.0%}" if m >= 1 + self.r.tp else "stop" if m <= 1 - self.r.sl else
                  "tiempo" if ahora - ts >= self.r.max_min * 60 else
                  "sin actividad" if quieta and ahora - ts >= self.r.quieta_min * 60 else None)
        if not motivo:
            self.db.execute("UPDATE rapida_pos SET pico=? WHERE id=?", (pico, pid))
            return
        c = self.costo("curva", sol * m * sol_usd, mc, sol_usd) / 2 if self.costo else 0.0
        cobro = sol * m * (1 - c)
        self.db.execute("UPDATE rapida_pos SET pico=?, estado='cerrada', ts_salida=?, mult=?, cobrado=?, motivo=? "
                        "WHERE id=?", (pico, ahora, m, cobro, motivo, pid))
        self.db.execute("UPDATE rapida_estado SET v=v+? WHERE k='caja'", (cobro,))

    # ---- para el visor
    def estado_json(self) -> dict:
        caja = self.caja()
        abiertas, valor = [], 0.0
        for sym, ts, sol, entrada, mc in self.db.execute(
                "SELECT p.symbol, p.ts, p.sol, p.entrada, v.mc FROM rapida_pos p LEFT JOIN rapida_vigia v "
                "ON v.pool=p.pool WHERE p.estado='abierta' ORDER BY p.ts DESC").fetchall():
            v = sol * ((mc or entrada) / entrada)
            valor += v
            abiertas.append({"symbol": sym, "ts": ts, "valor": v, "mult": (mc or entrada) / entrada})
        n, gan, cob, inv = self.db.execute("SELECT COUNT(*), SUM(cobrado>sol), SUM(cobrado), SUM(sol) FROM rapida_pos "
                                           "WHERE estado='cerrada'").fetchone()
        ult = [dict(zip(("symbol", "ts", "ts_salida", "sol", "cobrado", "mult", "motivo"), r)) for r in self.db.execute(
            "SELECT symbol, ts, ts_salida, sol, cobrado, mult, motivo FROM rapida_pos WHERE estado='cerrada' "
            "ORDER BY ts_salida DESC LIMIT 20")]
        return {"capital_ini": self.r.capital, "caja": caja, "valor_abiertas": valor, "total": caja + valor,
                "abiertas": abiertas, "cerradas": n or 0, "ganadoras": gan or 0, "cobrado": cob or 0.0,
                "invertido_cerradas": inv or 0.0, "vigilados": self.db.execute(
                    "SELECT COUNT(*) FROM rapida_vigia").fetchone()[0], "ultimas": ult,
                "reglas": {"entrada": f"pump.fun en la curva, ≤{self.r.max_edad_min:.0f} min, "
                                      f"{self.r.min_mc / 1000:.0f}k–{self.r.max_mc / 1000:.0f}k USD de market cap, "
                                      f"≥{self.r.min_v5:.0f} USD y ≥{self.r.min_giro:.0%} del mc en 5 min, "
                                      f"≥{self.r.min_compras} compras de ≥{self.r.min_compradores} wallets, "
                                      f"compras/ventas ≥{self.r.min_ratio}"
                                      + (f", ≥{self.r.min_sol_real:.0f} SOL real en la curva" if self.curvas else ""),
                           "salida": f"+{self.r.tp:.0%} / −{self.r.sl:.0%} / {self.r.max_min:.0f} min / "
                                     f"sin actividad (<{self.r.quieta_tx} operaciones o <{self.r.quieta_usd:.0f} USD "
                                     f"en 5 min, tras {self.r.quieta_min:.0f} min dentro)"}}
