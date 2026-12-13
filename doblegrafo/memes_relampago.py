"""Cartera simulada "relámpago" (solo papel), pedida por Juan el 2026-12-09: operar como los bots que entran y
salen rápido, pero desde su PC y sin trucos (sin bundles ni manipulación: solo comprar y vender).

Escucha en vivo en vez de mirar cada 90 s: PumpPortal (gratis) avisa de cada moneda nueva y Helius
(logsSubscribe, una suscripción por curva) trae cada compra y venta de esa moneda (TradeEvent de pump.fun):
  - se suscribe a cada moneda nueva (no "mayhem") durante sus primeros 10 min, hasta 150 a la vez;
  - entra con 0,5 SOL cuando en los últimos 30 s hubo ≥ 8 compras de ≥ 6 wallets distintas (sin contar al creador),
    ≥ 2 SOL netos entrando y compras/ventas ≥ 1,5, y la curva tiene ≥ 3 SOL reales (leído del contrato);
  - sale a +30 %, −15 %, si cae 10 % desde el pico después de +15 %, si pasan 20 s sin operaciones o a los 3 min.

Para no engañarnos: cada orden se ejecuta con 1,5 s de retraso (al precio de la primera operación que llega
después), sobre la fórmula real de la curva (con deslizamiento), con la comisión del 1 % de pump.fun y la de red
en cada lado. Los bots profesionales llegan antes que nosotros: si así no gana, en real tampoco ganaría.
"""
from __future__ import annotations

import base64
import hashlib
import json
import queue
import logging
import os
import socket
import ssl
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass, asdict
from pathlib import Path

from .pump_curva import b58encode, curva_de, rpc_url

log = logging.getLogger("memes_relampago")
WS_URL = "wss://pumpportal.fun/api/data"

SCHEMA = """
CREATE TABLE IF NOT EXISTS rel_pos (
  id INTEGER PRIMARY KEY, mint TEXT, symbol TEXT, ts REAL, sol REAL, tokens REAL, precio_in REAL,
  pico REAL, estado TEXT DEFAULT 'abierta', ts_salida REAL, cobrado REAL, mult REAL, motivo TEXT, ficha TEXT,
  vs REAL, vt REAL);
CREATE TABLE IF NOT EXISTS rel_estado (k TEXT PRIMARY KEY, v REAL);
CREATE TABLE IF NOT EXISTS lanzamientos (mint TEXT PRIMARY KEY, symbol TEXT, name TEXT, ts REAL, creador TEXT,
  mayhem INTEGER, vsol REAL);
"""


@dataclass
class ReglasRelampago:
    capital: float = 10.0
    apuesta: float = 0.5
    max_abiertas: int = 5
    max_edad_s: float = 600       # solo monedas de ≤ 10 min
    ventana_s: float = 30
    min_compras: int = 8
    min_wallets: int = 6
    min_neto_sol: float = 2.0     # SOL comprados − vendidos en la ventana
    min_ratio: float = 1.5        # compras / ventas
    min_sol_real: float = 3.0
    max_sol_real: float = 50.0    # no entrar ya cerca de graduarse (~85 SOL)
    tp: float = 0.30
    sl: float = 0.15
    trail_desde: float = 0.15
    trail: float = 0.10
    max_s: float = 180
    quieto_s: float = 20
    max_vigiladas: int = 150      # suscripciones de Helius a la vez (cuida los créditos)
    creditos_dia: float = 0       # tope diario de Helius (2 créditos por 0,1 MB); 0 = sin tope (Juan, 2026-12-09)
    retraso_s: float = 1.5        # lo que tardaría nuestra orden en entrar al bloque
    comision: float = 0.01        # pump.fun cobra 1 % por lado
    red_sol: float = 0.0005       # comisión de red + prioridad por transacción


def comprar(vs: float, vt: float, sol: float, comision: float) -> float:
    """Tokens que da la curva por `sol` (después de la comisión), con reservas virtuales vs (SOL) y vt (tokens)."""
    neto = sol * (1 - comision)
    return vt - vs * vt / (vs + neto)


def vender(vs: float, vt: float, tokens: float, comision: float) -> float:
    return (vs - vs * vt / (vt + tokens)) * (1 - comision)


class Moneda:
    __slots__ = ("mint", "symbol", "creador", "visto", "trades", "vs", "vt", "ult_trade", "entro", "curva")

    def __init__(self, mint, symbol, creador, visto, vs=None, vt=None, curva=None):
        self.mint, self.symbol, self.creador, self.visto = mint, symbol, creador, visto
        self.curva = curva or curva_de(mint)
        self.trades: deque = deque()  # (t, es_compra, sol, wallet)
        self.vs, self.vt = vs, vt
        self.ult_trade = visto
        self.entro = False


class Relampago:
    def __init__(self, db, reglas: ReglasRelampago | None = None, curvas=None, escanear: bool = True):
        self.db = db
        self.r = reglas or ReglasRelampago()
        self.curvas = curvas  # pump_curva.Curvas: SOL real en la curva antes de comprar
        self.escanear = escanear  # False (plan A, 2026-12-10): no compra; solo canal en vivo y registro de lanzamientos
        self.monedas: dict[str, Moneda] = {}
        self.pend: list[dict] = []  # órdenes esperando su retraso
        self.lock = threading.RLock()
        self.sol_usd = 0.0
        self.vistas = 0
        self.trades_n = 0
        self.rechazos: dict[str, int] = {}
        self.mensajes = 0
        db.executescript(SCHEMA)
        self._dia = time.strftime("%Y-%m-%d")
        fila = db.execute("SELECT v FROM rel_estado WHERE k=?", ("bytes_" + self._dia,)).fetchone()
        self.bytes_dia = fila[0] if fila else 0  # sobrevive a reinicios
        self.conexiones = 0
        self.observados: dict[str, dict] = {}
        self.lanzados = 0
        self.cola = None  # la cola del hilo de Helius, cuando corre
        self.suscritas = 0
        self.conectado = False
        db.executescript(SCHEMA)
        self.caja()
        # tras un reinicio: seguir las posiciones abiertas desde las últimas reservas conocidas
        for mint, sym, vs, vt in db.execute("SELECT mint, symbol, vs, vt FROM rel_pos WHERE estado='abierta'"):
            mo = Moneda(mint, sym, "", time.time(), vs, vt)
            mo.entro = True
            self.monedas[mint] = mo

    # ---- caja
    def caja(self) -> float:
        r = self.db.execute("SELECT v FROM rel_estado WHERE k='caja'").fetchone()
        if r is None:
            self.db.execute("INSERT INTO rel_estado VALUES ('caja', ?)", (self.r.capital,))
            self.db.execute("INSERT OR IGNORE INTO rel_estado VALUES ('inicio', ?)", (time.time(),))
            self.db.commit()
            return self.r.capital
        return r[0]

    def _sumar_caja(self, x):
        self.db.execute("UPDATE rel_estado SET v=v+? WHERE k='caja'", (x,))

    # ---- eventos del websocket
    def token_nuevo(self, m: dict, t: float) -> str | None:
        """Devuelve el mint al que hay que suscribirse, o None."""
        mint = m.get("mint")
        if not mint or m.get("pool", "pump") != "pump" or mint in self.monedas:
            return None
        try:  # todos los lanzamientos, para el grafo de narrativas (copias del mismo nombre)
            with self.lock:
                self.db.execute("INSERT OR IGNORE INTO lanzamientos VALUES (?,?,?,?,?,?,?)",
                                (mint, (m.get("symbol") or "")[:40], (m.get("name") or "")[:80], t,
                                 m.get("traderPublicKey") or "", int(bool(m.get("is_mayhem_mode"))),
                                 _f(m.get("vSolInBondingCurve"))))
                self.lanzados += 1
                if self.lanzados % 20 == 0:
                    self.db.commit()
        except Exception as e:  # noqa: BLE001
            log.warning("relámpago/lanzamientos: %s", e)
        if not self.escanear:
            return None
        with self.lock:
            self.vistas += 1
            if m.get("is_mayhem_mode"):  # variante de 2.000 millones: la curva no guarda SOL real (como Lone)
                self._rechazo("mayhem")
                return None
            if self.agotado():
                self._rechazo("presupuesto de Helius del día")
                return None
            if len(self.monedas) >= self.r.max_vigiladas:
                self._rechazo("límite de vigiladas")
                return None
            mo = Moneda(mint, (m.get("symbol") or "?")[:20], m.get("traderPublicKey") or "", t,
                        _f(m.get("vSolInBondingCurve")), _f(m.get("vTokensInBondingCurve")), m.get("bondingCurveKey"))
            self.monedas[mint] = mo
        return mint

    def observar(self, fuente: str, mints: dict) -> None:
        """Otras carteras (rápida, recién nacida) piden el precio en vivo de sus posiciones abiertas:
        mints = {mint: callback(mint, vs, vt, t)}. Reemplaza lo que esa fuente pedía antes."""
        with self.lock:
            antes = set(self.observados.get(fuente, {}))
            self.observados[fuente] = dict(mints)
            todos = {m for d in self.observados.values() for m in d}
        if self.cola is not None:
            for m in set(mints) - antes:
                self.cola.put(("sub", m))
            for m in antes - set(mints):
                if m not in todos and m not in self.monedas:
                    self.cola.put(("unsub", m))

    def curva_de(self, mint: str) -> str:
        mo = self.monedas.get(mint)
        return mo.curva if mo else curva_de(mint)

    def trade(self, m: dict, t: float) -> None:
        mint = m.get("mint")
        for d in list(self.observados.values()):
            cb = d.get(mint)
            if cb:
                vs, vt = _f(m.get("vSolInBondingCurve")), _f(m.get("vTokensInBondingCurve"))
                if vs and vt:
                    try:
                        cb(mint, vs, vt, t)
                    except Exception as e:  # noqa: BLE001 — un error de otra cartera no tumba el canal
                        log.warning("relámpago/observador: %s: %s", type(e).__name__, e)
        mo = self.monedas.get(mint)
        if not mo:
            return
        tipo = m.get("txType")
        if tipo not in ("buy", "sell"):
            return
        vs, vt = _f(m.get("vSolInBondingCurve")), _f(m.get("vTokensInBondingCurve"))
        if not vs or not vt:
            return
        with self.lock:
            self.trades_n += 1
            mo.vs, mo.vt, mo.ult_trade = vs, vt, t
            if (m.get("traderPublicKey") or "") != mo.creador:
                mo.trades.append((t, tipo == "buy", _f(m.get("solAmount")) or 0.0, m.get("traderPublicKey") or ""))
            while mo.trades and mo.trades[0][0] < t - self.r.ventana_s:
                mo.trades.popleft()
            self._ejecutar_pendientes(t, mint)
            self._revisar(mo, t)
            if not mo.entro and not any(p["mint"] == mint for p in self.pend):
                self._quizas_entrar(mo, t)

    def tick(self, t: float) -> list[str]:
        """Cada segundo: salidas por tiempo/quietud, órdenes sin operación nueva y monedas que ya no interesan.
        Devuelve los mints de los que hay que desuscribirse."""
        with self.lock:
            self._ejecutar_pendientes(t, None)
            abiertas = {r[0] for r in self.db.execute("SELECT mint FROM rel_pos WHERE estado='abierta'")}
            for mint in abiertas:
                mo = self.monedas.get(mint)
                if mo:
                    self._revisar(mo, t)
            agotado = self.agotado()
            fuera = [k for k, mo in self.monedas.items()
                     if (agotado or t - mo.visto > self.r.max_edad_s) and k not in abiertas and
                     not any(p["mint"] == k for p in self.pend)]
            for k in fuera:
                del self.monedas[k]
            self.db.commit()
            return fuera

    # ---- lógica
    def señal(self, mo: Moneda, t: float) -> str | None:
        r = self.r
        if t - mo.visto > r.max_edad_s:
            return "vieja"
        compras = [x for x in mo.trades if x[1]]
        ventas = [x for x in mo.trades if not x[1]]
        if len(compras) < r.min_compras:
            return "pocas compras"
        if len({x[3] for x in compras}) < r.min_wallets:
            return "pocas wallets"
        if sum(x[2] for x in compras) - sum(x[2] for x in ventas) < r.min_neto_sol:
            return "poco SOL neto"
        if len(compras) < r.min_ratio * max(len(ventas), 1):
            return "más ventas"
        return None

    def _quizas_entrar(self, mo: Moneda, t: float) -> None:
        motivo = self.señal(mo, t)
        if motivo:
            return
        r = self.r
        abiertas = self.db.execute("SELECT COUNT(*) FROM rel_pos WHERE estado='abierta'").fetchone()[0]
        if abiertas + sum(p["lado"] == "compra" for p in self.pend) >= r.max_abiertas:
            self._rechazo("cupo lleno")
            return
        if self.caja() < r.apuesta + r.red_sol:
            self._rechazo("sin caja")
            return
        if self.curvas:  # una lectura del contrato (~0,2 s): ¿hay SOL de verdad?
            d = self.curvas.leer([mo.mint], self.sol_usd or 1).get(mo.mint)
            if not d or d.get("completa") or not r.min_sol_real <= d["sol_real"] <= r.max_sol_real:
                mo.entro = True  # no volver a mirarla
                self._rechazo("poco SOL real" if not d or d["sol_real"] < r.min_sol_real else "cerca de graduar")
                return
        mo.entro = True
        ventana = list(mo.trades)
        ficha = {"edad_s": round(t - mo.visto, 1), "compras": sum(x[1] for x in ventana),
                 "wallets": len({x[3] for x in ventana if x[1]}),
                 "neto_sol": round(sum(x[2] if x[1] else -x[2] for x in ventana), 3), "vs_señal": mo.vs}
        self.pend.append({"lado": "compra", "mint": mo.mint, "t": t, "ficha": ficha})

    def _revisar(self, mo: Moneda, t: float) -> None:
        r = self.r
        for pid, ts, tokens, precio_in, pico in self.db.execute(
                "SELECT id, ts, tokens, precio_in, pico FROM rel_pos WHERE estado='abierta' AND mint=?",
                (mo.mint,)).fetchall():
            if any(p["lado"] == "venta" and p["id"] == pid for p in self.pend):
                continue
            if not mo.vs or not mo.vt:
                continue
            m = (mo.vs / mo.vt) / precio_in  # precio actual contra lo que nos costó cada token
            pico = max(pico, m)
            self.db.execute("UPDATE rel_pos SET pico=?, vs=?, vt=? WHERE id=?", (pico, mo.vs, mo.vt, pid))
            motivo = (f"ganancia +{r.tp:.0%}" if m >= 1 + r.tp else
                      "stop" if m <= 1 - r.sl else
                      "trailing" if pico >= 1 + r.trail_desde and m <= pico * (1 - r.trail) else
                      "tiempo" if t - ts >= r.max_s else
                      "sin operaciones" if t - mo.ult_trade >= r.quieto_s else None)
            if motivo:
                self.pend.append({"lado": "venta", "mint": mo.mint, "id": pid, "t": t, "motivo": motivo})

    def _ejecutar_pendientes(self, t: float, mint: str | None) -> None:
        """Una orden se llena con la primera operación que llega después del retraso; si no llega ninguna en
        5 s más, al último precio conocido."""
        r = self.r
        quedan = []
        for p in self.pend:
            mo = self.monedas.get(p["mint"])
            listo = t - p["t"] >= r.retraso_s and (p["mint"] == mint or t - p["t"] >= r.retraso_s + 5)
            if not mo or not listo or not mo.vs or not mo.vt:
                quedan.append(p)
                continue
            if p["lado"] == "compra":
                tok = comprar(mo.vs, mo.vt, r.apuesta, r.comision)
                self.db.execute("INSERT INTO rel_pos (mint, symbol, ts, sol, tokens, precio_in, pico, ficha) "
                                "VALUES (?,?,?,?,?,?,?,?)", (mo.mint, mo.symbol, t, r.apuesta, tok,
                                                             r.apuesta / tok, 1.0, json.dumps(p["ficha"])))
                self._sumar_caja(-(r.apuesta + r.red_sol))
                mo.vs, mo.vt = mo.vs + r.apuesta * (1 - r.comision), mo.vt - tok  # nuestra compra mueve la curva
            else:
                fila = self.db.execute("SELECT tokens, sol FROM rel_pos WHERE id=?", (p["id"],)).fetchone()
                cobro = max(vender(mo.vs, mo.vt, fila[0], r.comision) - r.red_sol, 0.0)
                self.db.execute("UPDATE rel_pos SET estado='cerrada', ts_salida=?, cobrado=?, mult=?, motivo=? "
                                "WHERE id=?", (t, cobro, cobro / fila[1], p["motivo"], p["id"]))
                self._sumar_caja(cobro)
        self.pend = quedan

    # ---- presupuesto de Helius
    def sumar_bytes(self, n: int) -> None:
        dia = time.strftime("%Y-%m-%d")
        if dia != self._dia:
            self._dia, self.bytes_dia = dia, 0
        self.bytes_dia += n

    def creditos_hoy(self) -> float:
        return 2 * self.bytes_dia / 100_000 + self.conexiones

    def agotado(self) -> bool:
        return self.r.creditos_dia > 0 and self.creditos_hoy() >= self.r.creditos_dia

    def guardar_consumo(self) -> None:
        self.db.execute("INSERT OR REPLACE INTO rel_estado VALUES (?, ?)", ("bytes_" + self._dia, self.bytes_dia))

    def _rechazo(self, k):
        self.rechazos[k] = self.rechazos.get(k, 0) + 1

    # ---- para el visor
    def estado_json(self) -> dict:
        with self.lock:
            caja = self.caja()
            abiertas, valor = [], 0.0
            for sym, ts, sol, tokens, mint in self.db.execute(
                    "SELECT symbol, ts, sol, tokens, mint FROM rel_pos WHERE estado='abierta' ORDER BY ts DESC"):
                mo = self.monedas.get(mint)
                v = vender(mo.vs, mo.vt, tokens, self.r.comision) if mo and mo.vs else 0.0
                valor += v
                abiertas.append({"symbol": sym, "ts": ts, "valor": v, "mult": v / sol})
            n, gan, cob, inv = self.db.execute(
                "SELECT COUNT(*), SUM(cobrado>sol), SUM(cobrado), SUM(sol) FROM rel_pos WHERE estado='cerrada'").fetchone()
            ult = [dict(zip(("symbol", "ts", "ts_salida", "sol", "cobrado", "mult", "motivo"), x)) for x in self.db.execute(
                "SELECT symbol, ts, ts_salida, sol, cobrado, mult, motivo FROM rel_pos WHERE estado='cerrada' "
                "ORDER BY ts_salida DESC LIMIT 25")]
            r = self.r
            return {"capital_ini": r.capital, "caja": caja, "valor_abiertas": valor, "total": caja + valor,
                    "abiertas": abiertas, "cerradas": n or 0, "ganadoras": gan or 0, "cobrado": cob or 0.0,
                    "invertido_cerradas": inv or 0.0, "ultimas": ult, "vigiladas": len(self.monedas),
                    "monedas_vistas": self.vistas, "trades_vistos": self.trades_n, "rechazos": dict(self.rechazos),
                    "conectado": self.conectado, "comprando": self.escanear, "lanzamientos": self.lanzados, "suscritas": self.suscritas, "mensajes_helius": self.mensajes,
                    "creditos_hoy": round(self.creditos_hoy()), "creditos_dia": r.creditos_dia,
                    "reglas": {"entrada": f"pump.fun ≤{r.max_edad_s / 60:.0f} min; en {r.ventana_s:.0f} s: "
                                          f"≥{r.min_compras} compras de ≥{r.min_wallets} wallets, "
                                          f"≥{r.min_neto_sol:g} SOL netos, compras/ventas ≥{r.min_ratio}; "
                                          f"{r.min_sol_real:g}–{r.max_sol_real:g} SOL real en la curva",
                               "salida": f"+{r.tp:.0%} / −{r.sl:.0%} / trailing {r.trail:.0%} tras +{r.trail_desde:.0%}"
                                         f" / {r.quieto_s:.0f} s sin operaciones / {r.max_s / 60:.0f} min",
                               "simulacion": f"retraso {r.retraso_s:g} s, comisión {r.comision:.0%} por lado, "
                                             f"{r.red_sol:g} SOL de red por transacción"}}


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# ================================================================ websocket mínimo (solo biblioteca estándar)
class WS:
    def __init__(self, url: str, timeout: float = 30):
        assert url.startswith("wss://")
        resto = url[6:]
        host, _, ruta = resto.partition("/")
        self.host, self.ruta = host, "/" + ruta
        try:
            import certifi
            ctx = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            ctx = ssl.create_default_context()
        raw = socket.create_connection((host, 443), timeout=timeout)
        self.s = ctx.wrap_socket(raw, server_hostname=host)
        clave = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET {self.ruta} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Key: {clave}\r\nSec-WebSocket-Version: 13\r\n"
                        f"User-Agent: grafo-memes/1\r\n\r\n").encode())
        cab = b""
        while b"\r\n\r\n" not in cab:
            x = self.s.recv(1)
            if not x:
                raise ConnectionError("sin respuesta")
            cab += x
        if b" 101 " not in cab.split(b"\r\n")[0]:
            raise ConnectionError(cab.split(b"\r\n")[0].decode(errors="replace"))
        self.buf = b""

    def _leer(self, n, inicio=False):
        while len(self.buf) < n:
            try:
                x = self.s.recv(65536)
            except (socket.timeout, TimeoutError, ssl.SSLWantReadError):
                if inicio and not self.buf:
                    raise  # nada llegó: el llamador sigue con lo suyo
                continue  # a mitad de un mensaje: esperar el resto
            if not x:
                raise ConnectionError("cerrado")
            self.buf += x
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def enviar(self, texto: str, op: int = 1):
        datos = texto.encode()
        mask = os.urandom(4)
        n = len(datos)
        cab = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else
                                    bytes([0x80 | 126]) + struct.pack(">H", n) if n < 65536 else
                                    bytes([0x80 | 127]) + struct.pack(">Q", n))
        self.s.sendall(cab + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(datos)))

    def recibir(self) -> str | None:
        """Un mensaje de texto, o None si no llegó nada a tiempo."""
        partes = b""
        while True:
            try:
                b1, b2 = self._leer(2, inicio=not partes)
            except (socket.timeout, TimeoutError, ssl.SSLWantReadError):
                return None
            op, n = b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._leer(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._leer(8))[0]
            mask = self._leer(4) if b2 & 0x80 else None
            datos = self._leer(n)
            if mask:
                datos = bytes(b ^ mask[i % 4] for i, b in enumerate(datos))
            if op == 8:
                raise ConnectionError("el servidor cerró")
            if op == 9:
                self.enviar(datos.decode(errors="replace"), op=10)
                continue
            if op in (0, 1, 2):
                partes += datos
                if b1 & 0x80:
                    return partes.decode("utf-8", errors="replace")

    def cerrar(self):
        try:
            self.s.close()
        except OSError:
            pass


TRADE_EVENT = hashlib.sha256(b"event:TradeEvent").digest()[:8]


def leer_trades(logs: list[str]) -> list[dict]:
    """TradeEvent de pump.fun (Anchor) en las líneas "Program data:" → mensajes como los de trade()."""
    out = []
    for ln in logs or []:
        if not ln.startswith("Program data: "):
            continue
        try:
            b = base64.b64decode(ln[14:])
        except ValueError:
            continue
        if len(b) < 113 or b[:8] != TRADE_EVENT:
            continue
        sol, tok = struct.unpack_from("<QQ", b, 40)
        compra = bool(b[56])
        vs, vt = struct.unpack_from("<QQ", b, 97)
        out.append({"txType": "buy" if compra else "sell", "mint": b58encode(b[8:40]),
                    "traderPublicKey": b58encode(b[57:89]), "solAmount": sol / 1e9, "tokenAmount": tok / 1e6,
                    "ts": struct.unpack_from("<q", b, 89)[0], "vSolInBondingCurve": vs / 1e9,
                    "vTokensInBondingCurve": vt / 1e6})
    return out


def _nuevos(rel: Relampago, cola: "queue.Queue", parar: threading.Event, url: str = WS_URL):
    """PumpPortal (gratis): solo avisa de monedas nuevas. Sus trades piden una wallet con SOL: no se usan."""
    espera = 5
    while not parar.is_set():
        ws = None
        try:
            ws = WS(url, timeout=5.0)
            ws.enviar(json.dumps({"method": "subscribeNewToken"}))
            espera = 5
            while not parar.is_set():
                txt = ws.recibir()
                if not txt:
                    continue
                try:
                    m = json.loads(txt)
                except ValueError:
                    continue
                if isinstance(m, dict) and m.get("txType") == "create":
                    mint = rel.token_nuevo(m, time.time())
                    if mint:
                        cola.put(("sub", mint))
        except Exception as e:  # noqa: BLE001
            log.warning("relámpago/pumpportal: %s: %s", type(e).__name__, e)
        finally:
            if ws:
                ws.cerrar()
        parar.wait(espera)
        espera = min(espera * 2, 120)


def _trades(rel: Relampago, cola: "queue.Queue", url: str, sol_usd, parar: threading.Event):
    """Helius: una suscripción logsSubscribe por curva vigilada (solo esa moneda, pocos mensajes)."""
    espera = 5
    while not parar.is_set():
        ws = None
        sub_de: dict[int, str] = {}   # id de suscripción → mint
        de_mint: dict[str, int] = {}
        pedidos: dict[int, str] = {}  # id de la petición → mint
        n = 0
        try:
            ws = WS(url, timeout=0.5)
            rel.conexiones += 1
            rel.conectado = True
            espera, ult_tick, ult_ping = 5, 0.0, time.time()
            with rel.lock:
                for mint in list(rel.monedas) + [m for d in rel.observados.values() for m in d]:
                    cola.put(("sub", mint))
            while not parar.is_set():
                while True:
                    try:
                        acc, mint = cola.get_nowait()
                    except queue.Empty:
                        break
                    if acc == "sub" and mint not in de_mint and mint not in pedidos.values():
                        n += 1
                        pedidos[n] = mint
                        ws.enviar(json.dumps({"jsonrpc": "2.0", "id": n, "method": "logsSubscribe",
                                              "params": [{"mentions": [rel.curva_de(mint)]},
                                                         {"commitment": "processed"}]}))
                    elif acc == "unsub" and mint in de_mint:
                        sid = de_mint.pop(mint)
                        sub_de.pop(sid, None)
                        n += 1
                        ws.enviar(json.dumps({"jsonrpc": "2.0", "id": n, "method": "logsUnsubscribe", "params": [sid]}))
                txt = ws.recibir()
                t = time.time()
                if txt:
                    rel.mensajes += 1
                    rel.sumar_bytes(len(txt.encode()))
                    try:
                        m = json.loads(txt)
                    except ValueError:
                        m = None
                    if isinstance(m, dict):
                        if m.get("id") in pedidos and isinstance(m.get("result"), int):
                            mint = pedidos.pop(m["id"])
                            sub_de[m["result"]] = mint
                            de_mint[mint] = m["result"]
                        elif m.get("method") == "logsNotification":
                            v = ((m.get("params") or {}).get("result") or {}).get("value") or {}
                            if v.get("err") is None:
                                for tr in leer_trades(v.get("logs")):
                                    rel.trade(tr, t)
                rel.suscritas = len(de_mint)
                if t - ult_tick >= 1:
                    ult_tick = t
                    rel.sol_usd = sol_usd() or rel.sol_usd
                    obs = {m for d in rel.observados.values() for m in d}
                    for mint in rel.tick(t):
                        if mint not in obs:
                            cola.put(("unsub", mint))
                    if int(t) % 60 == 0:
                        with rel.lock:
                            rel.guardar_consumo()
                            rel.db.commit()
                    if t - ult_ping >= 50:  # Helius corta a los 10 min sin actividad
                        ult_ping = t
                        ws.enviar("", op=9)
        except Exception as e:  # noqa: BLE001 — se cayó: reconecta y vuelve a suscribir
            log.warning("relámpago/helius: %s: %s", type(e).__name__, e)
        finally:
            rel.conectado = False
            if ws:
                ws.cerrar()
        parar.wait(espera)
        espera = min(espera * 2, 120)


def iniciar(carpeta: Path, sol_usd, curvas=None, escanear: bool = False) -> Relampago:
    import sqlite3
    db = sqlite3.connect(Path(carpeta) / "relampago.db", check_same_thread=False, timeout=30)
    rel = Relampago(db, curvas=curvas, escanear=escanear)
    url = rpc_url(carpeta)
    if "helius" not in url:
        log.warning("relámpago: sin clave de Helius (vivo/helius.json): no arranca")
        return rel
    parar, cola = threading.Event(), queue.Queue()
    rel.cola = cola
    threading.Thread(target=_nuevos, args=(rel, cola, parar), daemon=True).start()
    threading.Thread(target=_trades, args=(rel, cola, url.replace("https://", "wss://"), sol_usd, parar),
                     daemon=True).start()
    return rel


__all__ = ["Relampago", "ReglasRelampago", "comprar", "vender", "iniciar", "asdict"]
