"""Carry de funding con palancas: rotación cada 8 h, apalancamiento, rendimiento del colateral y nodo de régimen.

Modelo de cuenta unificada (Binance Portfolio Margin / Bybit UTA):
- Se compra spot y se vende el perpetuo por el MISMO número de monedas (delta neutral).
- El spot sirve de colateral del corto con un descuento (haircut). Con x1 no se pide prestado nada.
- Con xL se piden prestados (L-1)·capital en USDC para comprar más spot; se paga la tasa de préstamo.
- Las ganancias/pérdidas del perpetuo y el funding van a un saldo en USDC `b`
  (si es negativo es deuda y paga interés; si es positivo puede ganar el rendimiento del préstamo).
- Liquidación: si en el máximo del periodo de 8 h el patrimonio ajustado
  (spot·(1-haircut) + b - pérdida no realizada del corto) cae por debajo del margen de
  mantenimiento, la posición se liquida y se paga una penalización sobre el nocional.

Sin datos del futuro:
- La decisión se toma al cierre de cada periodo de 8 h con el funding ya liquidado hasta ese momento
  y se ejecuta a la apertura del periodo siguiente.
- Solo se cobra el funding que se liquida mientras la posición está abierta: (apertura, cierre].
- Los parámetros de la rotación se eligen en walk-forward (12 meses de entrenamiento, 3 de prueba).
  El apalancamiento NO se optimiza: se reporta cada nivel por separado.

Uso en tu PC (desde la carpeta del repo):
    python -m doblegrafo.carry_plus --descargar --datos datos/carry8h
    python -m doblegrafo.carry_plus --datos datos/carry8h --informe resultados_carry_plus.md
    python -m doblegrafo.carry_plus --datos datos/carry8h --nodo nodo_diario.csv --informe ...
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
import urllib.parse
import urllib.request
from bisect import bisect_right
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from statistics import fmean, pstdev

PERIOD = 8 * 3600
PER_YEAR = 3 * 365
DAY = 86400
COINS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "ADA", "LINK", "AVAX", "LTC"]
EXCHANGES = ["binance", "bybit"]
MAJORS = {"BTC", "ETH"}


# ============================================================ datos
def _ts(day: str) -> int:
    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())


_DAYS: dict[int, str] = {}


def _day(t: int) -> str:
    d = _DAYS.get(t)
    if d is None:
        d = _DAYS[t] = datetime.fromtimestamp(t, timezone.utc).date().isoformat()
    return d


_TIMES: dict[tuple, tuple[list, list[int]]] = {}


def _timeline(venues: list["Venue"]) -> list[int]:
    """Todos los inicios de periodo, calculado una vez por conjunto de candidatos (guarda la referencia
    para que un id reciclado no devuelva otra línea de tiempo)."""
    k = tuple(id(v) for v in venues)
    hit = _TIMES.get(k)
    if hit is None or any(a is not b for a, b in zip(hit[0], venues)):
        hit = _TIMES[k] = (list(venues), sorted({t for v in venues for t in v.bars}))
    return hit[1]


@dataclass
class Venue:
    """Un candidato: moneda en un exchange (spot + perpetuo + funding)."""
    exchange: str
    coin: str
    bars: dict[int, tuple]             # inicio del periodo -> (so, sh, sl, sc, po, ph, pl, pc)
    f_times: list[int]
    f_rates: list[float]
    haircut: float = 0.05
    mmr: float = 0.005
    slippage: float = 0.0002

    def __post_init__(self):
        self.cum = [0.0]
        for r in self.f_rates:
            self.cum.append(self.cum[-1] + r)

    @property
    def key(self) -> str:
        return f"{self.exchange}:{self.coin}"

    def funding_between(self, a: int, b: int) -> float:
        """Suma de tasas liquidadas en (a, b]."""
        i, j = bisect_right(self.f_times, a), bisect_right(self.f_times, b)
        return self.cum[j] - self.cum[i]

    def trailing(self, t: int, days: float) -> float | None:
        """Funding anualizado de los últimos `days` días, con lo liquidado hasta t (inclusive)."""
        if not self.f_times or self.f_times[0] > t - days * DAY:
            return None
        return self.funding_between(t - int(days * DAY), t) * 365 / days


def _read_csv(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _bars(path: Path) -> dict[int, tuple]:
    if not path.exists():
        return {}
    return {int(r["t"]): tuple(float(r[k]) for k in ("open", "high", "low", "close")) for r in _read_csv(path)}


def load_venues(folder: Path, coins=COINS, exchanges=EXCHANGES) -> list[Venue]:
    out = []
    for coin in coins:
        spot = _bars(folder / f"spot_{coin}.csv")
        for ex in exchanges:
            perp = _bars(folder / f"perp_{ex}_{coin}.csv") or (_bars(folder / f"perp_binance_{coin}.csv")
                                                                if ex != "binance" else {})
            fpath = folder / f"funding_{ex}_{coin}.csv"
            if not spot or not perp or not fpath.exists():
                continue
            rows = sorted((int(r["t"]), float(r["rate"])) for r in _read_csv(fpath))
            bars = {t: spot[t] + perp[t] for t in spot.keys() & perp.keys()}
            major = coin in MAJORS
            out.append(Venue(ex, coin, bars, [t for t, _ in rows], [r for _, r in rows],
                             haircut=0.05 if major else 0.15, mmr=0.005 if major else 0.01,
                             slippage=0.0002 if major else 0.0005))
    return out


@dataclass
class Rates:
    """Tasas anuales por día: préstamo USDC (lo que ganas), toma USDC (lo que pagas) y staking de ETH."""
    lend: dict[str, float] = field(default_factory=dict)
    borrow: dict[str, float] = field(default_factory=dict)
    stake: dict[str, float] = field(default_factory=dict)
    lend_default: float = 0.04
    borrow_default: float = 0.08
    stake_default: float = 0.03
    borrow_spread: float = 0.01      # un exchange cobra más que Aave por prestarte USDC

    @staticmethod
    def load(path: Path | None, **kw) -> "Rates":
        r = Rates(**kw)
        if path and path.exists():
            for row in _read_csv(path):
                for col, dst in (("usdc_lend", r.lend), ("usdc_borrow", r.borrow), ("steth", r.stake)):
                    if row.get(col) not in (None, ""):
                        dst[row["day"]] = float(row[col])
        return r

    def get(self, day: str) -> tuple[float, float, float]:
        return (self.lend.get(day, self.lend_default),
                self.borrow.get(day, self.borrow_default) + self.borrow_spread,
                self.stake.get(day, self.stake_default))


def load_node(path: Path) -> dict[str, tuple[int, float]]:
    """CSV `day,dentro,ret`: `dentro`=1 si el nodo tiene la posición DURANTE ese día (ya decidida el día
    anterior) y `ret` el rendimiento del nodo ese día con sus costes."""
    return {r["day"]: (int(float(r["dentro"])), float(r["ret"])) for r in _read_csv(path)}


# ============================================================ simulación
@dataclass
class Config:
    leverage: float = 1.0
    rotate: bool = True                 # False: queda fijo en `fixed`
    fixed: str = "binance:BTC"
    window_days: float = 3.0            # ventana del funding para elegir
    hurdle_days: float = 7.0            # cambiar solo si lo ganado en ese plazo paga el cambio
    sleeves: int = 1                    # cuántos candidatos a la vez (capital repartido)
    min_edge: float = 0.0               # rendimiento neto anual mínimo sobre el efectivo para estar dentro
    always_in: bool = False             # True: nunca sale a efectivo
    yield_cash: bool = False            # el USDC sin usar gana la tasa de préstamo
    stake_eth: bool = False             # la pata spot de ETH va en stETH
    spot_fee: float = 0.0010
    perp_fee: float = 0.0005
    band: float = 0.20                  # rebalancear si el apalancamiento se aleja ±20 %
    liq_penalty: float = 0.015          # penalización de liquidación sobre el nocional
    transfer_periods: int = 1           # periodos sin posición al mover el capital de exchange

    def label(self) -> str:
        return json.dumps({k: getattr(self, k) for k in ("window_days", "hurdle_days", "sleeves", "min_edge")})


@dataclass
class Sleeve:
    cash: float
    venue: Venue | None = None
    q: float = 0.0                      # monedas en spot = monedas en corto
    b: float = 0.0                      # saldo USDC (negativo = deuda)
    p_ref: float = 0.0                  # precio del perpetuo con el que se realizó la última vez
    want: Venue | None = None
    wait: int = 0                       # periodos que faltan para llegar al otro exchange
    last_exchange: str | None = None
    rebalance: bool = False

    def equity(self, spot_px: float | None = None) -> float:
        if self.venue is None:
            return self.cash
        return self.q * spot_px + self.b


@dataclass
class Run:
    curve: list[tuple[str, float]]       # patrimonio al cierre de cada día
    liquidations: int
    trades: int
    funding: float
    costs: float
    interest: float
    stake: float
    exposure: float
    node_days: int = 0
    events: list[dict] = field(default_factory=list)


def _net(v: Venue, ann: float, cfg: Config, borrow: float, stake: float) -> float:
    """Rendimiento anual esperado sobre el patrimonio si se entra en `v` con apalancamiento L."""
    L = cfg.leverage
    st = stake if (cfg.stake_eth and v.coin == "ETH") else 0.0
    return L * (ann + st) - (L - 1) * borrow


def _round_trip(v: Venue, cfg: Config) -> float:
    return cfg.leverage * 2 * (cfg.spot_fee + cfg.perp_fee + 2 * v.slippage)


def simulate(venues: list[Venue], cfg: Config, start: str, end: str, *, rates: Rates | None = None,
             node: dict[str, tuple[int, float]] | None = None, capital: float = 100.0,
             schedule: list[tuple[str, Config]] | None = None) -> Run:
    """Una cartera continua de `start` a `end` (ambos incluidos). `schedule=[(desde_día, cfg)]` cambia
    los parámetros sin cerrar la posición (walk-forward)."""
    rates = rates or Rates()
    allt = _timeline(venues)
    times = allt[bisect_right(allt, _ts(start) - 1): bisect_right(allt, _ts(end) + DAY - 1)]
    by_key = {v.key: v for v in venues}
    sched = sorted(schedule, key=lambda x: x[0]) if schedule else [("", cfg)]
    si = 0
    sleeves = [Sleeve(capital / cfg.sleeves) for _ in range(cfg.sleeves)]
    curve: list[tuple[str, float]] = []
    liqs = trades = 0
    fund = costs = interest = staked = 0.0
    in_periods = node_days = 0
    events: list[dict] = []
    last_px: dict[str, float] = {}

    def close(s: Sleeve, so: float, po: float):
        nonlocal costs
        v = s.venue
        fee = s.q * so * (cfg.spot_fee + v.slippage) + s.q * po * (cfg.perp_fee + v.slippage)
        s.cash = s.q * so + s.b + s.q * (s.p_ref - po) - fee
        costs += fee
        s.last_exchange = v.exchange
        s.venue, s.q, s.b = None, 0.0, 0.0

    def open_(s: Sleeve, v: Venue, so: float, po: float, L: float):
        nonlocal costs, trades
        unit = L * ((cfg.spot_fee + v.slippage) + (cfg.perp_fee + v.slippage))
        e = s.cash / (1 + unit)
        fee = s.cash - e
        s.q = L * e / so
        s.b = e - s.q * so
        s.p_ref = po
        s.venue, s.cash = v, 0.0
        costs += fee
        trades += 1

    for i, t in enumerate(times):
        d = _day(t)
        while si + 1 < len(sched) and sched[si + 1][0] <= d:
            si += 1
        cfg = sched[si][1]
        lend, borrow, stake = rates.get(d)
        node_in = bool(node and node.get(d, (0, 0.0))[0])
        day_end = i + 1 == len(times) or _day(times[i + 1]) != d

        for s in sleeves:
            # 0) ejecutar a la apertura lo decidido al cierre anterior
            if s.venue is not None:
                bar = s.venue.bars.get(t)
                if bar is None:  # sin datos (exclusión de la lista): cierra al último precio conocido
                    px = last_px.get(s.venue.key, s.p_ref)
                    close(s, px, px)
                    s.want = None
            if node_in:
                s.want = None
            if s.venue is not None and s.want is not s.venue:
                so, po = s.venue.bars[t][0], s.venue.bars[t][4]
                close(s, so, po)
            if s.venue is not None and s.rebalance:
                v = s.venue
                so, po = v.bars[t][0], v.bars[t][4]
                s.b += s.q * (s.p_ref - po)
                s.p_ref = po
                e = s.q * so + s.b
                q2 = cfg.leverage * e / so
                dq = q2 - s.q
                fee = abs(dq) * so * (cfg.spot_fee + v.slippage) + abs(dq) * po * (cfg.perp_fee + v.slippage)
                s.b -= dq * so + fee
                s.q = q2
                costs += fee
            s.rebalance = False
            if s.venue is None and s.want is not None and s.want.bars.get(t):
                if s.last_exchange and s.last_exchange != s.want.exchange:
                    s.wait, s.last_exchange = cfg.transfer_periods, s.want.exchange
                if s.wait > 0:
                    s.wait -= 1
                else:
                    open_(s, s.want, s.want.bars[t][0], s.want.bars[t][4], cfg.leverage)

            # 1) mantener durante el periodo
            if s.venue is not None:
                v = s.venue
                so, sh, sl, sc, po, ph, pl, pc = v.bars[t]
                in_periods += 1
                worst_adj = s.q * sh * (1 - v.haircut) + s.b - s.q * (ph - s.p_ref)
                if worst_adj < v.mmr * s.q * ph:
                    true_eq = s.q * sh + s.b - s.q * (ph - s.p_ref)
                    pen = cfg.liq_penalty * s.q * ph * 2
                    s.cash = max(0.0, true_eq - pen)
                    costs += min(pen, max(true_eq, 0.0))
                    liqs += 1
                    events.append({"t": d, "candidato": v.key, "tipo": "liquidacion",
                                   "apalancamiento": cfg.leverage})
                    s.last_exchange = v.exchange
                    s.venue, s.q, s.b, s.want = None, 0.0, 0.0, None
                else:
                    f = v.funding_between(t, t + PERIOD) * s.q * pc
                    fund += f
                    s.b += s.q * (s.p_ref - pc) + f
                    s.p_ref = pc
                    it = s.b * (borrow if s.b < 0 else (lend if cfg.yield_cash else 0.0)) / PER_YEAR
                    s.b += it
                    interest += it
                    if cfg.stake_eth and v.coin == "ETH":
                        dq = s.q * stake / PER_YEAR
                        s.q += dq
                        staked += dq * sc  # el corto se ajusta igual (coste despreciable)
                    last_px[v.key] = pc
                    lev = s.q * sc / max(s.equity(sc), 1e-12)
                    if abs(lev / cfg.leverage - 1) > cfg.band or s.q * pc and abs(s.q * sc / (s.q * pc) - 1) > 0.05:
                        s.rebalance = True
            if s.venue is None:
                if cfg.yield_cash and not node_in:  # dentro del nodo el capital está en el nodo, no prestado
                    it = s.cash * lend / PER_YEAR
                    s.cash += it
                    interest += it
                if node_in and day_end:
                    s.cash *= 1 + node[d][1]

        if node_in and day_end:
            node_days += 1

        # 2) decidir al cierre con lo ya liquidado
        t_close = t + PERIOD
        next_d = _day(t_close)
        nxt_node = bool(node and node.get(next_d, (0, 0.0))[0]) if next_d != d else node_in
        if nxt_node:
            for s in sleeves:
                s.want = None
        else:
            _decide(sleeves, venues, by_key, cfg, t_close, lend, borrow, stake, times[i + 1] if i + 1 < len(times) else None)

        if day_end:
            tot = 0.0
            for s in sleeves:
                tot += s.equity(s.venue.bars[t][3] if s.venue is not None else None)
            curve.append((d, tot))
    return Run(curve, liqs, trades, fund, costs, interest, staked, in_periods / max(len(times) * len(sleeves), 1),
               node_days, events)


def _decide(sleeves, venues, by_key, cfg: Config, t: int, lend, borrow, stake, t_next):
    cash_y = lend if cfg.yield_cash else 0.0
    if not cfg.rotate:
        v = by_key.get(cfg.fixed)
        for s in sleeves:
            if v is None or t_next is None or t_next not in v.bars:
                s.want = None
                continue
            if cfg.always_in:
                s.want = v
                continue
            ann = v.trailing(t, cfg.window_days)
            if ann is None:
                s.want = s.venue
                continue
            net = _net(v, ann, cfg, borrow, stake)
            need = cash_y + cfg.min_edge
            if s.venue is None:
                s.want = v if (net - need) * cfg.hurdle_days / 365 > _round_trip(v, cfg) else None
            else:
                s.want = v if net > need else None
        return
    scores = []
    for v in venues:
        if t_next is None or t_next not in v.bars:
            continue
        ann = v.trailing(t, cfg.window_days)
        if ann is None:
            continue
        scores.append((_net(v, ann, cfg, borrow, stake), v))
    scores.sort(key=lambda x: -x[0])
    taken = set()
    for s in sleeves:
        cur = s.venue or s.want
        cur_net = next((n for n, v in scores if cur is not None and v is cur), None)
        best = next(((n, v) for n, v in scores if v.key not in taken), None)
        need = cash_y + cfg.min_edge
        if best is None:
            s.want = None
            continue
        bn, bv = best
        if cur is not None and cur_net is not None and cur.key not in taken:
            gain = (bn - cur_net) * cfg.hurdle_days / 365
            move = _round_trip(bv, cfg) + (bn * cfg.transfer_periods / PER_YEAR if bv.exchange != cur.exchange else 0)
            if bv is not cur and gain > move:
                s.want = bv
            elif cur_net > need or cfg.always_in:
                s.want = cur
            else:
                s.want = None
        else:
            if cfg.always_in or (bn - need) * cfg.hurdle_days / 365 > _round_trip(bv, cfg):
                s.want = bv
            else:
                s.want = None
        if s.want is not None:
            taken.add(s.want.key)


# ============================================================ métricas
def stats(curve: list[tuple[str, float]]) -> dict:
    rets = [b / a - 1 for (_, a), (_, b) in zip(curve, curve[1:]) if a > 0]
    if len(rets) < 2:
        return {"final": curve[-1][1] if curve else 0.0, "cagr": 0.0, "sharpe": 0.0, "caida_maxima": 0.0}
    total = curve[-1][1] / curve[0][1] - 1
    cagr = (1 + total) ** (365 / len(rets)) - 1 if total > -1 else -1.0
    sd = pstdev(rets)
    peak = mdd = 0.0
    for _, e in curve:
        peak = max(peak, e)
        mdd = max(mdd, 1 - e / peak if peak else 0.0)
    return {"final": curve[-1][1], "cagr": cagr, "sharpe": fmean(rets) / sd * math.sqrt(365) if sd else 0.0,
            "caida_maxima": mdd}


def piece(curve, a: str, b: str):
    idx = [i for i, (d, _) in enumerate(curve) if a <= d <= b]
    return curve[max(idx[0] - 1, 0): idx[-1] + 1] if idx else []


def yearly(curve) -> dict[str, float]:
    out = {}
    for y in sorted({d[:4] for d, _ in curve}):
        p = piece(curve, f"{y}-01-01", f"{y}-12-31")
        if len(p) > 1:
            out[y] = p[-1][1] / p[0][1] - 1 if p[0][1] > 0 else -1.0
    return out


# ============================================================ walk-forward de la rotación
GRID = {"window_days": [1, 3, 7, 14], "hurdle_days": [3, 7, 14, 30], "min_edge": [0.0, 0.05]}


def grid(base: Config) -> list[Config]:
    return [replace(base, **dict(zip(GRID, v))) for v in product(*GRID.values())]


def _add_months(day: str, months: int) -> str:
    d = date.fromisoformat(day)
    y, mo = divmod(d.month - 1 + months, 12)
    return date(d.year + y, mo + 1, min(d.day, 28)).isoformat()


def score(run: Run, cfg: Config, rates: Rates | None) -> float:
    """Criterio de selección: Sharpe del exceso sobre el efectivo (si el efectivo rinde, quedarse
    en efectivo no puede ganar la selección con un Sharpe artificialmente alto)."""
    rates = rates or Rates()
    c = run.curve
    ex = [b / a - 1 - (rates.get(d)[0] / 365 if cfg.yield_cash else 0.0)
          for (_, a), (d, b) in zip(c, c[1:]) if a > 0]
    if len(ex) < 2:
        return -1e9
    sd = pstdev(ex)
    return fmean(ex) / sd * math.sqrt(365) if sd > 1e-12 else 0.0


def walk_forward(venues, base: Config, *, start: str, end: str, oos_from: str, rates=None, node=None,
                 train_months: int = 12, test_months: int = 3) -> tuple[Run, list[dict]]:
    """Elige parámetros (no el apalancamiento) por Sharpe en entrenamiento y corre una cartera continua."""
    cands = grid(base)
    schedule, windows = [], []
    ts = oos_from
    while ts <= end:
        te = min((date.fromisoformat(_add_months(ts, test_months)) - timedelta(days=1)).isoformat(), end)
        tr0 = max(_add_months(ts, -train_months), start)
        tr1 = (date.fromisoformat(ts) - timedelta(days=1)).isoformat()
        best = max(cands, key=lambda c: score(simulate(venues, c, tr0, tr1, rates=rates, node=node), c, rates))
        schedule.append((ts, best))
        windows.append({"prueba": f"{ts} a {te}", "params": json.loads(best.label())})
        ts = (date.fromisoformat(te) + timedelta(days=1)).isoformat()
    run = simulate(venues, schedule[0][1], oos_from, end, rates=rates, node=node, schedule=schedule)
    return run, windows


def best_in_sample(venues, base: Config, start: str, end: str, rates=None, node=None) -> Config:
    return max(grid(base), key=lambda c: score(simulate(venues, c, start, end, rates=rates, node=node), c, rates))


# ============================================================ informe
def row(name: str, run: Run, is_rng, oos_rng) -> dict:
    a, b = piece(run.curve, *is_rng), piece(run.curve, *oos_rng)
    r = {"config": name, "liquidaciones": run.liquidations, "operaciones": run.trades,
         "exposicion": round(run.exposure, 2), "funding": round(run.funding, 2), "costes": round(run.costs, 2),
         "intereses": round(run.interest, 2), "staking": round(run.stake, 2), "por_anio": yearly(run.curve)}
    for tag, p in (("dentro", a), ("fuera", b)):
        r[tag] = stats(p) if len(p) > 1 else None
        if r[tag]:
            liq = [e for e in run.events if e["tipo"] == "liquidacion" and p[0][0] <= e["t"] <= p[-1][0]]
            r[tag]["liquidaciones"] = len(liq)
    return r


def fmt(r: dict) -> str:
    def cell(s):
        if not s:
            return "–|–|–|–"
        return f"{s['cagr']:+.1%}|{s['caida_maxima']:.1%}|{s['sharpe']:.2f}|{s['liquidaciones']}"
    return f"|{r['config']}|{cell(r['dentro'])}|{cell(r['fuera'])}|"


def run_all(venues, rates, node, *, start: str, end: str, oos_from: str, fixed: str = "binance:BTC",
            levels=(1, 2, 3, 5)) -> list[dict]:
    is_rng, oos_rng = (start, (date.fromisoformat(oos_from) - timedelta(days=1)).isoformat()), (oos_from, end)
    out = []

    def add(name, cfg, **kw):
        r = simulate(venues, cfg, start, end, rates=rates, **kw)
        out.append(row(name, r, is_rng, oos_rng))
        print(fmt(out[-1]), flush=True)

    base = Config(rotate=False, fixed=fixed, always_in=True)
    add(f"0 base: {fixed} siempre dentro x1", base)
    for L in levels:
        if L != 1:
            add(f"2 apalancamiento x{L} ({fixed} siempre dentro)", replace(base, leverage=L))
    add("3a rendimiento del colateral (USDC prestado)", replace(base, yield_cash=True))
    if fixed.endswith("ETH"):
        add("3b + staking ETH", replace(base, yield_cash=True, stake_eth=True))
    eth = Config(rotate=False, fixed="binance:ETH", always_in=True, stake_eth=True, yield_cash=True)
    if any(v.key == "binance:ETH" for v in venues):
        add("3b ETH en stETH + USDC prestado x1", eth)
    # rotación: en la muestra (parámetros elegidos con 2020-2023, optimista) y walk-forward (honesto)
    for L in levels:
        rot = Config(rotate=True, leverage=L)
        best = best_in_sample(venues, rot, *is_rng, rates=rates)
        r_is = simulate(venues, best, start, end, rates=rates)
        rr = row(f"1 rotación x{L} params fijos de 2020-23 {best.label()}", r_is, is_rng, oos_rng)
        out.append(rr)
        print(fmt(rr), flush=True)
        wf_run, wins = walk_forward(venues, rot, start=start, end=end, oos_from=oos_from, rates=rates)
        rw = row(f"1 rotación x{L} walk-forward", wf_run, is_rng, oos_rng)
        rw["ventanas"] = wins
        out.append(rw)
        print(fmt(rw), flush=True)
        if L == levels[0]:
            wf3p, w3p = walk_forward(venues, replace(rot, sleeves=3), start=start, end=end, oos_from=oos_from,
                                     rates=rates)
            r3p = row(f"1 rotación x{L} repartida en 3 posiciones walk-forward", wf3p, is_rng, oos_rng)
            r3p["ventanas"] = w3p
            out.append(r3p)
            print(fmt(r3p), flush=True)
        full = replace(rot, yield_cash=True, stake_eth=True)
        wf2, wins2 = walk_forward(venues, full, start=start, end=end, oos_from=oos_from, rates=rates)
        r2 = row(f"5 rotación + colateral x{L} walk-forward", wf2, is_rng, oos_rng)
        r2["ventanas"] = wins2
        out.append(r2)
        print(fmt(r2), flush=True)
        if node:
            wf3, wins3 = walk_forward(venues, full, start=start, end=end, oos_from=oos_from, rates=rates, node=node)
            r3 = row(f"6 nodo dentro / rotación+colateral x{L} fuera (walk-forward)", wf3, is_rng, oos_rng)
            r3["ventanas"] = wins3
            r3["dias_nodo"] = wf3.node_days
            out.append(r3)
            print(fmt(r3), flush=True)
    if node:
        add("4 nodo dentro / BTC carry x1 fuera", replace(base, yield_cash=True), node=node)
        if any(v.key == "binance:ETH" for v in venues):
            add("4 nodo dentro / ETH stETH carry x1 fuera", eth, node=node)
        add("4 nodo dentro / efectivo fuera", Config(rotate=False, fixed="ninguno"), node=node)
    return out


def markdown(rows: list[dict], start, end, oos_from) -> str:
    lines = [f"# Carry de funding con palancas ({start} a {end})", "",
             f"Dentro de muestra: {start} a {oos_from} (excluido). Fuera de muestra: {oos_from} a {end}.",
             "100 USD iniciales, reinvirtiendo todo (compuesto). Columnas: CAGR | caída máxima | Sharpe | liquidaciones.",
             "", "|Configuración|Dentro CAGR|Caída|Sharpe|Liq.|Fuera CAGR|Caída|Sharpe|Liq.|",
             "|---|---|---|---|---|---|---|---|---|"]
    lines += [fmt(r) for r in rows]
    lines += ["", "## Por año", "", "|Configuración|" + "|".join(sorted({y for r in rows for y in r["por_anio"]})) + "|"]
    years = sorted({y for r in rows for y in r["por_anio"]})
    lines.append("|---|" + "---|" * len(years))
    for r in rows:
        lines.append(f"|{r['config']}|" + "|".join(f"{r['por_anio'].get(y, float('nan')):+.1%}" for y in years) + "|")
    return "\n".join(lines) + "\n"


# ============================================================ descarga (corre en tu PC)
def _get(url: str, params: dict | None = None):
    q = url + ("?" + urllib.parse.urlencode(params) if params else "")
    for intento in range(6):
        try:
            req = urllib.request.Request(q, headers={"User-Agent": "doblegrafo"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except Exception as e:  # noqa: BLE001
            if intento == 5:
                raise RuntimeError(f"no se pudo descargar {q}: {e}") from e
            time.sleep(2 ** intento)


def _write(path: Path, header: list[str], rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def _binance_klines(url: str, symbol: str, since_ms: int) -> list[tuple]:
    out, start = [], since_ms
    now_ms = int(time.time() * 1000)
    while start < now_ms:
        rows = _get(url, {"symbol": symbol, "interval": "8h", "startTime": start, "limit": 1000})
        if not rows:
            break
        out += [(k[0] // 1000, k[1], k[2], k[3], k[4]) for k in rows if k[6] < now_ms]
        start = rows[-1][0] + PERIOD * 1000
        if len(rows) < 1000:
            break
        time.sleep(0.15)
    return out


def _bybit_perp_8h(symbol: str, since_ms: int) -> list[tuple]:
    """Velas de 4 h de Bybit unidas de dos en dos en periodos de 8 h alineados a 00/08/16 UTC."""
    four: dict[int, tuple] = {}
    end = int(time.time() * 1000)
    while end > since_ms:
        res = _get("https://api.bybit.com/v5/market/kline",
                   {"category": "linear", "symbol": symbol, "interval": "240", "end": end, "limit": 1000})
        rows = (res.get("result") or {}).get("list") or []
        if not rows:
            break
        for k in rows:
            four[int(k[0]) // 1000] = tuple(float(x) for x in k[1:5])
        oldest = min(int(k[0]) for k in rows)
        if oldest <= since_ms or len(rows) < 1000:
            break
        end = oldest - 1
        time.sleep(0.15)
    out = []
    now = time.time()
    for t in sorted(four):
        if t % PERIOD == 0 and t + 4 * 3600 in four and t + PERIOD <= now:
            a, b = four[t], four[t + 4 * 3600]
            out.append((t, a[0], max(a[1], b[1]), min(a[2], b[2]), b[3]))
    return out


def _bybit_funding(symbol: str, since_ms: int) -> list[tuple]:
    out: dict[int, float] = {}
    end = int(time.time() * 1000)
    while end > since_ms:
        res = _get("https://api.bybit.com/v5/market/funding/history",
                   {"category": "linear", "symbol": symbol, "endTime": end, "limit": 200})
        rows = (res.get("result") or {}).get("list") or []
        if not rows:
            break
        for r in rows:
            out[int(r["fundingRateTimestamp"]) // 1000] = float(r["fundingRate"])
        oldest = min(int(r["fundingRateTimestamp"]) for r in rows)
        if oldest <= since_ms or len(rows) < 200:
            break
        end = oldest - 1
        time.sleep(0.12)
    return sorted(out.items())


def _binance_funding(symbol: str, since_ms: int) -> list[tuple]:
    out, start = [], since_ms
    while True:
        rows = _get("https://fapi.binance.com/fapi/v1/fundingRate", {"symbol": symbol, "startTime": start, "limit": 1000})
        if not rows:
            break
        out += [(int(r["fundingTime"]) // 1000, float(r["fundingRate"])) for r in rows]
        start = rows[-1]["fundingTime"] + 1
        if len(rows) < 1000:
            break
        time.sleep(0.15)
    return out


def download(folder: Path, coins=COINS, since: str = "2020-01-01") -> None:
    folder.mkdir(parents=True, exist_ok=True)
    since_ms = _ts(since) * 1000
    for coin in coins:
        sym = f"{coin}USDT"
        print(f"descargando {coin}...", flush=True)
        jobs = [
            (f"spot_{coin}.csv", lambda: _binance_klines("https://api.binance.com/api/v3/klines", sym, since_ms)),
            (f"perp_binance_{coin}.csv", lambda: _binance_klines("https://fapi.binance.com/fapi/v1/klines", sym, since_ms)),
            (f"perp_bybit_{coin}.csv", lambda: _bybit_perp_8h(sym, since_ms)),
        ]
        for name, fn in jobs:
            try:
                rows = fn()
                _write(folder / name, ["t", "open", "high", "low", "close"], rows)
                print(f"  {name}: {len(rows)} velas", flush=True)
            except RuntimeError as e:
                print(f"  {name}: FALLÓ ({e})", flush=True)
        for ex, fn in (("binance", _binance_funding), ("bybit", _bybit_funding)):
            try:
                rows = fn(sym, since_ms)
                _write(folder / f"funding_{ex}_{coin}.csv", ["t", "rate"], rows)
                print(f"  funding {ex}: {len(rows)} cobros", flush=True)
            except RuntimeError as e:
                print(f"  funding {ex}: FALLÓ ({e})", flush=True)


def download_rates(folder: Path) -> None:
    """Tasas históricas diarias de DefiLlama: Aave USDC (v2 hasta que existe v3) y Lido stETH."""
    pools = _get("https://yields.llama.fi/pools")["data"]

    def find(project, symbol):
        c = [p for p in pools if p["project"] == project and p["chain"] == "Ethereum" and p["symbol"] == symbol]
        return max(c, key=lambda p: p.get("tvlUsd") or 0)["pool"] if c else None

    lend, borrow, stake = {}, {}, {}
    for proj in ("aave-v2", "aave-v3"):  # v3 sobreescribe a v2 donde ambos existen
        pid = find(proj, "USDC")
        if not pid:
            continue
        for r in _get(f"https://yields.llama.fi/chartLendBorrow/{pid}").get("data", []):
            d = r["timestamp"][:10]
            if r.get("apyBase") is not None:
                lend[d] = r["apyBase"] / 100
            if r.get("apyBaseBorrow") is not None:
                borrow[d] = r["apyBaseBorrow"] / 100
    pid = find("lido", "STETH")
    if pid:
        for r in _get(f"https://yields.llama.fi/chart/{pid}").get("data", []):
            if r.get("apy") is not None:
                stake[r["timestamp"][:10]] = r["apy"] / 100
    days = sorted(set(lend) | set(borrow) | set(stake))
    _write(folder / "tasas.csv", ["day", "usdc_lend", "usdc_borrow", "steth"],
           [(d, lend.get(d, ""), borrow.get(d, ""), stake.get(d, "")) for d in days])
    print(f"tasas: {len(days)} días (préstamo {len(lend)}, toma {len(borrow)}, staking {len(stake)})", flush=True)


# ============================================================ CLI
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Carry de funding con rotación, apalancamiento, colateral y nodo")
    ap.add_argument("--datos", default="datos/carry8h")
    ap.add_argument("--monedas", nargs="+", default=COINS)
    ap.add_argument("--descargar", action="store_true")
    ap.add_argument("--desde", default="2020-06-01")
    ap.add_argument("--hasta", default=None)
    ap.add_argument("--desde-oos", default="2024-01-01")
    ap.add_argument("--fijo", default="binance:BTC", help="candidato de la base sin rotación")
    ap.add_argument("--niveles", nargs="+", type=float, default=[1, 2, 3, 5])
    ap.add_argument("--nodo", default=None, help="CSV day,dentro,ret del nodo de régimen diario")
    ap.add_argument("--informe", default=None, help="guardar tabla Markdown aquí (y .json al lado)")
    a = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    folder = Path(a.datos)
    if a.descargar:
        download(folder, a.monedas)
        try:
            download_rates(folder)
        except Exception as e:  # noqa: BLE001
            print(f"tasas: FALLÓ ({e}); se usan tasas fijas", flush=True)
    venues = load_venues(folder, a.monedas)
    if not venues:
        print("no hay datos; corre con --descargar")
        return 1
    rates = Rates.load(folder / "tasas.csv")
    node = load_node(Path(a.nodo)) if a.nodo else None
    end = a.hasta or max(_day(t) for v in venues for t in v.bars)
    print(f"{len(venues)} candidatos: {', '.join(v.key for v in venues)}")
    print("|Configuración|Dentro CAGR|Caída|Sharpe|Liq.|Fuera CAGR|Caída|Sharpe|Liq.|")
    rows = run_all(venues, rates, node, start=a.desde, end=end, oos_from=a.desde_oos, fixed=a.fijo,
                   levels=tuple(a.niveles))
    if a.informe:
        p = Path(a.informe)
        p.write_text(markdown(rows, a.desde, end, a.desde_oos), encoding="utf-8")
        p.with_suffix(".json").write_text(json.dumps(rows, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
        print(f"informe en {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
