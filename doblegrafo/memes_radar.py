"""Radar de pump.fun, autopsia de ganadores y operaciones sombra (solo papel).

Qué hace, en un hilo aparte del bot:

1. **Radar de pump.fun** (cada ~90 s): lee de la API pública de pump.fun las monedas con
   operaciones recientes y las recién creadas, tanto en la curva como graduadas. Guarda una
   foto del market cap de las que pasan de 10k USD (las demás no ocupan disco).
2. **Entradas al radar**: la primera vez que una moneda cruza 30k, 100k o 500k USD de market
   cap se anota una entrada con su ficha (edad, fase, redes, creador, copia de un ganador,
   velocidad, narrativas). Cada entrada abre una operación SOMBRA con salida escalonada
   (1/3 en x3, 1/3 en x10, el resto con trailing del 50 %), stop −60 % y máximo 3 días.
3. **Autopsia**: a las 72 horas cada entrada recibe su etiqueta según el máximo que alcanzó
   después de entrar: x100, x10 (= ganador), x3, lateral o muerta (≤ 0,1×).
4. **Patrón (grafo)**: cada entrada se une a sus vecinos más parecidos entre las ya
   etiquetadas (k-NN sobre la ficha) y al historial de su creador. La nota de parecido = cuánto
   más frecuentes son los ganadores entre sus vecinos que en general (lift).
5. **Señales con crédito**: `radar_base` (todas las entradas, la referencia), `patron`,
   `creador_ganador` y `con_redes` se miden en sombra. Solo una señal ACTIVA (≥ 30 sombras
   cerradas, retorno medio neto > 0 y mejor que `radar_base`) puede gastar capital de papel:
   3 % por compra, hasta 6 posiciones, dentro o fuera de la curva.

6. **Wallets ganadoras (copiar)**: al entrar una moneda al radar se leen sus primeras compras
   públicas (`/trades/all/{mint}` de pump.fun). Cuando la moneda madura, cada wallet que compró
   ANTES de que el radar la viera suma un acierto (llegó a x10) o un fallo. Una wallet es
   "ganadora" con ≥ 3 monedas, ≥ 40 % de aciertos y una racha de ≥ 2 aciertos seguidos. Si una
   wallet ganadora ya compró una moneda que entra al radar, dispara la señal `wallet_ganadora`,
   que se mide en sombra como las demás. Ojo: copiar llega tarde (compramos después que ella) y
   muchas wallets "ganadoras" son bots o insiders que venden encima de quien los copia; por eso
   tampoco gasta capital hasta pasar la prueba.

Nada de sniping en el bloque 0, bundling ni volumen falso: el radar llega con 1–2 minutos de
retraso y solo observa el mercado público.
"""
from __future__ import annotations

import calendar
import json
import math
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .memes import NARRATIVAS, GENERICA, narrativas_de
from .memes_datos import STABLE_OR_MAJOR
from .memes_rapida import Rapida
from .pump_curva import Curvas
from .memes_narrativa import Narrativa

PF = "https://frontend-api-v3.pump.fun"
GT = "https://api.geckoterminal.com/api/v2"
# Curvas de lanzamiento (el precio lo fija el programa: no hay pool que vaciar) y DEX donde se gradúan.
CURVAS = ("pump-fun", "letsbonk-fun", "raydium-launchlab", "meteora-dbc", "boop-fun", "moonshot", "bags-fm",
          "stonkfun")
GRADUADAS = ("pumpswap", "raydium",  # en GeckoTerminal los CPMM salen como "raydium"
             "meteora-damm-v2", "meteora")
GT_DEXES = CURVAS + GRADUADAS
FIJOS = ("pump-fun", "pumpswap")  # se leen siempre; los demás por turnos para no gastar el límite de GeckoTerminal
POR_TURNOS = ("letsbonk-fun", "raydium-launchlab", "meteora-dbc", "raydium", "meteora-damm-v2", "bags-fm")
NIVELES = (30_000, 100_000, 500_000)
MIN_MC_FOTO = 10_000
MADURA_S = 72 * 3600  # las memecoins hacen su subida en las primeras 24–48 h: se etiqueta a las 72 h
MAX_MC = 1e9  # ninguna moneda de pump.fun vale más: un fdv así es un dato roto de GeckoTerminal
MAX_EDAD_S = 7 * 86400  # el radar busca lanzamientos: BOME o USELESS ya no lo son
MIN_LIQ_AJENA = 20_000  # token no lanzado en pump.fun: solo entra con liquidez real en su pool
MIN_LIQ_VIVA = 2_000  # pool graduado con menos que esto = vaciado: lo que se puede cobrar es ~su liquidez


def es_pumpfun(mint: str) -> bool:
    """Las monedas lanzadas en pump.fun tienen mint terminado en "pump". En PumpSwap también hay pools de
    otros tokens, a veces con fdv absurdo (miles de millones): esos no son del radar."""
    return bool(mint) and mint.endswith("pump")
DIA = 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS pf_coins (
    mint TEXT PRIMARY KEY, symbol TEXT, name TEXT, creator TEXT, created_ts INTEGER, twitter INTEGER,
    telegram INTEGER, website INTEGER, desc_len INTEGER, narrativas TEXT, visto_ts INTEGER,
    complete INTEGER, pool TEXT, mc REAL, mc_ts INTEGER, max_mc REAL, max_ts INTEGER
);
CREATE TABLE IF NOT EXISTS pf_fotos (mint TEXT, ts INTEGER, mc REAL, complete INTEGER, PRIMARY KEY (mint, ts));
CREATE TABLE IF NOT EXISTS radar (
    id INTEGER PRIMARY KEY, mint TEXT, symbol TEXT, nivel INTEGER, ts INTEGER, mc REAL, fase TEXT,
    ficha TEXT, lift REAL, señales TEXT, max_mult REAL DEFAULT 1, etiqueta TEXT, maduro INTEGER DEFAULT 0,
    UNIQUE (mint, nivel)
);
CREATE TABLE IF NOT EXISTS sombra (
    id INTEGER PRIMARY KEY, estrategia TEXT, fuente TEXT, mint TEXT, symbol TEXT, pool TEXT, ts INTEGER,
    entrada REAL, pico REAL, resto REAL DEFAULT 1, cobrado REAL DEFAULT 0, txs INTEGER DEFAULT 2,
    estado TEXT DEFAULT 'abierta', ts_salida INTEGER, ret REAL, motivo TEXT
);
CREATE INDEX IF NOT EXISTS sombra_abierta ON sombra (estado, fuente);
CREATE TABLE IF NOT EXISTS señal_estado (
    estrategia TEXT PRIMARY KEY, estado TEXT, n INTEGER, media REAL, acierto REAL, actualizado INTEGER
);
CREATE TABLE IF NOT EXISTS wallet_compras (
    wallet TEXT, mint TEXT, ts INTEGER, sol REAL, antes_de_entrada INTEGER, PRIMARY KEY (wallet, mint)
);
CREATE TABLE IF NOT EXISTS wallets (
    wallet TEXT PRIMARY KEY, monedas INTEGER, aciertos INTEGER, racha INTEGER, mejor_racha INTEGER,
    tasa REAL, ganadora INTEGER, actualizado INTEGER
);
CREATE TABLE IF NOT EXISTS pf_pos (
    id INTEGER PRIMARY KEY, mint TEXT, symbol TEXT, ts INTEGER, usd REAL, entrada REAL, pico REAL,
    resto REAL DEFAULT 1, cobrado_usd REAL DEFAULT 0, estado TEXT DEFAULT 'abierta', ts_salida INTEGER,
    motivo TEXT, señales TEXT
);
CREATE TABLE IF NOT EXISTS rn_pos (
    id INTEGER PRIMARY KEY, mint TEXT UNIQUE, symbol TEXT, ts INTEGER, sol REAL, entrada REAL, fase TEXT,
    resto REAL DEFAULT 1, cobrado REAL DEFAULT 0, pico REAL, max_mult REAL DEFAULT 1, etapa TEXT DEFAULT 'inicial',
    estado TEXT DEFAULT 'abierta', ts_salida INTEGER, motivo TEXT
);
CREATE TABLE IF NOT EXISTS rn_estado (k TEXT PRIMARY KEY, v REAL);
"""


@dataclass
class RecienNacida:
    """Cartera simulada (sin dinero) pedida por Juan el 2026-12-08: cada moneda de pump.fun que pasa 30k
    con menos de 2 h de vida recibe 0,5 SOL de una cartera de 10 SOL. Al duplicar vende el 75 %; el 25 %
    restante queda como billete de lotería por si hace x100 o x1000."""
    capital: float = 10.0
    apuesta: float = 0.5
    max_edad_h: float = 2.0
    venta_2x: float = 0.75
    stop: float = 0.5          # antes de duplicar: sale si cae a la mitad
    horas_sin_2x: float = 72   # o si en 3 días no duplicó
    loteria_trail_desde: float = 20.0  # la lotería solo se protege si ya hizo ≥20x: vende si cae 50 % del pico
    loteria_dias: float = 30
    muerta: float = 0.02       # mc < 2 % de la entrada: se da por perdida
    quieta_min: float = 30     # 2026-12-09, Juan: si deja de haber compras y ventas, vende todo (lotería incluida)
    quieta_tx: int = 10        # ... menos de 10 operaciones
    quieta_usd: float = 300.0  # ... o menos de 300 USD operados en los últimos 30 min
    min_sol_real: float = 3.0  # en la curva de pump.fun, leído del contrato (2026-12-09; Lone tenía 0)
    min_liq: float = 3000.0    # USD de liquidez real para entrar (2026-12-09: Metrav y SONWIZ eran pools vacíos)



def salto_imposible(antes: float | None, ahora: float) -> bool:
    """x100 de golpe hasta varios millones entre dos lecturas: precio roto de la fuente, no un pump."""
    return bool(antes) and antes > 0 and ahora > 100 * antes and ahora > 5e6


def conectar(ruta: Path) -> sqlite3.Connection:
    db = sqlite3.connect(ruta, timeout=30, check_same_thread=False)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    limpiar_ajenas(db)
    return db


def limpiar_ajenas(db: sqlite3.Connection) -> None:
    """Borra lo que entró antes del filtro: market cap imposible (pools vaciados con fdv de miles de millones)."""
    malas = [r[0] for r in db.execute(
        "SELECT mint FROM pf_coins WHERE max_mc>? OR (complete=0 AND max_mc>500000) "
        "OR (created_ts>0 AND visto_ts-created_ts>?) OR symbol GLOB 'w[A-Z][A-Z]*' "
        "OR (max_mc>5e7 AND mc<max_mc/1000)", (MAX_MC, MAX_EDAD_S))]  # 2026-12-10: VIDA, AU79… precios rotos
    for m in malas:
        for t in ("pf_coins", "pf_fotos", "radar", "wallet_compras", "pf_pos"):
            db.execute(f"DELETE FROM {t} WHERE mint=?", (m,))
        db.execute("DELETE FROM sombra WHERE mint=? AND fuente='pf'", (m,))
    db.commit()


# ================================================================ salida escalonada (común)
@dataclass
class Escalera:
    tramos: tuple = ((3.0, 1 / 3), (10.0, 1 / 3))  # múltiplo, fracción vendida
    trail: float = 0.5
    stop: float = 0.6
    max_dias: float = 3.0


def avanzar(entrada: float, pico: float, resto: float, cobrado: float, txs: int, precio: float,
            edad_s: float, esc: Escalera) -> tuple[float, float, float, int, str | None]:
    """Aplica una observación de precio a una posición escalonada. Devuelve (pico, resto, cobrado,
    txs, motivo_de_cierre). `cobrado` va en múltiplos de la entrada (1 = recuperar lo invertido).
    Los tramos se cobran al múltiplo objetivo aunque el precio lo haya superado (conservador)."""
    pico = max(pico, precio)
    mult = precio / entrada
    if mult <= 1 - esc.stop:
        return pico, 0.0, cobrado + resto * mult, txs, "stop"
    acum = 0.0
    for m, frac in esc.tramos:
        acum += frac
        vendido = 1 - resto
        if vendido < acum - 1e-9 and pico >= m * entrada:
            vende = acum - vendido
            cobrado += vende * m
            resto -= vende
            txs += 1
    if resto > 1e-9 and pico >= entrada * esc.tramos[0][0] and precio <= pico * (1 - esc.trail):
        return pico, 0.0, cobrado + resto * mult, txs + 1, "trailing"
    if edad_s >= esc.max_dias * DIA:
        return pico, 0.0, cobrado + resto * mult, txs + 1, "tiempo"
    return pico, max(resto, 0.0), cobrado, txs, None


def costo_ida_vuelta(fase: str, usd: float, mc: float, sol_usd: float) -> float:
    """Fracción perdida en costos al entrar y salir con `usd` (comisión + slippage + impacto + fee fijo)."""
    if fase == "curva":
        fee = 0.0125
        v_sol = 30 * math.sqrt(max(mc / max(sol_usd, 1), 28) / 28)  # reserva virtual de la curva
        impacto = usd / (v_sol * sol_usd) if sol_usd else 0.02
    else:
        fee = 0.0025
        impacto = usd / max(0.1 * mc, 1)
    slip = 0.01
    fijo = 2 * 0.10 / max(usd, 1)
    return 2 * (fee + slip + impacto) + fijo


# ================================================================ ficha y patrón
COPIA_RX = re.compile(r"[^a-z0-9]")


def _norm_sym(s: str) -> str:
    return COPIA_RX.sub("", (s or "").lower())


def ficha(db: sqlite3.Connection, c: dict, ahora: int) -> dict:
    creador = c.get("creator") or ""
    previos = db.execute("SELECT r.max_mult, r.etiqueta FROM radar r JOIN pf_coins p ON p.mint=r.mint "
                         "WHERE p.creator=? AND r.mint<>? AND r.maduro=1 AND r.nivel=?",
                         (creador, c["mint"], NIVELES[0])).fetchall() if creador else []
    n_creador = db.execute("SELECT COUNT(*) FROM pf_coins WHERE creator=? AND mint<>?",
                           (creador, c["mint"])).fetchone()[0] if creador else 0
    ganadores_sym = {r[0] for r in db.execute(
        "SELECT DISTINCT symbol FROM radar WHERE maduro=1 AND max_mult>=10")}
    sym = _norm_sym(c.get("symbol") or "")
    hace30 = db.execute("SELECT mc FROM pf_fotos WHERE mint=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                        (c["mint"], ahora - 1800)).fetchone()
    narr = [n for n in narrativas_de(c.get("symbol") or "", c.get("name") or "",
                                     {"description": c.get("description") or ""}) if n != GENERICA]
    return {
        "edad_h": round((ahora - (c.get("created_ts") or ahora)) / 3600, 2),
        "curva": int(not c.get("complete")),
        "twitter": int(bool(c.get("twitter"))), "telegram": int(bool(c.get("telegram"))),
        "web": int(bool(c.get("website"))), "desc": int(len(c.get("description") or "") > 20),
        "creador_n": n_creador,
        "creador_mejor": max([r[0] for r in previos], default=0.0),
        "creador_muertas": sum(r[1] == "muerta" for r in previos),
        "copia": int(bool(sym) and any(_norm_sym(s) == sym for s in ganadores_sym)),
        "velocidad": round(c["mc"] / hace30[0], 3) if hace30 and hace30[0] else 1.0,
        "narrativas": narr,
        "sin_datos_pf": int(c.get("_fuente") == "gt"),  # vista por GeckoTerminal: sin redes ni creador
    }


VARS = ("log_mc", "log_edad", "curva", "twitter", "telegram", "web", "desc", "log_creador_n",
        "log_creador_mejor", "creador_muertas", "copia", "log_vel", "sin_datos_pf")


def vector(f: dict, mc: float) -> list[float]:
    return [math.log10(max(mc, 1)), math.log1p(max(f.get("edad_h", 0), 0)), f.get("curva", 0), f.get("twitter", 0),
            f.get("telegram", 0), f.get("web", 0), f.get("desc", 0), math.log1p(f.get("creador_n", 0)),
            math.log1p(f.get("creador_mejor", 0)), min(f.get("creador_muertas", 0), 5), f.get("copia", 0),
            math.log(max(f.get("velocidad", 1), 1e-3)), f.get("sin_datos_pf", 0)] + \
           [1.0 if n in f.get("narrativas", []) else 0.0 for n in NARRATIVAS if n != GENERICA]


class Patron:
    """k vecinos más parecidos entre las entradas ya etiquetadas (sin ver el futuro)."""

    def __init__(self, k: int = 25, previo: float = 10.0):
        self.k, self.previo = k, previo
        self.X: list[list[float]] = []
        self.y: list[int] = []
        self.ids: list[int] = []
        self.mu: list[float] = []
        self.sd: list[float] = []
        self.base = 0.0

    def entrenar(self, filas: list[tuple[int, list[float], int]]) -> None:
        self.ids = [f[0] for f in filas]
        X = [f[1] for f in filas]
        self.y = [f[2] for f in filas]
        if not X:
            self.X = []
            return
        d = len(X[0])
        self.mu = [sum(x[j] for x in X) / len(X) for j in range(d)]
        self.sd = [max(math.sqrt(sum((x[j] - self.mu[j]) ** 2 for x in X) / len(X)), 1e-6) for j in range(d)]
        self.X = [[(x[j] - self.mu[j]) / self.sd[j] for j in range(d)] for x in X]
        self.base = sum(self.y) / len(self.y)

    def vecinos(self, v: list[float], k: int | None = None) -> list[tuple[float, int, int]]:
        z = [(v[j] - self.mu[j]) / self.sd[j] for j in range(len(v))]
        ds = sorted((math.dist(z, x), i, y) for i, (x, y) in zip(self.ids, zip(self.X, self.y)))
        return ds[:k or self.k]

    def lift(self, v: list[float]) -> float | None:
        if len(self.X) < 100 or sum(self.y) < 5:
            return None  # todavía no hay suficientes ganadores etiquetados para aprender
        vs = self.vecinos(v)
        gan = sum(y for _, _, y in vs)
        p = (gan + self.previo * self.base) / (len(vs) + self.previo)
        return p / self.base if self.base > 0 else None


# ================================================================ radar
class Radar:
    def __init__(self, carpeta: Path, http, bot=None, pausa_s: int = 90, esc: Escalera | None = None, gt=None,
                 curvas=None):
        self.dir = carpeta
        self.http = http
        self.gt = gt  # Http de GeckoTerminal (el del bot: comparten el límite de ritmo)
        self._ultimo_gt = 0
        self._turno = 0
        self.rn = RecienNacida()
        self._trades_gt_ciclo = 0
        self.bot = bot
        self.pausa_s = pausa_s
        self.esc = esc or Escalera()
        self.db = conectar(carpeta / "radar.db")
        self.curvas = curvas if curvas is not None else (Curvas(carpeta) if gt else None)
        self.rapida = Rapida(self.db, gt, costo=costo_ida_vuelta, curvas=self.curvas)
        self.narr = Narrativa(self.db, costo=costo_ida_vuelta)  # cartera "narrativa" (papel), memes_narrativa  # cartera rápida (papel), ver memes_rapida
        self.lock = threading.RLock()
        self.relampago = None  # canal en vivo (memes_relampago): precio al segundo de las posiciones abiertas
        self._sol = 0.0
        self.patron = Patron()
        self._ultima_foto: dict[str, int] = {}
        self._ultimo_aprendizaje = 0
        self._ultima_poda = 0

    # ---- lectura de pump.fun
    def leer_pumpfun(self) -> list[dict]:
        vistos: dict[str, dict] = {}
        consultas = [{"sort": "last_trade_timestamp", "order": "DESC", "offset": o} for o in (0, 50, 100, 150)]
        consultas += [{"sort": "created_timestamp", "order": "DESC", "offset": 0},
                      {"sort": "market_cap", "order": "DESC", "offset": 0}]
        # Desde el 2026-12-02 pump.fun responde 404 en /coins; /coins/currently-live sigue vivo (solo monedas
        # con directo, ~40). Si /coins vuelve, se usa solo; si no, el grueso viene de GeckoTerminal.
        consultas += [{"_ruta": "coins/currently-live", "offset": 0}]
        for q in consultas:
            q = dict(q)
            ruta = q.pop("_ruta", "coins")
            try:
                j = self.http.get_json(f"{PF}/{ruta}", {**q, "limit": 50, "includeNsfw": "false"})
            except Exception:  # noqa: BLE001 — un fallo de red no detiene el radar
                continue
            for c in j if isinstance(j, list) else (j or {}).get("coins", []) or []:
                if c.get("mint") and not c.get("is_banned"):
                    vistos[c["mint"]] = c
        if self.gt and time.time() - self._ultimo_gt >= 2 * self.pausa_s:
            self._ultimo_gt = time.time()
            for c in self.leer_gt():
                vistos.setdefault(c["mint"], c)  # pump.fun trae más datos (redes, creador): manda si está
        return list(vistos.values())

    def leer_gt(self) -> list[dict]:
        """Monedas vistas por GeckoTerminal: pools nuevos y los más activos de pump.fun, PumpSwap y, por turnos,
        de otros lanzadores (bonk, LaunchLab, Meteora DBC...) y de las DEX donde se gradúan.
        No trae redes ni creador: esas monedas solo pueden disparar señales de patrón, wallets o radar_base."""
        urls = [(f"{GT}/networks/solana/new_pools", {"page": 1})]
        turno = POR_TURNOS[self._turno % len(POR_TURNOS)]
        self._turno += 1
        urls += [(f"{GT}/networks/solana/dexes/{d}/pools", {"page": 1, "sort": "h24_tx_count_desc"})
                 for d in FIJOS + (turno,)]
        out = []
        for url, q in urls:
            try:
                j = self.gt.get_json(url, q)
            except Exception:  # noqa: BLE001
                continue
            if url.endswith("/new_pools"):
                with self.lock:
                    self.rapida.ver_nuevos((j or {}).get("data") or [], int(time.time()))
                    self.db.commit()
            for it in (j or {}).get("data") or []:
                c = self.desde_gt(it)
                if c:
                    out.append(c)
        return out

    @staticmethod
    def desde_gt(it: dict) -> dict | None:
        a = it.get("attributes") or {}
        rel = it.get("relationships") or {}
        dex = (((rel.get("dex") or {}).get("data") or {}).get("id") or "")
        base = (((rel.get("base_token") or {}).get("data") or {}).get("id") or "")
        if dex not in GT_DEXES or not base.startswith("solana_"):
            return None
        sym = (a.get("name") or "").split(" / ")[0].strip().lstrip("$").upper()
        crudo = (a.get("name") or "").split(" / ")[0].strip().lstrip("$")
        if sym in STABLE_OR_MAJOR or "USD" in sym or re.fullmatch(r"w[A-Z]{2,}", crudo):  # wNEAR, wBTC...
            return None  # en Raydium/Meteora también hay pools de stablecoins y monedas grandes
        mc = a.get("market_cap_usd") or a.get("fdv_usd")
        tx = ((a.get("transactions") or {}).get("h24") or {})
        nombre = (a.get("name") or "").split(" / ")[0].strip()
        try:
            ct = calendar.timegm(time.strptime((a.get("pool_created_at") or "")[:19], "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            ct = 0
        return {"mint": base[7:], "symbol": nombre, "name": nombre, "usd_market_cap": mc,
                "complete": dex not in CURVAS, "_dex": dex, "created_timestamp": ct, "pool_address": a.get("address") or "",
                "_liq": a.get("reserve_in_usd"), "_compradores": tx.get("buyers"), "_vendedores": tx.get("sellers"),
                "_fuente": "gt"}

    @staticmethod
    def normalizar(c: dict) -> dict | None:
        mc = c.get("usd_market_cap")
        try:
            mc = float(mc)
        except (TypeError, ValueError):
            return None
        if not 0 < mc <= MAX_MC:
            return None
        try:
            liq = float(c["_liq"]) if c.get("_liq") is not None else None
        except (TypeError, ValueError):
            liq = None
        curva = not c.get("complete")
        if curva and mc > 500_000:
            return None  # ninguna curva de lanzamiento llega a eso sin graduarse: dato roto
        if es_pumpfun(c.get("mint") or "") or c.get("_dex") in CURVAS:
            entra = True  # lanzada en una curva: el programa fija el precio
        else:  # PumpSwap también lista tokens de afuera: muchos son trampas con pools vacíos
            entra = liq is not None and liq >= MIN_LIQ_AJENA and mc <= 100 * liq
            if liq is None:
                return None
        if liq is not None and not curva and liq < MIN_LIQ_VIVA:
            mc = min(mc, liq)  # pool vaciado: el salto de precio no se puede cobrar
        ct = c.get("created_timestamp") or 0
        return {"mint": c["mint"], "symbol": (c.get("symbol") or "?")[:20], "name": (c.get("name") or "")[:60],
                "creator": c.get("creator") or "", "created_ts": int(ct / 1000) if ct > 1e11 else int(ct),
                "twitter": c.get("twitter"), "telegram": c.get("telegram"), "website": c.get("website"),
                "description": (c.get("description") or "")[:300], "complete": bool(c.get("complete")),
                "pool": c.get("pool_address") or c.get("raydium_pool") or "", "mc": mc,
                "liq": liq, "entra": entra, "_fuente": c.get("_fuente", "pf")}

    # ---- un ciclo
    def ciclo(self, monedas: list[dict] | None = None, ahora: int | None = None) -> int:
        ahora = ahora or int(time.time())
        crudas = monedas if monedas is not None else self.leer_pumpfun()
        sol = (self.bot.get("sol_usd", 0.0) if self.bot else 0.0) or 150.0
        self._sol = sol
        nuevas = 0
        self._trades_gt_ciclo = 0
        with self.lock:
            for raw in crudas:
                c = self.normalizar(raw)
                if c:
                    nuevas += self._procesar(c, ahora, sol)
            self.db.commit()
        if self.gt:  # cartera recién nacida: precio cada ciclo (90 s), no cada hora, para que el stop sirva
            with self.lock:
                mints = [r[0] for r in self.db.execute(
                    "SELECT r.mint FROM rn_pos r JOIN pf_coins p ON p.mint=r.mint WHERE r.estado='abierta' "
                    "AND p.mc_ts<? ORDER BY r.etapa, r.ts DESC LIMIT 60", (ahora - 60,))]
                mints += [r[0] for r in self.db.execute(
                    "SELECT n.mint FROM narr_pos n JOIN pf_coins p ON p.mint=n.mint WHERE n.estado='abierta' "
                    "AND p.mc_ts<? LIMIT 30", (ahora - 60,))]
            if mints:
                self._refrescar_gt(mints, ahora, sol)
        if self.gt and monedas is None:  # cartera rápida: una llamada a pools/multi por ciclo
            with self.lock:
                self.rapida.ciclo(ahora, sol)
        if self.gt:  # cartera narrativa: precio fresco de sus candidatas antes de decidir (bug del 2026-12-10)
            with self.lock:
                frescas = self.narr.por_refrescar(ahora)
            if frescas:
                self._refrescar_gt(frescas, ahora, sol)
        with self.lock:
            self.narr.ciclo(ahora, sol)
            self.db.commit()
        self.pedir_en_vivo()
        if ahora - self._ultimo_aprendizaje >= 3600:
            self.refrescar_olvidadas(ahora, sol)
            self.aprender(ahora)
        if ahora - self._ultima_poda >= DIA:
            self.podar(ahora)
        return nuevas

    def _procesar(self, c: dict, ahora: int, sol: float) -> int:
        prev = self.db.execute("SELECT max_mc, mc FROM pf_coins WHERE mint=?", (c["mint"],)).fetchone()
        if prev is not None and salto_imposible(prev[1], c["mc"]):
            return 0  # dato roto de la fuente (VIDA, AU79: ~1.000 M por horas): no se guarda
        if prev is None and (c["mc"] < MIN_MC_FOTO or not c.get("entra", True)
                         or (c.get("created_ts") and ahora - c["created_ts"] > MAX_EDAD_S)):
            return 0  # basura que nunca pasó por el radar; las que ya seguimos se siguen aunque caigan
        nuevas = 0
        narr = narrativas_de(c["symbol"], c["name"], {"description": c["description"]})
        if prev is None:
            self.db.execute("INSERT INTO pf_coins VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (c["mint"], c["symbol"], c["name"], c["creator"], c["created_ts"],
                             int(bool(c["twitter"])), int(bool(c["telegram"])), int(bool(c["website"])),
                             len(c["description"]), json.dumps(narr), ahora, int(c["complete"]), c["pool"],
                             c["mc"], ahora, c["mc"], ahora))
        else:
            nuevo_max = c["mc"] > (prev[0] or 0)
            self.db.execute("UPDATE pf_coins SET complete=?, pool=?, mc=?, mc_ts=?" +
                            (", max_mc=?, max_ts=?" if nuevo_max else "") + " WHERE mint=?",
                            (int(c["complete"]), c["pool"], c["mc"], ahora) +
                            ((c["mc"], ahora) if nuevo_max else ()) + (c["mint"],))
        if ahora - self._ultima_foto.get(c["mint"], 0) >= 240:
            self.db.execute("INSERT OR IGNORE INTO pf_fotos VALUES (?,?,?,?)",
                            (c["mint"], ahora, c["mc"], int(c["complete"])))
            self._ultima_foto[c["mint"]] = ahora
        self.db.execute("UPDATE radar SET max_mult=MAX(max_mult, ?/mc) WHERE mint=? AND maduro=0",
                        (c["mc"], c["mint"]))
        for nivel in NIVELES:
            if c["mc"] >= nivel and not self.db.execute(
                    "SELECT 1 FROM radar WHERE mint=? AND nivel=?", (c["mint"], nivel)).fetchone():
                if nivel < NIVELES[-1] and c["mc"] >= nivel * 3:
                    continue  # ya pasó de largo este nivel: no fingimos haberlo visto ahí
                nuevas += self.entrada(c, nivel, ahora, sol)
        self.actualizar_sombras(c, ahora, sol)
        self.actualizar_posiciones(c, ahora, sol)
        return nuevas

    def refrescar_olvidadas(self, ahora: int, sol: float, limite: int = 150) -> None:
        """Las monedas que mueren dejan de salir en el feed de pump.fun. Si no las buscamos una por una,
        sus sombras quedarían abiertas para siempre y solo cerrarían las ganadoras (sesgo de supervivencia)."""
        with self.lock:
            mints = [r[0] for r in self.db.execute(
                "SELECT p.mint FROM pf_coins p WHERE p.mc_ts<? AND (p.mint IN (SELECT mint FROM sombra WHERE "
                "estado='abierta' AND fuente='pf') OR p.mint IN (SELECT mint FROM pf_pos WHERE estado='abierta')) "
                "ORDER BY p.mc_ts LIMIT ?", (ahora - 1800, limite))]
        if self.gt and mints:
            mints = self._refrescar_gt(mints, ahora, sol)
        for m in mints:
            try:
                raw = self.http.get_json(f"{PF}/coins-v3/{m}", {}) or self.http.get_json(f"{PF}/coins/{m}", {})
            except Exception:  # noqa: BLE001
                raw = None
            c = self.normalizar(raw) if isinstance(raw, dict) else None
            with self.lock:
                if c:
                    self._procesar(c, ahora, sol)
                else:  # sin dato nuevo: el reloj sigue corriendo con el último precio conocido
                    fila = self.db.execute("SELECT mint, symbol, mc, complete, pool FROM pf_coins WHERE mint=?",
                                           (m,)).fetchone()
                    c = {"mint": fila[0], "symbol": fila[1], "mc": fila[2], "complete": fila[3], "pool": fila[4]}
                    self.actualizar_sombras(c, ahora, sol)
                    self.actualizar_posiciones(c, ahora, sol)
                self.db.commit()

    def _refrescar_gt(self, mints: list[str], ahora: int, sol: float) -> list[str]:
        """Market cap actual de hasta 30 monedas por llamada (sirve aunque la moneda se haya graduado).
        Devuelve las que GeckoTerminal no conoce, para intentarlas por pump.fun."""
        faltan = []
        for i in range(0, len(mints), 30):
            lote = mints[i:i + 30]
            try:
                j = self.gt.get_json(f"{GT}/networks/solana/tokens/multi/{','.join(lote)}", {"include": "top_pools"})
            except Exception:  # noqa: BLE001
                j = None
            dex_de, liq_de, act_de = {}, {}, {}
            for inc in (j or {}).get("included") or []:
                d = (((inc.get("relationships") or {}).get("dex") or {}).get("data") or {}).get("id")
                dex_de[inc.get("id")] = d
                ia = inc.get("attributes") or {}
                tx30 = (ia.get("transactions") or {}).get("m30")
                v30 = (ia.get("volume_usd") or {}).get("m30")
                if tx30 is not None and v30 is not None:
                    try:
                        act_de[inc.get("id")] = (int(tx30.get("buys") or 0) + int(tx30.get("sells") or 0), float(v30))
                    except (TypeError, ValueError, AttributeError):
                        pass
                try:
                    liq_de[inc.get("id")] = float((inc.get("attributes") or {}).get("reserve_in_usd"))
                except (TypeError, ValueError):
                    pass
            vistos = set()
            for it in (j or {}).get("data") or []:
                a = it.get("attributes") or {}
                m = a.get("address")
                try:
                    mc = float(a.get("market_cap_usd") or a.get("fdv_usd"))
                except (TypeError, ValueError):
                    continue
                if not 0 < mc <= MAX_MC:
                    continue
                pools = [p.get("id") for p in (((it.get("relationships") or {}).get("top_pools") or {})
                                              .get("data") or [])]
                with self.lock:
                    fila = self.db.execute("SELECT symbol, complete, pool, mc FROM pf_coins WHERE mint=?",
                                           (m,)).fetchone()
                    if not fila:
                        continue
                    if salto_imposible(fila[3], mc):
                        vistos.add(m)
                        continue
                    vistos.add(m)
                    completa = bool(fila[1]) or any(dex_de.get(p) == "pumpswap" for p in pools)
                    liqs = [liq_de[p] for p in pools if p in liq_de]
                    if completa and liqs and max(liqs) < MIN_LIQ_VIVA:
                        mc = min(mc, max(liqs))  # le vaciaron el pool: cuenta como muerta
                    c = {"mint": m, "symbol": fila[0], "mc": mc, "complete": completa, "pool": fila[2]}
                    acts = [act_de[p] for p in pools if p in act_de]
                    if acts:  # actividad de los últimos 30 min sumando sus pools
                        c["tx30"], c["v30"] = sum(a[0] for a in acts), sum(a[1] for a in acts)
                    self.db.execute("UPDATE pf_coins SET mc=?, mc_ts=?, complete=?, max_mc=MAX(max_mc, ?) WHERE mint=?",
                                    (mc, ahora, int(completa), mc, m))
                    self.db.execute("INSERT OR IGNORE INTO pf_fotos VALUES (?,?,?,?)", (m, ahora, mc, int(completa)))
                    self.db.execute("UPDATE radar SET max_mult=MAX(max_mult, ?/mc) WHERE mint=? AND maduro=0", (mc, m))
                    self.actualizar_sombras(c, ahora, sol)
                    self.actualizar_posiciones(c, ahora, sol)
                    self.db.commit()
            faltan += [m for m in lote if m not in vistos]
        return faltan

    def entrada(self, c: dict, nivel: int, ahora: int, sol: float) -> int:
        f = ficha(self.db, c, ahora)
        lift = self.patron.lift(vector(f, c["mc"]))
        señales = ["radar_base"]
        if lift is not None and lift >= 2.0:
            señales.append("patron")
        if f["creador_mejor"] >= 10:
            señales.append("creador_ganador")
        if f["twitter"] and (f["web"] or f["telegram"]):
            señales.append("con_redes")
        if nivel == NIVELES[0] or not self.db.execute("SELECT 1 FROM wallet_compras WHERE mint=?",
                                                       (c["mint"],)).fetchone():
            self.leer_compradores(c["mint"], ahora)
        f["wallets_ganadoras"] = self.db.execute(
            "SELECT COUNT(*) FROM wallet_compras wc JOIN wallets w ON w.wallet=wc.wallet "
            "WHERE wc.mint=? AND wc.ts<=? AND w.ganadora=1", (c["mint"], ahora)).fetchone()[0]
        if f["wallets_ganadoras"]:
            señales.append("wallet_ganadora")
        fase = "curva" if not c["complete"] else "graduada"
        cur = self.db.execute("INSERT OR IGNORE INTO radar (mint, symbol, nivel, ts, mc, fase, ficha, lift, señales) "
                              "VALUES (?,?,?,?,?,?,?,?,?)",
                              (c["mint"], c["symbol"], nivel, ahora, c["mc"], fase, json.dumps(f), lift,
                               json.dumps(señales)))
        if not cur.rowcount:
            return 0
        for s in señales:
            self.db.execute("INSERT INTO sombra (estrategia, fuente, mint, symbol, pool, ts, entrada, pico) "
                            "VALUES (?,?,?,?,?,?,?,?)", (f"{s}@{nivel // 1000}k", "pf", c["mint"], c["symbol"],
                                                         fase, ahora, c["mc"], c["mc"]))
        self.quizas_comprar(c, señales, nivel, fase, ahora, sol)
        if nivel == NIVELES[0] and es_pumpfun(c["mint"]) and c.get("created_ts") and f["edad_h"] < self.rn.max_edad_h:
            self.rn_abrir(c, fase, ahora, sol)
        return 1

    # ---- precio en vivo (2026-12-09, Juan: "¿por qué no en tiempo real las 3?")
    def pedir_en_vivo(self) -> None:
        """Las posiciones abiertas de la rápida y de la recién nacida que siguen en la curva de pump.fun reciben
        cada operación al instante por el canal de la cartera relámpago; la revisión cada 90 s queda de respaldo."""
        if not self.relampago:
            return
        with self.lock:
            rp = [r[0] for r in self.db.execute("SELECT mint FROM rapida_pos WHERE estado='abierta'")]
            rn = [r[0] for r in self.db.execute(
                "SELECT r.mint FROM rn_pos r LEFT JOIN pf_coins p ON p.mint=r.mint WHERE r.estado='abierta' "
                "AND COALESCE(p.complete, 0)=0")]
        self.relampago.observar("rapida", {m: self._vivo_rapida for m in rp})
        self.relampago.observar("recien_nacida", {m: self._vivo_rn for m in rn})

    @staticmethod
    def _mc_curva(vs: float, vt: float, sol: float) -> float:
        return vs / vt * 1e9 * sol  # monedas normales de 1.000 millones (las "mayhem" ya no entran)

    def _vivo_rapida(self, mint, vs, vt, t):
        sol = self._sol or 150.0
        with self.lock:
            fila = self.db.execute("SELECT p.pool, v.v5, v.b5, v.s5, v.u5 FROM rapida_pos p LEFT JOIN rapida_vigia v "
                                   "ON v.pool=p.pool WHERE p.mint=? AND p.estado='abierta'", (mint,)).fetchone()
            if not fila:
                return
            mc = self._mc_curva(vs, vt, sol)
            # el volumen de 5 min sigue viniendo de GeckoTerminal: aquí solo cambia el precio
            p = {"mc": mc, "v5": fila[1] or 0.0, "b5": fila[2] or 0, "s5": fila[3] or 0, "u5": fila[4] or 0,
                 "en_vivo": True}
            self.db.execute("UPDATE rapida_vigia SET mc=? WHERE pool=?", (mc, fila[0]))
            self.rapida.revisar(fila[0], p, int(t), sol)
            self.db.commit()

    def _vivo_rn(self, mint, vs, vt, t):
        sol = self._sol or 150.0
        with self.lock:
            c = {"mint": mint, "mc": self._mc_curva(vs, vt, sol), "complete": False}
            self.db.execute("UPDATE pf_coins SET mc=?, mc_ts=?, max_mc=MAX(max_mc, ?) WHERE mint=?",
                            (c["mc"], int(t), c["mc"], mint))
            self.rn_actualizar(c, int(t), sol)
            self.db.commit()

    # ---- cartera simulada "recién nacida" (10 SOL, 0,5 por moneda)
    def rn_caja(self) -> float:
        r = self.db.execute("SELECT v FROM rn_estado WHERE k='caja'").fetchone()
        if r is None:
            self.db.execute("INSERT INTO rn_estado VALUES ('caja', ?)", (self.rn.capital,))
            self.db.execute("INSERT OR IGNORE INTO rn_estado VALUES ('inicio', ?)", (time.time(),))
            self.db.execute("INSERT OR IGNORE INTO rn_estado VALUES ('etapa2', ?)", (time.time(),))
            return self.rn.capital
        if not self.db.execute("SELECT 1 FROM rn_estado WHERE k='etapa2'").fetchone():
            # plan A: empieza de nuevo con 10 SOL y solo compra en la curva; lo anterior queda como historial
            self.db.execute("UPDATE rn_estado SET v=? WHERE k='caja'", (self.rn.capital,))
            self.db.execute("INSERT INTO rn_estado VALUES ('etapa2', ?)", (time.time(),))
            self.db.execute("UPDATE rn_pos SET estado='cerrada', motivo='cierre etapa 1', ts_salida=? "
                            "WHERE estado='abierta'", (int(time.time()),))
            return self.rn.capital
        return r[0]

    def rn_desde(self) -> int:
        self.rn_caja()
        return int(self.db.execute("SELECT v FROM rn_estado WHERE k='etapa2'").fetchone()[0])

    def rn_abrir(self, c, fase, ahora, sol_usd):
        if c.get("complete") or fase != "curva":
            return  # 2026-12-10 (plan A): las 20 compradas recién graduadas se fueron a ~0 (rug al migrar)
        liq = c.get("liq")
        if (liq is not None and liq < self.rn.min_liq) or (liq is None and c.get("complete")):
            return  # precio sin dinero detrás: no se puede vender a ese precio
        if self.curvas and not c.get("complete"):
            d = self.curvas.leer([c["mint"]], sol_usd).get(c["mint"])
            if not d or (not d["completa"] and d["sol_real"] < self.rn.min_sol_real):
                return
        caja = self.rn_caja()
        if caja < self.rn.apuesta or self.db.execute("SELECT 1 FROM rn_pos WHERE mint=?", (c["mint"],)).fetchone():
            return
        costo = costo_ida_vuelta(fase, self.rn.apuesta * sol_usd, c["mc"], sol_usd) / 2
        entrada = c["mc"] * (1 + costo)
        self.db.execute("INSERT INTO rn_pos (mint, symbol, ts, sol, entrada, fase, pico) VALUES (?,?,?,?,?,?,?)",
                        (c["mint"], c["symbol"], ahora, self.rn.apuesta, entrada, fase, c["mc"]))
        self.db.execute("UPDATE rn_estado SET v=v-? WHERE k='caja'", (self.rn.apuesta,))

    def rn_actualizar(self, c, ahora, sol_usd):
        e = self.rn
        for pid, ts, sol, entrada, resto, cobrado, pico, mx, etapa in self.db.execute(
                "SELECT id, ts, sol, entrada, resto, cobrado, pico, max_mult, etapa FROM rn_pos "
                "WHERE estado='abierta' AND mint=?", (c["mint"],)).fetchall():
            m = c["mc"] / entrada
            pico, mx = max(pico, c["mc"]), max(mx, m)
            fase = "curva" if not c["complete"] else "graduada"
            neto = 1 - costo_ida_vuelta(fase, sol * resto * m * sol_usd, c["mc"], sol_usd) / 2
            vende, motivo, etapa_previa = 0.0, None, etapa
            if etapa == "inicial":
                if m >= 2:
                    vende, etapa = e.venta_2x, "loteria"
                elif m <= e.stop:
                    vende, motivo = resto, "stop"
                elif ahora - ts >= e.horas_sin_2x * 3600:
                    vende, motivo = resto, "sin duplicar en 72 h"
            else:
                if m <= e.muerta:
                    vende, motivo, neto = resto, "lotería perdida", 0.0
                elif mx >= e.loteria_trail_desde and c["mc"] <= pico * 0.5:
                    vende, motivo = resto, f"lotería cobrada (pico x{mx:.0f})"
                elif ahora - ts >= e.loteria_dias * DIA:
                    vende, motivo = resto, "lotería vencida (30 días)"
            quieta = c.get("tx30") is not None and (c["tx30"] < e.quieta_tx or c.get("v30", 0) < e.quieta_usd)
            if quieta and not motivo and etapa_previa == etapa and ahora - ts >= e.quieta_min * 60:
                vende, motivo = resto, f"sin actividad ({c['tx30']} operaciones en 30 min)"
            if vende:
                cobro = sol * vende * m * neto
                cobrado += cobro
                resto -= vende
                self.db.execute("UPDATE rn_estado SET v=v+? WHERE k='caja'", (cobro,))
            if motivo or resto <= 1e-9:
                self.db.execute("UPDATE rn_pos SET resto=0, cobrado=?, pico=?, max_mult=?, etapa=?, estado='cerrada', "
                                "ts_salida=?, motivo=? WHERE id=?", (cobrado, pico, mx, etapa, ahora, motivo, pid))
            else:
                self.db.execute("UPDATE rn_pos SET resto=?, cobrado=?, pico=?, max_mult=?, etapa=? WHERE id=?",
                                (resto, cobrado, pico, mx, etapa, pid))

    def rn_estado_json(self) -> dict:
        caja = self.rn_caja()
        abiertas = []
        valor = 0.0
        for sym, ts, sol, entrada, resto, cobrado, mx, etapa, mc in self.db.execute(
                "SELECT r.symbol, r.ts, r.sol, r.entrada, r.resto, r.cobrado, r.max_mult, r.etapa, p.mc FROM rn_pos r "
                "LEFT JOIN pf_coins p ON p.mint=r.mint WHERE r.estado='abierta' ORDER BY r.ts DESC").fetchall():
            v = sol * resto * ((mc or entrada) / entrada)
            valor += v
            abiertas.append({"symbol": sym, "ts": ts, "valor": v, "cobrado": cobrado, "max_mult": mx, "etapa": etapa})
        desde = self.rn_desde()
        cerr = self.db.execute("SELECT COUNT(*), SUM(cobrado>sol), SUM(cobrado), SUM(sol), MAX(max_mult) "
                               "FROM rn_pos WHERE estado='cerrada' AND ts>=?", (desde,)).fetchone()
        ult = [dict(zip(("symbol", "ts_salida", "sol", "cobrado", "max_mult", "motivo"), r)) for r in self.db.execute(
            "SELECT symbol, ts_salida, sol, cobrado, max_mult, motivo FROM rn_pos WHERE estado='cerrada' AND ts>=? "
            "ORDER BY ts_salida DESC LIMIT 20", (desde,))]
        return {"capital_ini": self.rn.capital, "caja": caja, "valor_abiertas": valor, "total": caja + valor,
                "abiertas": abiertas, "cerradas": cerr[0] or 0, "ganadoras": cerr[1] or 0,
                "cobrado": cerr[2] or 0.0, "invertido_cerradas": cerr[3] or 0.0, "mejor_mult": cerr[4] or 0.0,
                "ultimas": ult, "desde": desde, "solo_curva": True}

    def leer_compradores(self, mint: str, ahora: int, limite: int = 200) -> int:
        """Compras públicas de la moneda (wallet, hora, SOL). Solo cuentan las anteriores a `ahora`."""
        try:
            j = self.http.get_json(f"{PF}/trades/all/{mint}", {"limit": min(limite, 100), "offset": 0,
                                                                "minimumSize": 0})
        except Exception:  # noqa: BLE001
            j = None
        if not (isinstance(j, list) and j):
            return self.compradores_gt(mint, ahora)
        n = 0
        for t in j if isinstance(j, list) else []:
            if not t.get("is_buy") or not t.get("user"):
                continue
            ts = int(t.get("timestamp") or 0)
            ts = ts // 1000 if ts > 1e11 else ts
            if ts and ts <= ahora:
                sol = float(t.get("sol_amount") or 0) / 1e9
                n += self.db.execute("INSERT OR IGNORE INTO wallet_compras VALUES (?,?,?,?,1)",
                                     (t["user"], mint, ts, sol)).rowcount
        return n

    def compradores_gt(self, mint: str, ahora: int) -> int:
        """Respaldo: compras de las últimas 24 h del pool en GeckoTerminal (máx. 3 por ciclo: cuesta 6 s cada una)."""
        if not self.gt or self._trades_gt_ciclo >= 3:
            return 0
        fila = self.db.execute("SELECT pool FROM pf_coins WHERE mint=?", (mint,)).fetchone()
        if not fila or not fila[0]:
            return 0
        self._trades_gt_ciclo += 1
        try:
            j = self.gt.get_json(f"{GT}/networks/solana/pools/{fila[0]}/trades", {})
        except Exception:  # noqa: BLE001
            return 0
        sol_usd = (self.bot.get("sol_usd", 0.0) if self.bot else 0.0) or 150.0
        n = 0
        for it in (j or {}).get("data") or []:
            a = it.get("attributes") or {}
            if a.get("kind") != "buy" or not a.get("tx_from_address"):
                continue
            try:
                ts = calendar.timegm(time.strptime(a["block_timestamp"][:19], "%Y-%m-%dT%H:%M:%S"))
                usd = float(a.get("volume_in_usd") or 0)
            except (KeyError, ValueError, TypeError):
                continue
            if ts <= ahora:
                n += self.db.execute("INSERT OR IGNORE INTO wallet_compras VALUES (?,?,?,?,1)",
                                     (a["tx_from_address"], mint, ts, usd / sol_usd)).rowcount
        return n

    def puntuar_wallets(self, ahora: int) -> None:
        """Aciertos por wallet en monedas YA etiquetadas, en orden de tiempo (racha = aciertos seguidos)."""
        hist: dict[str, list[tuple[int, int]]] = {}
        for wallet, ts, gano in self.db.execute(
                "SELECT wc.wallet, wc.ts, MAX(r.max_mult>=10) FROM wallet_compras wc JOIN radar r ON r.mint=wc.mint "
                "JOIN pf_coins p ON p.mint=wc.mint WHERE r.maduro=1 AND r.nivel=? AND wc.ts<=r.ts "
                "AND wc.wallet<>p.creator GROUP BY wc.wallet, wc.mint", (NIVELES[0],)):
            hist.setdefault(wallet, []).append((ts, gano))
        self.db.execute("DELETE FROM wallets")
        for w, xs in hist.items():
            xs.sort()
            racha = mejor = 0
            for _, g in xs:
                racha = racha + 1 if g else 0
                mejor = max(mejor, racha)
            aciertos = sum(g for _, g in xs)
            tasa = aciertos / len(xs)
            gan = int(len(xs) >= 3 and tasa >= 0.4 and mejor >= 2)
            if aciertos or len(xs) >= 3:
                self.db.execute("INSERT INTO wallets VALUES (?,?,?,?,?,?,?,?)",
                                (w, len(xs), aciertos, racha, mejor, tasa, gan, ahora))

    def actualizar_sombras(self, c: dict, ahora: int, sol: float) -> None:
        for sid, ts, entrada, pico, resto, cobrado, txs, fase in self.db.execute(
                "SELECT id, ts, entrada, pico, resto, cobrado, txs, pool FROM sombra "
                "WHERE estado='abierta' AND fuente='pf' AND mint=?", (c["mint"],)).fetchall():
            pico, resto, cobrado, txs, motivo = avanzar(entrada, pico, resto, cobrado, txs, c["mc"], ahora - ts, self.esc)
            if motivo:
                ret = cobrado - 1 - costo_ida_vuelta(fase, 10.0, entrada, sol) - (txs - 2) * 0.10 / 10
                self.db.execute("UPDATE sombra SET pico=?, resto=0, cobrado=?, txs=?, estado='cerrada', ts_salida=?, "
                                "ret=?, motivo=? WHERE id=?", (pico, cobrado, txs, ahora, ret, motivo, sid))
            else:
                self.db.execute("UPDATE sombra SET pico=?, resto=?, cobrado=?, txs=? WHERE id=?",
                                (pico, resto, cobrado, txs, sid))

    # ---- sombras de las estrategias por hora del bot (precios de GeckoTerminal)
    def sombra_gt(self, estrategia: str, mint: str, symbol: str, pool: str, precio: float, ahora: int) -> None:
        with self.lock:
            if self.db.execute("SELECT 1 FROM sombra WHERE estrategia=? AND mint=? AND ts>?",
                               (estrategia, mint, ahora - DIA)).fetchone():
                return
            self.db.execute("INSERT INTO sombra (estrategia, fuente, mint, symbol, pool, ts, entrada, pico) "
                            "VALUES (?,?,?,?,?,?,?,?)", (estrategia, "gt", mint, symbol, pool, ahora, precio, precio))
            self.db.commit()

    def pools_sombra_gt(self) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT DISTINCT pool FROM sombra WHERE estado='abierta' AND fuente='gt'")]

    def cerrar_sombras_gt(self, precios: dict, ahora: int, tp: float = 3.0, sl: float = 0.35, horas: int = 72) -> None:
        """Misma salida que la estrategia en vivo (fija), con costos de un pool x·y=k y 10 USD nominales."""
        with self.lock:
            for sid, pool, ts, entrada in self.db.execute(
                    "SELECT id, pool, ts, entrada FROM sombra WHERE estado='abierta' AND fuente='gt'").fetchall():
                p = (precios.get(pool) or (0, 0))[0]
                if p <= 0 or entrada <= 0:
                    continue
                m = p / entrada
                motivo = "toma de ganancia" if m >= 1 + tp else "stop" if m <= 1 - sl else \
                    "tiempo" if ahora - ts >= horas * 3600 else None
                if motivo:
                    ret = m * (1 - 0.005) ** 2 * (1 - 0.0025) ** 2 - 1 - 0.02
                    self.db.execute("UPDATE sombra SET estado='cerrada', ts_salida=?, ret=?, motivo=?, cobrado=? "
                                    "WHERE id=?", (ahora, ret, motivo, m, sid))
            self.db.commit()

    # ---- capital de papel (solo señales ACTIVAS)
    def estado_señal(self, estrategia: str) -> str | None:
        with self.lock:
            r = self.db.execute("SELECT estado FROM señal_estado WHERE estrategia=?", (estrategia,)).fetchone()
        return r[0] if r else None

    def activas(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT estrategia FROM señal_estado WHERE estado='activa'")}

    def quizas_comprar(self, c, señales, nivel, fase, ahora, sol):
        if not self.bot or self.bot.get("pausado", False):
            return
        act = self.activas()
        disparan = [s for s in señales if s != "radar_base" and f"{s}@{nivel // 1000}k" in act]
        if not disparan:
            return
        abiertas = self.db.execute("SELECT COUNT(*) FROM pf_pos WHERE estado='abierta'").fetchone()[0]
        if abiertas >= 6 or self.db.execute("SELECT 1 FROM pf_pos WHERE mint=? AND estado='abierta'",
                                            (c["mint"],)).fetchone():
            return
        usd = min(0.03 * self.bot.equity(), self.bot.caja())
        if usd < 1:
            return
        costo = costo_ida_vuelta(fase, usd, c["mc"], sol) / 2
        entrada = c["mc"] * (1 + costo)  # el market cap "efectivo" al que compramos
        self.db.execute("INSERT INTO pf_pos (mint, symbol, ts, usd, entrada, pico, señales) VALUES (?,?,?,?,?,?,?)",
                        (c["mint"], c["symbol"], ahora, usd, entrada, entrada, json.dumps(disparan)))
        self.bot.sumar_caja(-usd)
        self.bot.evento("COMPRA", f"{c['symbol']} ({fase}, pump.fun): {usd:.2f} USD a {c['mc']:,.0f} de market cap "
                                  f"({', '.join(disparan)})")

    def actualizar_posiciones(self, c, ahora, sol):
        self.rn_actualizar(c, ahora, sol)
        self.narr.actualizar(c, ahora, sol)
        for pid, ts, usd, entrada, pico, resto, cobrado_usd in self.db.execute(
                "SELECT id, ts, usd, entrada, pico, resto, cobrado_usd FROM pf_pos WHERE estado='abierta' AND mint=?",
                (c["mint"],)).fetchall():
            cob_mult = cobrado_usd / usd
            resto0 = resto
            pico, resto, cob_mult, _, motivo = avanzar(entrada, pico, resto, cob_mult, 2, c["mc"], ahora - ts, self.esc)
            fase = "curva" if not c["complete"] else "graduada"
            costo_salida = costo_ida_vuelta(fase, usd, c["mc"], sol) / 2
            nuevo_cobro = (cob_mult * usd - cobrado_usd) * (1 - costo_salida)
            if self.bot and nuevo_cobro > 0:
                self.bot.sumar_caja(nuevo_cobro)
            if motivo:
                self.db.execute("UPDATE pf_pos SET pico=?, resto=0, cobrado_usd=?, estado='cerrada', ts_salida=?, "
                                "motivo=? WHERE id=?", (pico, cobrado_usd + max(nuevo_cobro, 0), ahora, motivo, pid))
                if self.bot:
                    self.bot.evento("VENTA", f"{c['symbol']} (pump.fun): {motivo}, "
                                             f"{cobrado_usd + max(nuevo_cobro, 0):.2f} USD de {usd:.2f}")
            elif resto != resto0 or pico:
                self.db.execute("UPDATE pf_pos SET pico=?, resto=?, cobrado_usd=? WHERE id=?",
                                (pico, resto, cobrado_usd + max(nuevo_cobro, 0), pid))

    def valor_posiciones(self) -> float:
        with self.lock:
            return self._valor_posiciones()

    def _valor_posiciones(self) -> float:
        tot = 0.0
        for mint, usd, entrada, resto in self.db.execute(
                "SELECT mint, usd, entrada, resto FROM pf_pos WHERE estado='abierta'").fetchall():
            mc = self.db.execute("SELECT mc FROM pf_coins WHERE mint=?", (mint,)).fetchone()
            tot += usd * resto * ((mc[0] / entrada) if mc else 1.0) * 0.97
        return tot

    # ---- autopsia, patrón y crédito (cada hora)
    def aprender(self, ahora: int) -> None:
        with self.lock:
            for rid, mint, ts, mc, nivel in self.db.execute(
                    "SELECT id, mint, ts, mc, nivel FROM radar WHERE maduro=0 AND ts<=?", (ahora - MADURA_S,)).fetchall():
                mx = self.db.execute("SELECT MAX(mc) FROM pf_fotos WHERE mint=? AND ts>=?", (mint, ts)).fetchone()[0]
                mult = max((mx or mc) / mc, self.db.execute("SELECT max_mult FROM radar WHERE id=?", (rid,)).fetchone()[0])
                ult = self.db.execute("SELECT mc FROM pf_coins WHERE mint=?", (mint,)).fetchone()
                vaciado = ult and ult[0] < MIN_LIQ_VIVA and not es_pumpfun(mint)
                if vaciado:  # token de afuera al que le sacaron el pool: el pico no se podía cobrar
                    mult, et = min(mult, 1.0), "muerta"
                elif mult >= 100:
                    et = "x100"
                elif mult >= 10:
                    et = "x10"
                elif mult >= 3:
                    et = "x3"
                elif ult and ult[0] <= 0.1 * mc:
                    et = "muerta"
                else:
                    et = "lateral"
                self.db.execute("UPDATE radar SET maduro=1, max_mult=?, etiqueta=? WHERE id=?", (mult, et, rid))
            self.puntuar_wallets(ahora)
            filas = [(rid, vector(json.loads(f), mc), int(mm >= 10)) for rid, f, mc, mm in self.db.execute(
                "SELECT id, ficha, mc, max_mult FROM radar WHERE maduro=1")]
            self.patron.entrenar(filas)
            for est, n, media, acierto in self.db.execute(
                    "SELECT estrategia, COUNT(*), AVG(ret), AVG(ret>0) FROM sombra WHERE estado='cerrada' "
                    "AND ts>=? GROUP BY estrategia", (ahora - 30 * DIA,)).fetchall():
                nivel = est.split("@")[-1] if "@" in est else ""
                base = self.db.execute("SELECT AVG(ret) FROM sombra WHERE estado='cerrada' AND estrategia=? AND ts>=?",
                                       (f"radar_base@{nivel}", ahora - 30 * DIA)).fetchone()[0] if nivel else None
                if n < 30:
                    estado = "prueba"
                elif media > 0 and (base is None or est.startswith("radar_base") or media > base):
                    estado = "activa" if not est.startswith("radar_base") else "referencia"
                else:
                    estado = "apagada"
                self.db.execute("INSERT OR REPLACE INTO señal_estado VALUES (?,?,?,?,?,?)",
                                (est, estado, n, media, acierto, ahora))
            self.db.commit()
        self._ultimo_aprendizaje = ahora

    def podar(self, ahora: int) -> None:
        with self.lock:
            self.db.execute("DELETE FROM pf_fotos WHERE ts < ? AND mint NOT IN "
                            "(SELECT mint FROM radar WHERE maduro=0)", (ahora - 10 * DIA,))
            self.db.execute("DELETE FROM pf_coins WHERE visto_ts < ? AND mint NOT IN (SELECT mint FROM radar)",
                            (ahora - 30 * DIA,))
            # compras de wallets: solo las de monedas del radar y de wallets que aún pueden puntuar
            self.db.execute("DELETE FROM wallet_compras WHERE ts < ? AND wallet NOT IN "
                            "(SELECT wallet FROM wallets WHERE aciertos > 0)", (ahora - 45 * DIA,))
            self.db.commit()
            self.db.execute("VACUUM")
        self._ultima_poda = ahora

    def correr(self, parar: threading.Event | None = None):
        parar = parar or threading.Event()
        while not parar.is_set():
            try:
                n = self.ciclo()
                if n and self.bot:
                    self.bot.evento("RADAR", f"{n} monedas entraron al radar")
            except Exception as e:  # noqa: BLE001
                if self.bot:
                    self.bot.evento("ERROR", f"radar: {type(e).__name__}: {e}")
            parar.wait(self.pausa_s)

    # ---- para el visor
    def estado_json(self, ahora: int | None = None) -> dict:
        with self.lock:  # el visor lo llama desde otro hilo
            return self._estado_json(ahora or int(time.time()))

    def _estado_json(self, ahora: int) -> dict:
        q = lambda sql, *a: self.db.execute(sql, a).fetchall()  # noqa: E731
        radar = [dict(zip(("symbol", "nivel", "ts", "mc", "fase", "lift", "señales", "max_mult", "etiqueta", "mint"), r))
                 for r in q("SELECT symbol, nivel, ts, mc, fase, lift, señales, max_mult, etiqueta, mint FROM radar "
                            "ORDER BY ts DESC LIMIT 60")]
        escapados = []
        for yo, symbol, nivel, ts, mc, fase, mm, ficha_txt, mint in q(
                "SELECT id, symbol, nivel, ts, mc, fase, max_mult, ficha, mint FROM radar WHERE max_mult>=10 AND ts>=? "
                "ORDER BY max_mult DESC LIMIT 20", ahora - 14 * DIA):
            compro = bool(q("SELECT 1 FROM pf_pos WHERE mint=?", mint))
            f = json.loads(ficha_txt)
            gemelos = []
            if self.patron.X:
                for _, rid, y in self.patron.vecinos(vector(f, mc), 6):
                    r = q("SELECT symbol, max_mult FROM radar WHERE id=? AND mint<>?", rid, mint)
                    if r:
                        gemelos.append(f"{r[0][0]} x{r[0][1]:.1f}")
                gemelos = gemelos[:5]
            escapados.append({"symbol": symbol, "nivel": nivel, "ts": ts, "mc": mc, "fase": fase,
                              "max_mult": mm, "compro": compro, "ficha": f, "gemelos": gemelos})
        señales = [dict(zip(("estrategia", "estado", "n", "media", "acierto"), r))
                   for r in q("SELECT estrategia, estado, n, media, acierto FROM señal_estado ORDER BY estrategia")]
        abiertas_s = q("SELECT estrategia, COUNT(*) FROM sombra WHERE estado='abierta' GROUP BY estrategia")
        pos = [dict(zip(("symbol", "ts", "usd", "entrada", "resto", "cobrado_usd", "estado", "motivo", "señales"), r))
               for r in q("SELECT symbol, ts, usd, entrada, resto, cobrado_usd, estado, motivo, señales FROM pf_pos "
                          "ORDER BY ts DESC LIMIT 40")]
        tot = q("SELECT COUNT(*), SUM(maduro), SUM(max_mult>=10 AND maduro=1) FROM radar")[0]
        wallets = [dict(zip(("wallet", "monedas", "aciertos", "racha", "mejor_racha", "tasa", "ganadora"), r))
                   for r in q("SELECT wallet, monedas, aciertos, racha, mejor_racha, tasa, ganadora FROM wallets "
                              "WHERE monedas>=2 ORDER BY ganadora DESC, aciertos DESC, tasa DESC LIMIT 25")]
        return {"radar": radar, "escapados": escapados, "wallets": wallets,
                "wallets_ganadoras": q("SELECT COUNT(*) FROM wallets WHERE ganadora=1")[0][0], "señales": señales, "sombras_abiertas": dict(abiertas_s),
                "pf_posiciones": pos, "monedas_vistas": q("SELECT COUNT(*) FROM pf_coins")[0][0],
                "entradas": tot[0], "maduras": tot[1] or 0, "ganadoras": tot[2] or 0,
                "patron_listo": len(self.patron.X) >= 100 and sum(self.patron.y) >= 5,
                "recien_nacida": self.rn_estado_json(), "rapida": self.rapida.estado_json(),
                "narrativa": self.narr.estado_json()}
