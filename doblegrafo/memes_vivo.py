"""Bot de memecoins en tiempo real (Solana) con visor web local.

Estrategia: la del torneo que dio x13 fuera de muestra (universo con top 10 holders
≤ 70 %): MOMENTUM (subida ≥ 15 % en 6 h con volumen ≥ 2× su media de 72 h) sobre el
grafo de narrativas, salida fija (+300 % / −35 % / 72 h), 25 % del capital por
operación, máximo 4 posiciones, enfriamiento de 24 h por token. Ojo: esa cifra viene
de tokens sobrevivientes y NO está validada sin sesgo.

Modos:
- `papel` (por defecto): 1 SOL simulado con precios reales de GeckoTerminal y los
  mismos costos del backtest. No toca ninguna wallet.
- `real`: APAGADO por defecto. Solo se activa si existe `real.json` en la carpeta del
  bot con `"activar": true`, la frase de confirmación exacta y la ruta a TU keypair
  (archivo local). La llave privada nunca sale del PC ni entra al repo. Compra y vende
  vía Jupiter (lite-api.jup.ag) y firma localmente (requiere `pip install solders`).
  Límite duro: nunca opera más de `max_sol` (1 SOL por defecto) y se pausa solo si
  pierde más de `max_perdida_dia` en el día.

Uso:
    python -m doblegrafo.memes_vivo correr            # bot + recolector + visor en http://127.0.0.1:8787
    python -m doblegrafo.memes_vivo instalar-inicio   # arranca solo al encender el PC (Windows)
    python -m doblegrafo.memes_vivo quitar-inicio
    python -m doblegrafo.memes_vivo plantilla-real    # crea real.json de ejemplo (apagado)
"""
from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .memes import Costos, Grafo, Umbrales, armar_mercado, filtro_antirug, narrativas_de
from .memes_datos import GT, Http, data_dir, descargar_info_tokens, parse_pool, es_memecoin_candidato, \
    recolectar, _f

SOL_MINT = "So11111111111111111111111111111111111111112"
JUP = "https://lite-api.jup.ag/swap/v1"
FRASE = "ENTIENDO QUE PUEDO PERDER TODO"
log = logging.getLogger("memes_vivo")

SCHEMA = """
CREATE TABLE IF NOT EXISTS estado (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS posiciones (
    id INTEGER PRIMARY KEY, modo TEXT, mint TEXT, pool TEXT, symbol TEXT, narrativas TEXT, señales TEXT,
    abierta_ts INTEGER, usd REAL, precio_entrada REAL, cantidad REAL, estado TEXT DEFAULT 'abierta',
    cerrada_ts INTEGER, precio_salida REAL, usd_salida REAL, motivo TEXT, tx_compra TEXT, tx_venta TEXT
);
CREATE TABLE IF NOT EXISTS equity (ts INTEGER PRIMARY KEY, usd REAL, sol_usd REAL, sol REAL);
CREATE TABLE IF NOT EXISTS senales (ts INTEGER, mint TEXT, symbol TEXT, señales TEXT, actuo INTEGER);
CREATE TABLE IF NOT EXISTS eventos (ts INTEGER, nivel TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS vigilados (mint TEXT PRIMARY KEY, pool TEXT, symbol TEXT, narrativas TEXT,
    liq REAL, vol24 REAL, antirug TEXT, visto_ts INTEGER);
"""


class Config:
    def __init__(self, **kw):
        self.capital_sol = kw.get("capital_sol", 1.0)
        self.frac = kw.get("frac", 0.10)  # un salto como −47 % en 11 min pesa menos
        self.max_pos = kw.get("max_pos", 4)
        self.tp = kw.get("tp", 3.0)
        self.sl = kw.get("sl", 0.35)
        self.horas = kw.get("horas", 72)
        self.max_top10 = kw.get("max_top10", 70.0)
        self.min_liq = kw.get("min_liq", 30_000.0)
        self.vigilar = kw.get("vigilar", 40)          # tokens con velas por hora
        self.comprar_momentum = kw.get("comprar_momentum", False)  # 2026-12-08: Juan lo apagó; sigue en sombra
        self.tick_min = kw.get("tick_min", 1)         # revisar precios de posiciones (minutos)
        self.recolector = kw.get("recolector", True)
        self.puerto = kw.get("puerto", 8787)


# ================================================================ modo real (apagado por defecto)
class Real:
    """Ejecución real vía Jupiter. Solo se construye si real.json lo permite explícitamente."""

    def __init__(self, cfg: dict, http: Http):
        if not cfg.get("activar") or cfg.get("confirmacion") != FRASE:
            raise ValueError("modo real no activado")
        from solders.keypair import Keypair  # noqa: import local, solo en modo real
        ruta = Path(cfg["keypair"]).expanduser()
        self.kp = Keypair.from_bytes(bytes(json.loads(ruta.read_text())))
        self.pub = str(self.kp.pubkey())
        self.rpc = cfg.get("rpc", "https://api.mainnet-beta.solana.com")
        self.max_sol = float(cfg.get("max_sol", 1.0))
        self.slippage_bps = int(cfg.get("slippage_bps", 300))
        self.max_prioridad = int(cfg.get("max_prioridad_lamports", 500_000))
        self.max_perdida_dia = float(cfg.get("max_perdida_dia", 0.3))
        self.http = http

    def _rpc(self, metodo, params):
        j = self.http.get_json(self.rpc, data={"jsonrpc": "2.0", "id": 1, "method": metodo, "params": params})
        if j and j.get("error"):
            raise RuntimeError(f"RPC {metodo}: {j['error']}")
        return (j or {}).get("result")

    def saldo_sol(self) -> float:
        return (self._rpc("getBalance", [self.pub]) or {}).get("value", 0) / 1e9

    def saldo_token(self, mint: str) -> tuple[int, float]:
        r = self._rpc("getTokenAccountsByOwner", [self.pub, {"mint": mint}, {"encoding": "jsonParsed"}]) or {}
        raw, ui = 0, 0.0
        for acc in r.get("value", []):
            ta = acc["account"]["data"]["parsed"]["info"]["tokenAmount"]
            raw += int(ta["amount"]); ui += float(ta.get("uiAmount") or 0)
        return raw, ui

    def swap(self, entrada: str, salida: str, cantidad_raw: int) -> tuple[str, int]:
        from solders.transaction import VersionedTransaction
        q = self.http.get_json(f"{JUP}/quote", {"inputMint": entrada, "outputMint": salida,
                                                "amount": cantidad_raw, "slippageBps": self.slippage_bps})
        if not q or "outAmount" not in q:
            raise RuntimeError(f"sin cotización de Jupiter: {q}")
        s = self.http.get_json(f"{JUP}/swap", data={
            "quoteResponse": q, "userPublicKey": self.pub, "wrapAndUnwrapSol": True,
            "dynamicComputeUnitLimit": True,
            "prioritizationFeeLamports": {"priorityLevelWithMaxLamports": {
                "maxLamports": self.max_prioridad, "priorityLevel": "high"}}})
        tx = VersionedTransaction.from_bytes(base64.b64decode(s["swapTransaction"]))
        firmada = VersionedTransaction(tx.message, [self.kp])
        sig = self._rpc("sendTransaction", [base64.b64encode(bytes(firmada)).decode(),
                                            {"encoding": "base64", "maxRetries": 3}])
        for _ in range(40):
            time.sleep(1.5)
            st = (self._rpc("getSignatureStatuses", [[sig]]) or {}).get("value", [None])[0]
            if st and st.get("err"):
                raise RuntimeError(f"transacción falló: {st['err']}")
            if st and st.get("confirmationStatus") in ("confirmed", "finalized"):
                return sig, int(q["outAmount"])
        raise RuntimeError(f"sin confirmar: {sig}")


# ================================================================ bot
class Bot:
    def __init__(self, carpeta: Path, cfg: Config, http: Http | None = None):
        self.dir = carpeta
        self.cfg = cfg
        self.http = http or Http()
        self.cost = Costos()
        self.db = sqlite3.connect(carpeta / "bot.db", check_same_thread=False)
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()
        self.info_cache: dict[str, dict] = {}
        self.real: Real | None = None
        rj = carpeta / "real.json"
        if rj.exists():
            try:
                self.real = Real(json.loads(rj.read_text(encoding="utf-8")), self.http)
                self.evento("AVISO", f"MODO REAL ACTIVO con la wallet {self.real.pub[:6]}…, máx. {self.real.max_sol} SOL")
            except ValueError:
                pass
            except Exception as e:  # noqa: BLE001
                self.evento("ERROR", f"real.json inválido, sigo en papel: {e}")
        self.modo = "real" if self.real else "papel"
        self.radar = None  # memes_radar.Radar, si corre (sombras, pump.fun, wallets)
        self.relampago = None  # memes_relampago.Relampago: cartera en papel en tiempo real

    # ---- estado
    def get(self, k, d=None):
        r = self.db.execute("SELECT v FROM estado WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else d

    def put(self, k, v):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO estado VALUES (?,?)", (k, json.dumps(v)))
            self.db.commit()

    def evento(self, nivel, msg):
        log.info("%s %s", nivel, msg)
        with self.lock:
            self.db.execute("INSERT INTO eventos VALUES (?,?,?)", (int(time.time()), nivel, msg))
            self.db.execute("DELETE FROM eventos WHERE rowid IN (SELECT rowid FROM eventos ORDER BY ts DESC LIMIT -1 OFFSET 500)")
            self.db.commit()

    # ---- precios
    def precio_sol(self) -> float:
        j = self.http.get_json(f"{GT}/simple/networks/solana/token_price/{SOL_MINT}")
        p = _f((((j or {}).get("data") or {}).get("attributes") or {}).get("token_prices", {}).get(SOL_MINT))
        if p:
            self.put("sol_usd", p)
        return p or self.get("sol_usd", 0.0)

    def precios_pools(self, pools: list[str]) -> dict[str, tuple[float, float]]:
        out = {}
        for i in range(0, len(pools), 30):
            j = self.http.get_json(f"{GT}/networks/solana/pools/multi/{','.join(pools[i:i + 30])}")
            for it in (j or {}).get("data") or []:
                a = it.get("attributes", {})
                out[a.get("address")] = (_f(a.get("base_token_price_usd")) or 0.0, _f(a.get("reserve_in_usd")) or 0.0)
        return out

    def caja(self) -> float:
        return self.get("caja_usd", 0.0)

    def sumar_caja(self, d: float) -> None:
        """Bot y radar mueven la caja desde hilos distintos: leer y escribir de una vez."""
        with self.lock:
            v = self.get("caja_usd", 0.0) + d
            self.db.execute("INSERT OR REPLACE INTO estado VALUES (?,?)", ("caja_usd", json.dumps(v)))
            self.db.commit()

    def iniciar_capital(self):
        if self.get("caja_usd") is None:
            sol = self.precio_sol()
            if not sol:
                raise RuntimeError("no pude leer el precio de SOL")
            usd = self.cfg.capital_sol * sol
            if self.real:
                usd = min(usd, max(0.0, min(self.real.saldo_sol() - 0.02, self.real.max_sol)) * sol)
            self.put("caja_usd", usd)
            self.put("capital_ini_usd", usd)
            self.put("capital_ini_sol", usd / sol)
            self.put("inicio_ts", int(time.time()))
            self.evento("INFO", f"Arranca en modo {self.modo} con {usd / sol:.3f} SOL ({usd:.2f} USD)")

    def abiertas(self):
        return self.db.execute("SELECT id, mint, pool, symbol, abierta_ts, usd, precio_entrada, cantidad FROM posiciones "
                               "WHERE estado='abierta'").fetchall()

    # ---- universo y señales (cada hora)
    def refrescar_y_buscar(self):
        vistos = {}
        fuentes = [("networks/solana/pools", {"sort": "h24_volume_usd_desc"}, 3),
                   ("networks/solana/trending_pools", {"duration": "6h"}, 2),
                   ("networks/solana/dexes/pumpswap/pools", {"sort": "h24_volume_usd_desc"}, 2)]
        for ruta, params, pags in fuentes:
            for page in range(1, pags + 1):
                try:
                    j = self.http.get_json(f"{GT}/{ruta}", {**params, "page": page})
                except urllib.error.HTTPError:
                    break
                for it in (j or {}).get("data") or []:
                    p = parse_pool(it)
                    if p and es_memecoin_candidato(p) and (p.liquidity_usd or 0) >= self.cfg.min_liq:
                        if p.mint not in vistos or (p.liquidity_usd or 0) > (vistos[p.mint].liquidity_usd or 0):
                            vistos[p.mint] = p
        pools = sorted(vistos.values(), key=lambda p: -(p.volume_24h or 0))[:self.cfg.vigilar]
        nuevos = [p.mint for p in pools if p.mint not in self.info_cache]
        if nuevos:
            self.info_cache.update(descargar_info_tokens(self.http, nuevos))
        universo, velas = [], {}
        ahora_h = int(time.time()) // 3600 * 3600
        for p in pools:
            j = self.http.get_json(f"{GT}/networks/solana/pools/{p.pool}/ohlcv/hour",
                                   {"aggregate": 1, "limit": 120, "currency": "usd", "token": "base"})
            lista = ((((j or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list")) or []
            filas = sorted([[int(r[0])] + [float(x) for x in r[1:6]] for r in lista if int(r[0]) < ahora_h])
            if len(filas) >= 80:
                velas[p.pool] = filas
                universo.append({"mint": p.mint, "pool": p.pool, "symbol": p.symbol, "name": p.name,
                                 "liquidity_usd": p.liquidity_usd})
        with self.lock:
            self.db.execute("DELETE FROM vigilados")
            for p in pools:
                info = self.info_cache.get(p.mint, {})
                self.db.execute("INSERT OR REPLACE INTO vigilados VALUES (?,?,?,?,?,?,?,?)",
                                (p.mint, p.pool, p.symbol, json.dumps(narrativas_de(p.symbol, p.name, info)),
                                 p.liquidity_usd, p.volume_24h, "pocas velas (<80 h)", int(time.time())))
            self.db.commit()
        if not velas:
            self.evento("AVISO", "sin velas suficientes este ciclo")
            return
        m = armar_mercado(universo, velas, self.info_cache, min_horas=80)
        g = Grafo(m)
        u = Umbrales()
        abiertas = {r[1] for r in self.abiertas()}
        enfriados = {r[0] for r in self.db.execute(
            "SELECT mint FROM posiciones WHERE abierta_ts > ?", (int(time.time()) - 24 * 3600,))}
        cand = []
        for i, tk in enumerate(m.tokens):
            ok, motivo = filtro_antirug(tk, max_top10=self.cfg.max_top10, min_liq_hoy=self.cfg.min_liq)
            with self.lock:
                self.db.execute("UPDATE vigilados SET antirug=? WHERE mint=?", ("ok" if ok else motivo, tk.mint))
            t = tk.t0 + len(tk.close) - 1  # última vela CERRADA
            s = g.disparos(i, t, u)
            if s:
                actuo = ok and "momentum" in s and tk.mint not in abiertas and tk.mint not in enfriados
                with self.lock:
                    self.db.execute("INSERT INTO senales VALUES (?,?,?,?,?)",
                                    (int(time.time()), tk.mint, tk.symbol, json.dumps(s), int(actuo)))
                if actuo:
                    cand.append((tk, s))
                if self.radar:  # todas las señales se miden en sombra, se compren o no
                    ests = list(s) + (["grafo"] if g.puntaje(i, s) > 0 else [])
                    for e in ests:
                        self.radar.sombra_gt(e, tk.mint, tk.symbol, tk.pool, tk.close[-1], int(time.time()))
        self.db.commit()
        cand.sort(key=lambda z: -(z[0].close[-1] / z[0].close[-7]))
        if cand and not self.cfg.comprar_momentum:
            self.evento("SEÑAL", f"momentum: {len(cand)} candidatos, solo en sombra (compras apagadas)")
            cand = []
        if cand and self.radar and self.radar.estado_señal("momentum") == "apagada":
            # obedece a su propio aprendizaje: si momentum pierde en sombra, solo mide y no compra
            self.evento("AVISO", f"momentum apagado por sus resultados en sombra: no compro {len(cand)} candidatos")
            cand = []
        for tk, s in cand:
            if len(self.abiertas()) >= self.cfg.max_pos or self.get("pausado", False):
                break
            self.abrir(tk.mint, tk.pool, tk.symbol, tk.narrativas, s)

    # ---- ejecución
    def equity(self, precios=None) -> float:
        precios = precios or {}
        tot = self.caja()
        for _, mint, pool, _, _, usd, pe, cant in self.abiertas():
            p = precios.get(pool, (None, None))[0]
            tot += cant * p * (1 - self.cost.slip_extra) * (1 - self.cost.fee_dex) if p else usd
        if self.radar:
            tot += self.radar.valor_posiciones()
        return tot

    def abrir(self, mint, pool, symbol, narrativas, señales):
        pr = self.precios_pools([pool]).get(pool)
        if not pr or pr[0] <= 0:
            return
        precio, liq = pr
        eq = self.equity()
        usd = min(self.cfg.frac * eq, self.caja())
        if usd < 1.0:
            return
        imp = usd / (liq / 2) if liq > 0 else 1
        if imp > self.cost.max_impacto:
            self.evento("INFO", f"{symbol}: impacto {imp:.1%} demasiado alto, no entro")
            return
        tx = None
        if self.real:
            if self.get("perdida_dia_bloqueo") == datetime.now().strftime("%Y-%m-%d"):
                return
            sol = self.precio_sol()
            lam = int(usd / sol * 1e9)
            try:
                tx, _ = self.real.swap(SOL_MINT, mint, lam)
                _, cant = self.real.saldo_token(mint)
                pe = usd / cant if cant else precio
            except Exception as e:  # noqa: BLE001
                self.evento("ERROR", f"compra real de {symbol} falló: {e}")
                return
        else:
            pe = precio * (1 + self.cost.slip_extra) * (1 + imp)
            cant = (usd * (1 - self.cost.fee_dex) - self.cost.fee_fijo_usd) / pe
        with self.lock:
            self.db.execute("INSERT INTO posiciones (modo, mint, pool, symbol, narrativas, señales, abierta_ts, usd, "
                            "precio_entrada, cantidad, tx_compra) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (self.modo, mint, pool, symbol, json.dumps(narrativas), json.dumps(señales),
                             int(time.time()), usd, pe, cant, tx))
            self.db.commit()
        self.sumar_caja(-usd)
        self.evento("COMPRA", f"{symbol}: {usd:.2f} USD a {pe:.8g} ({', '.join(señales)})")

    def revisar_salidas(self):
        ab = self.abiertas()
        sombras = self.radar.pools_sombra_gt() if self.radar else []
        todos = list(dict.fromkeys([r[2] for r in ab] + sombras))
        precios = self.precios_pools(todos) if todos else {}
        ahora = int(time.time())
        if self.radar and sombras:
            self.radar.cerrar_sombras_gt(precios, ahora, self.cfg.tp, self.cfg.sl, self.cfg.horas)
        for pid, mint, pool, symbol, ts, usd, pe, cant in ab:
            p, liq = precios.get(pool, (0.0, 0.0))
            if p <= 0:
                continue
            motivo = None
            if p >= pe * (1 + self.cfg.tp):
                motivo = "toma de ganancia"
            elif p <= pe * (1 - self.cfg.sl):
                motivo = "stop"
            elif ahora - ts >= self.cfg.horas * 3600:
                motivo = "tiempo"
            if motivo:
                self.cerrar(pid, mint, symbol, cant, p, liq, motivo)
        eq = self.equity(precios)
        sol = self.get("sol_usd", 0.0) or 1
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO equity VALUES (?,?,?,?)", (ahora, eq, sol, eq / sol))
            self.db.commit()
        # freno diario (sobre todo para el modo real)
        hoy = datetime.now().strftime("%Y-%m-%d")
        if self.get("dia") != hoy:
            self.put("dia", hoy)
            self.put("eq_inicio_dia", eq)
        lim = self.real.max_perdida_dia if self.real else 1.0
        if eq < self.get("eq_inicio_dia", eq) * (1 - lim) and self.get("perdida_dia_bloqueo") != hoy:
            self.put("perdida_dia_bloqueo", hoy)
            self.evento("AVISO", f"pérdida del día > {lim:.0%}: no abro más posiciones hoy")

    def cerrar(self, pid, mint, symbol, cant, precio, liq, motivo):
        tx = None
        if self.real:
            try:
                raw, _ = self.real.saldo_token(mint)
                tx, lam = self.real.swap(mint, SOL_MINT, raw)
                usd_out = lam / 1e9 * self.precio_sol()
            except Exception as e:  # noqa: BLE001
                self.evento("ERROR", f"venta real de {symbol} falló (reintento en el próximo tick): {e}")
                return
        else:
            bruto = cant * precio
            imp = bruto / (liq / 2) if liq > 0 else 0.5
            usd_out = bruto * (1 - self.cost.slip_extra) * (1 - min(imp, 0.9)) * (1 - self.cost.fee_dex) \
                - self.cost.fee_fijo_usd
        with self.lock:
            self.db.execute("UPDATE posiciones SET estado='cerrada', cerrada_ts=?, precio_salida=?, usd_salida=?, "
                            "motivo=?, tx_venta=? WHERE id=?", (int(time.time()), precio, usd_out, motivo, tx, pid))
            self.db.commit()
        self.sumar_caja(max(usd_out, 0.0))
        self.evento("VENTA", f"{symbol}: {motivo}, {usd_out:.2f} USD")

    # ---- bucle
    def correr(self, parar: threading.Event | None = None):
        parar = parar or threading.Event()
        self.iniciar_capital()
        ultima_hora = None
        while not parar.is_set():
            try:
                h = int(time.time()) // 3600
                if h != ultima_hora and time.time() % 3600 > 90:  # esperar a que cierre la vela
                    self.precio_sol()
                    if not self.get("pausado", False):
                        self.refrescar_y_buscar()
                    ultima_hora = h
                self.revisar_salidas()
            except Exception as e:  # noqa: BLE001
                self.evento("ERROR", f"{type(e).__name__}: {e}")
            parar.wait(self.cfg.tick_min * 60)

    # ---- datos para el visor
    def estado_json(self) -> dict:
        q = lambda sql, *a: self.db.execute(sql, a).fetchall()  # noqa: E731
        sol = self.get("sol_usd", 0.0) or 1
        eq = q("SELECT ts, usd, sol FROM equity ORDER BY ts")
        if len(eq) > 600:
            eq = eq[::len(eq) // 600 + 1] + [eq[-1]]
        abiertas = [dict(zip(("id", "symbol", "abierta_ts", "usd", "precio_entrada", "narrativas", "señales", "pool"), r))
                    for r in q("SELECT id, symbol, abierta_ts, usd, precio_entrada, narrativas, señales, pool "
                               "FROM posiciones WHERE estado='abierta'")]
        cerradas = [dict(zip(("symbol", "abierta_ts", "cerrada_ts", "usd", "usd_salida", "motivo", "narrativas"), r))
                    for r in q("SELECT symbol, abierta_ts, cerrada_ts, usd, usd_salida, motivo, narrativas FROM posiciones "
                               "WHERE estado='cerrada' ORDER BY cerrada_ts DESC LIMIT 100")]
        vig = [dict(zip(("symbol", "narrativas", "liq", "vol24", "antirug"), r))
               for r in q("SELECT symbol, narrativas, liq, vol24, antirug FROM vigilados ORDER BY vol24 DESC")]
        sen = [dict(zip(("ts", "symbol", "señales", "actuo"), r))
               for r in q("SELECT ts, symbol, señales, actuo FROM senales ORDER BY ts DESC LIMIT 60")]
        ev = [dict(zip(("ts", "nivel", "msg"), r)) for r in q("SELECT ts, nivel, msg FROM eventos ORDER BY ts DESC LIMIT 40")]
        ultimo = eq[-1][1] if eq else self.caja()
        return {"modo": self.modo, "pausado": self.get("pausado", False), "sol_usd": sol,
                "capital_ini_sol": self.get("capital_ini_sol"), "capital_ini_usd": self.get("capital_ini_usd"),
                "equity_usd": ultimo, "equity_sol": ultimo / sol, "caja_usd": self.caja(),
                "inicio_ts": self.get("inicio_ts"), "curva": eq, "abiertas": abiertas, "cerradas": cerradas,
                "vigilados": vig, "senales": sen, "eventos": ev,
                "estrategia": {"entrada": "momentum (≥15 % en 6 h con volumen ≥2×)", "tp": self.cfg.tp,
                               "sl": self.cfg.sl, "horas": self.cfg.horas, "frac": self.cfg.frac,
                               "max_pos": self.cfg.max_pos, "max_top10": self.cfg.max_top10},
                "radar": self.radar.estado_json() if self.radar else None,
                "relampago": self.relampago.estado_json() if self.relampago else None}


# ================================================================ visor web local
VISOR = (Path(__file__).parent / "memes_visor.html")


def servir(bot: Bot, puerto: int) -> ThreadingHTTPServer:
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/api/estado"):
                self._send(200, json.dumps(bot.estado_json(), ensure_ascii=False).encode(), "application/json")
            elif self.path in ("/", "/index.html"):
                self._send(200, VISOR.read_bytes(), "text/html; charset=utf-8")
            else:
                self._send(404, b"no", "text/plain")

        def do_POST(self):
            # solo pausar / reanudar; el visor no puede comprar, vender ni tocar la wallet
            if self.path == "/api/pausar":
                bot.put("pausado", True); bot.evento("AVISO", "pausado desde el visor")
            elif self.path == "/api/reanudar":
                bot.put("pausado", False); bot.evento("AVISO", "reanudado desde el visor")
            else:
                return self._send(404, b"no", "text/plain")
            self._send(200, b"{}", "application/json")

    srv = ThreadingHTTPServer(("127.0.0.1", puerto), H)  # solo local: no se expone a la red
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# ================================================================ arranque automático (Windows)
def _carpeta_inicio() -> Path:
    return Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def instalar_inicio(datos: Path) -> Path:
    if os.name != "nt":
        raise SystemExit("el arranque automático solo está implementado para Windows")
    py = Path(sys.executable)
    pyw = py.with_name("pythonw.exe") if py.with_name("pythonw.exe").exists() else py
    repo = Path(__file__).resolve().parent.parent
    vbs = _carpeta_inicio() / "grafo_memes_bot.vbs"
    vbs.write_text(
        'Set sh = CreateObject("WScript.Shell")\r\n'
        f'sh.Environment("PROCESS")("MEMES_DATOS") = "{datos}"\r\n'
        f'sh.CurrentDirectory = "{repo}"\r\n'
        f'sh.Run """{pyw}"" -m doblegrafo.memes_vivo correr", 0, False\r\n', encoding="utf-8")
    return vbs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="trader-memes-vivo")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("correr")
    c.add_argument("--puerto", type=int, default=8787)
    c.add_argument("--capital-sol", type=float, default=1.0)
    c.add_argument("--sin-recolector", action="store_true")
    c.add_argument("--sin-radar", action="store_true", help="sin radar de pump.fun ni sombras")
    c.add_argument("--sin-relampago", action="store_true", help="sin el canal en vivo (PumpPortal + Helius)")
    c.add_argument("--relampago-compra", action="store_true",
                   help="la relámpago vuelve a comprar (apagada desde el 2026-12-10: perdió 95 %)")
    sub.add_parser("instalar-inicio")
    sub.add_parser("quitar-inicio")
    sub.add_parser("plantilla-real")
    a = ap.parse_args(argv)
    carpeta = data_dir() / "vivo"
    carpeta.mkdir(parents=True, exist_ok=True)
    if a.cmd == "instalar-inicio":
        print(f"Arranque automático instalado: {instalar_inicio(data_dir())}")
        return 0
    if a.cmd == "quitar-inicio":
        f = _carpeta_inicio() / "grafo_memes_bot.vbs"
        if f.exists():
            f.unlink()
        print("Arranque automático quitado")
        return 0
    if a.cmd == "plantilla-real":
        f = carpeta / "real.ejemplo.json"
        f.write_text(json.dumps({"activar": False, "confirmacion": "escribe aquí: " + FRASE,
                                 "keypair": "C:/ruta/a/tu/keypair.json", "rpc": "https://api.mainnet-beta.solana.com",
                                 "max_sol": 1.0, "slippage_bps": 300, "max_prioridad_lamports": 500000,
                                 "max_perdida_dia": 0.3}, indent=2), encoding="utf-8")
        print(f"Plantilla en {f}. Para activar: renómbrala a real.json, pon activar=true y la frase exacta.")
        return 0
    logging.basicConfig(filename=str(carpeta / "bot.log"), level=logging.INFO,
                        format="%(asctime)s %(message)s")
    if sys.stdout is None or sys.stderr is None:  # pythonw: sin consola
        sys.stdout = sys.stderr = open(carpeta / "salida.log", "a", encoding="utf-8", buffering=1)
    cfg = Config(capital_sol=a.capital_sol, puerto=a.puerto, recolector=not a.sin_recolector)
    http = Http()
    bot = Bot(carpeta, cfg, http)
    try:
        srv = servir(bot, cfg.puerto)
    except OSError:
        print(f"El puerto {cfg.puerto} está ocupado: ¿el bot ya está corriendo?")
        return 1
    if cfg.recolector:
        threading.Thread(target=recolectar, kwargs={"minutos": 15, "http": http}, daemon=True).start()
    if not a.sin_radar:
        from .memes_radar import Radar
        bot.radar = Radar(carpeta, Http(pause=1.5), bot, gt=bot.http)  # pump.fun es otro servidor: su propio ritmo
        threading.Thread(target=bot.radar.correr, daemon=True).start()
    if not a.sin_relampago:
        from .memes_relampago import iniciar
        from .pump_curva import Curvas
        bot.relampago = iniciar(carpeta, lambda: bot.get("sol_usd", 0.0) or 0.0, curvas=Curvas(carpeta),
                                escanear=a.relampago_compra)
        if bot.radar:  # la rápida y la recién nacida reciben el precio en vivo por el mismo canal
            bot.radar.relampago = bot.relampago
    print(f"Bot de memecoins ({bot.modo}) — visor en http://127.0.0.1:{cfg.puerto}", flush=True)
    try:
        bot.correr()
    finally:
        srv.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
