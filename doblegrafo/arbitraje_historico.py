"""Simulación histórica de arbitraje entre exchanges con velas de 1 minuto (`trader-arbitraje-historico`).

Los libros de órdenes históricos casi nunca son públicos ni gratis. Esto usa lo
que sí lo es: velas de 1 minuto (ccxt `fetch_ohlcv`) de la misma moneda en
varios exchanges. Cada minuto compara precios (en USD) entre todos los pares de
exchanges y simula el modo inventario (estilo Alameda): saldo ya colocado en
cada exchange, compra en el barato y venta en el caro en el mismo minuto, con
comisión taker en las dos patas y un tope de tamaño como fracción del volumen
del minuto. Los saldos se gastan de verdad: cuando se agotan hay que rebalancear,
y la moneda y los dólares tardan en llegar (un giro bancario en USD, un día).

Es una cota OPTIMISTA, y el informe lo dice:
* el cierre de la vela no es un precio ejecutable (falta el spread bid/ask);
* los cierres de dos exchanges no son del mismo instante (hasta ~1 minuto);
* no hay profundidad: el tope por volumen es una suposición.
Si aun así sale poco, en la realidad sale menos.

USDT se toma como 1 USD (en 2017-18 llegó a desviarse varios %; ese diferencial
no se captura sin convertir USDT<->USD). KRW se convierte con el tipo de cambio
oficial diario (Yahoo, KRW=X) o con --krw-usd fijo.

Ejemplos:
    trader-arbitraje-historico --moneda BTC --desde 2017-12-15 --dias 7
    trader-arbitraje-historico --moneda ETH --desde 2026-11-01 --dias 7 --con-corea --capital-total 50000
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from itertools import permutations
from pathlib import Path

FUENTES_DEFECTO = "binance:USDT,coinbase:USD,bitstamp:USD,bitfinex:USD,upbit:KRW"  # kraken solo da ~720 velas
# Velas por petición que de verdad devuelve cada exchange (si se pide más, algunos saltan huecos).
LIMITE_VELAS = {"upbit": 200, "coinbase": 300, "bithumb": 200, "okx": 100, "kucoin": 1500}
MINUTO_MS = 60_000


# --- descarga con caché -----------------------------------------------------

def descargar_velas(exchange: str, simbolo: str, desde_ms: int, hasta_ms: int, cache: Path) -> dict[int, tuple[float, float]]:
    """{minuto_ms: (cierre, volumen_base)}. Guarda en CSV para no volver a bajar."""
    lim = LIMITE_VELAS.get(exchange, 1000)
    ruta = cache / f"{exchange}_{simbolo.replace('/', '-')}_{desde_ms}_{hasta_ms}_l{lim}.csv"
    if ruta.exists():
        with ruta.open(encoding="utf-8") as f:
            return {int(r[0]): (float(r[1]), float(r[2])) for r in csv.reader(f)}
    import ccxt
    ex = getattr(ccxt, exchange)({"enableRateLimit": True, "timeout": 30000})
    ex.load_markets()
    if simbolo not in ex.markets:
        raise ValueError(f"{exchange} no tiene {simbolo}")
    out: dict[int, tuple[float, float]] = {}
    t = desde_ms
    vacias = 0
    while t < hasta_ms:
        velas = ex.fetch_ohlcv(simbolo, "1m", since=t, limit=lim)
        velas = [v for v in velas if desde_ms <= v[0] < hasta_ms]
        if not velas:
            vacias += 1
            if vacias >= 3:
                break  # el exchange no da historia tan antigua (p. ej. kraken: solo 720 velas)
            t += lim * MINUTO_MS
            continue
        vacias = 0
        for v in velas:
            if v[4] and v[5] is not None:
                out[int(v[0])] = (float(v[4]), float(v[5]))
        nuevo = velas[-1][0] + MINUTO_MS
        if nuevo <= t:
            break
        t = nuevo
    cache.mkdir(parents=True, exist_ok=True)
    with ruta.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        for k in sorted(out):
            w.writerow([k, *out[k]])
    return out


def fx_krw_diario(desde: datetime, hasta: datetime) -> dict[str, float]:
    """KRW por USD por día (Yahoo KRW=X). Vacío si no se puede bajar."""
    p1, p2 = int((desde - timedelta(days=7)).timestamp()), int((hasta + timedelta(days=1)).timestamp())
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/KRW=X?period1={p1}&period2={p2}&interval=1d"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        d = json.load(urllib.request.urlopen(req, timeout=20))["chart"]["result"][0]
    except Exception as e:
        print(f"[aviso] no se pudo bajar KRW=X ({type(e).__name__})", file=sys.stderr)
        return {}
    ts, cierres = d["timestamp"], d["indicators"]["quote"][0]["close"]
    return {datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d"): c for t, c in zip(ts, cierres) if c}


# --- simulación ---------------------------------------------------------------

def a_usd(series: dict[str, dict[int, tuple[float, float]]], quotes: dict[str, str],
          krw: dict[str, float], krw_fijo: float | None) -> dict[str, dict[int, tuple[float, float]]]:
    """Convierte cierres a USD. USDT/USDC = 1 USD."""
    out = {}
    dias = sorted(krw)
    for ex, velas in series.items():
        q = quotes[ex]
        conv = {}
        for t, (c, v) in velas.items():
            if q in ("USD", "USDT", "USDC"):
                f = 1.0
            elif q == "KRW":
                dia = datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%d")
                tasa = krw.get(dia)
                if tasa is None and dias:  # último día hábil anterior (fines de semana)
                    previos = [d for d in dias if d <= dia]
                    tasa = krw[previos[-1]] if previos else krw[dias[0]]
                tasa = tasa or krw_fijo
                if not tasa:
                    continue
                f = 1 / tasa
            else:
                continue
            conv[t] = (c * f, v)
        out[ex] = conv
    return out


def simular(usd: dict[str, dict[int, tuple[float, float]]], comision: float, rebalanceo: float,
            pct_volumen: float, capital: float, quotes: dict[str, str] | None = None,
            capital_total: float = 10_000.0, lote_horas: float = 6.0, moneda: str = "BTC") -> dict:
    """Modo inventario con saldos reales, una operación por minuto (el mejor par).

    Cada exchange empieza con capital_total/n, mitad en USD y mitad en la moneda. Comprar en `a`
    gasta USD de `a`; vender en `b` gasta moneda de `b`. Si se acaban, no se opera. Cada
    `lote_horas` se rebalancea: la moneda viaja con su comisión fija y su tiempo de red, y los USD
    tardan según su tipo (USDT ~10 min y 1 USD; USD fiat por banco ~1 día, `rebalanceo` + 15 USD).
    La ganancia se mide contra quedarse quieto con el mismo inventario inicial (al precio final),
    así que no cuenta lo que la moneda subió o bajó.
    """
    from .arbitraje import RETIROS_DEFECTO
    quotes = quotes or {}
    exs = sorted(usd)
    minutos = sorted(set().union(*[set(v) for v in usd.values()])) if usd else []
    vacio = {"exchanges": exs, "minutos": len(minutos), "operaciones": 0, "ganancia_usd": 0.0}
    if len(exs) < 2 or not minutos:
        return vacio
    fija_coin, min_coin = RETIROS_DEFECTO.get(moneda, (0.0, 30))
    p0 = statistics.median(usd[e][minutos[0]][0] for e in exs if minutos[0] in usd[e]) \
        if any(minutos[0] in usd[e] for e in exs) else statistics.median(next(iter(v.values()))[0] for v in usd.values())
    por_ex = capital_total / len(exs)
    cash = {e: por_ex / 2 for e in exs}
    coin = {e: por_ex / 2 / p0 for e in exs}
    init_cash, init_coin = sum(cash.values()), sum(coin.values())
    transito: list[tuple[int, str, str, float]] = []  # (llega_ms, exchange, "cash"|"coin", cantidad)
    costos_rebal = 0.0
    ultimo_precio = {e: p0 for e in exs}
    diferenciales: list[float] = []
    por_par: dict[str, dict] = {}
    ops, bloqueado, bruto = 0, 0, 0.0
    lote_ms = int(lote_horas * 3_600_000)
    prox_rebal = minutos[0] + lote_ms

    def rebalancear(t: int) -> None:
        nonlocal costos_rebal
        pm = statistics.median(ultimo_precio.values())
        for tipo, saldo in (("coin", coin), ("cash", cash)):
            meta = sum(saldo.values()) / len(exs)
            sobran = sorted(((saldo[e] - meta, e) for e in exs if saldo[e] > meta * 1.2), reverse=True)
            faltan = sorted(((meta - saldo[e], e) for e in exs if saldo[e] < meta * 0.8), reverse=True)
            for (exc, origen), (falta, destino) in zip(sobran, faltan):
                q = min(exc, falta)
                if tipo == "coin":
                    costo_u, demora = fija_coin, min_coin
                    if q * pm < 50 or q <= costo_u:
                        continue
                    llega = q - costo_u
                    costos_rebal += costo_u * pm
                else:
                    fiat = quotes.get(origen) == "USD" or quotes.get(destino) == "USD"
                    costo_u = q * rebalanceo + (15.0 if fiat else 1.0)
                    demora = 1440 if fiat else 10
                    if q < 50 or q <= costo_u:
                        continue
                    llega = q - costo_u
                    costos_rebal += costo_u
                saldo[origen] -= q
                transito.append((t + int(demora * MINUTO_MS), destino, tipo, llega))

    for t in minutos:
        for item in [x for x in transito if x[0] <= t]:
            transito.remove(item)
            (coin if item[2] == "coin" else cash)[item[1]] += item[3]
        if t >= prox_rebal:
            rebalancear(t)
            prox_rebal = t + lote_ms
        presentes = [e for e in exs if t in usd[e]]
        for e in presentes:
            ultimo_precio[e] = usd[e][t][0]
        mejor = None
        for i, a in enumerate(presentes):
            for b in presentes:
                if a == b:
                    continue
                pa, va = usd[a][t]
                pb, vb = usd[b][t]
                dif = pb / pa - 1
                if a < b:
                    diferenciales.append(abs(dif))
                neto = dif - 2 * comision
                if neto > 0 and (mejor is None or neto > mejor[0]):
                    mejor = (neto, a, b, pa, pb, min(va * pa, vb * pb))
        if not mejor:
            continue
        neto, a, b, pa, pb, vol_usd = mejor
        tam = min(capital, pct_volumen * vol_usd, cash[a], coin[b] * pb)
        if tam < 10:
            bloqueado += 1
            continue
        q = tam / pa
        cash[a] -= tam
        coin[a] += q * (1 - comision)
        coin[b] -= q
        cash[b] += q * pb * (1 - comision)
        g = q * pb * (1 - comision) - tam - q * comision * pa
        bruto += g
        ops += 1
        k = f"{a}->{b}"
        s_ = por_par.setdefault(k, {"operaciones": 0, "ganancia_usd": 0.0})
        s_["operaciones"] += 1
        s_["ganancia_usd"] += g

    p_fin = statistics.median(ultimo_precio.values())
    cash_tr = sum(x[3] for x in transito if x[2] == "cash")
    coin_tr = sum(x[3] for x in transito if x[2] == "coin")
    final = sum(cash.values()) + cash_tr + (sum(coin.values()) + coin_tr) * p_fin
    quieto = init_cash + init_coin * p_fin
    dias = (minutos[-1] - minutos[0]) / 86_400_000 + 1 / 1440
    d = sorted(diferenciales)
    q_ = (lambda p: round(d[min(len(d) - 1, int(p * len(d)))] * 1e4, 2)) if d else (lambda p: None)
    ganancia = final - quieto
    return {
        "exchanges": exs, "minutos": len(minutos), "dias": round(dias, 2),
        "capital_total_usd": capital_total,
        "diferencial_bps": {"mediana": q_(0.5), "p90": q_(0.9), "p99": q_(0.99), "max": q_(1.0)},
        "operaciones": ops, "minutos_sin_saldo": bloqueado,
        "ganancia_operaciones_usd": round(bruto, 2), "costos_rebalanceo_usd": round(costos_rebal, 2),
        "ganancia_usd": round(ganancia, 2), "ganancia_por_dia_usd": round(ganancia / dias, 2),
        "rendimiento_pct": round(ganancia / quieto * 100, 2),
        "por_par": {k: {"operaciones": v["operaciones"], "ganancia_usd": round(v["ganancia_usd"], 2)}
                    for k, v in sorted(por_par.items(), key=lambda x: -x[1]["ganancia_usd"])[:6]},
    }


def prima(usd: dict[str, dict[int, tuple[float, float]]], ex: str, contra: list[str]) -> dict | None:
    """Prima media de `ex` sobre la mediana de `contra` (p. ej. Corea vs resto)."""
    if ex not in usd:
        return None
    vals = []
    for t, (p, _) in usd[ex].items():
        otros = [usd[o][t][0] for o in contra if o in usd and t in usd[o]]
        if otros:
            vals.append(p / statistics.median(otros) - 1)
    if not vals:
        return None
    vals.sort()
    return {"media_pct": round(statistics.fmean(vals) * 100, 2), "mediana_pct": round(vals[len(vals) // 2] * 100, 2),
            "min_pct": round(vals[0] * 100, 2), "max_pct": round(vals[-1] * 100, 2), "minutos": len(vals)}


# --- CLI ------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="trader-arbitraje-historico", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--moneda", default="BTC")
    ap.add_argument("--fuentes", default=FUENTES_DEFECTO, help="exchange:QUOTE separados por coma")
    ap.add_argument("--desde", required=True, help="AAAA-MM-DD (UTC)")
    ap.add_argument("--dias", type=float, default=7)
    ap.add_argument("--comision", type=float, default=0.001, help="taker por pata (0.001 = 0,1 %%)")
    ap.add_argument("--rebalanceo", type=float, default=5.0, help="bps amortizados por operación")
    ap.add_argument("--pct-volumen", type=float, default=0.01, help="tope de tamaño: fracción del volumen del minuto")
    ap.add_argument("--capital", type=float, default=1000.0, help="tamaño máximo por operación en USD")
    ap.add_argument("--capital-total", type=float, default=10000.0,
                    help="inventario total repartido entre exchanges (mitad USD, mitad moneda)")
    ap.add_argument("--lote-horas", type=float, default=6.0, help="cada cuántas horas se rebalancea")
    ap.add_argument("--krw-usd", type=float, help="KRW por USD fijo (si no, Yahoo diario)")
    ap.add_argument("--con-corea", action="store_true",
                    help="permitir operar exchanges coreanos en la simulación (exigen cuenta bancaria coreana)")
    ap.add_argument("--cache", default="velas_cache")
    ap.add_argument("--json", help="guardar el resultado en este archivo")
    try:  # acentos bien en la consola de Windows (también en --help)
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    a = ap.parse_args(argv)

    desde = datetime.strptime(a.desde, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    hasta = desde + timedelta(days=a.dias)
    d_ms, h_ms = int(desde.timestamp() * 1000), int(hasta.timestamp() * 1000)
    quotes, series, avisos = {}, {}, []
    for f in a.fuentes.split(","):
        ex, q = f.strip().split(":")
        sim = f"{a.moneda}/{q}"
        t0 = time.time()
        try:
            v = descargar_velas(ex, sim, d_ms, h_ms, Path(a.cache))
        except Exception as e:
            avisos.append(f"{ex} {sim}: {type(e).__name__}: {str(e)[:120]}")
            continue
        cobertura = len(v) / max(1, (h_ms - d_ms) / MINUTO_MS)
        print(f"{ex} {sim}: {len(v)} velas ({cobertura:.0%} del periodo) en {time.time() - t0:.0f}s", flush=True)
        if cobertura < 0.2:
            avisos.append(f"{ex} {sim}: solo {cobertura:.0%} de cobertura, se descarta")
            continue
        series[ex], quotes[ex] = v, q
    krw = fx_krw_diario(desde, hasta) if "KRW" in quotes.values() and not a.krw_usd else {}
    usd = a_usd(series, quotes, krw, a.krw_usd)
    coreanos = {e for e, q in quotes.items() if q == "KRW"}

    def sim(exs: set[str]) -> dict:
        return simular({e: usd[e] for e in exs}, a.comision, a.rebalanceo / 1e4, a.pct_volumen, a.capital,
                       quotes, a.capital_total, a.lote_horas, a.moneda)

    no_kr = {e for e in usd if e not in coreanos}
    res = {
        "moneda": a.moneda, "desde": a.desde, "dias": a.dias,
        "supuestos": {"comision_por_pata": a.comision, "rebalanceo_bps": a.rebalanceo,
                      "pct_volumen": a.pct_volumen, "max_por_operacion_usd": a.capital,
                      "capital_total_usd": a.capital_total, "rebalanceo_cada_horas": a.lote_horas,
                      "usdt_es_usd": True, "corea_operable": a.con_corea},
        "sin_corea": sim(no_kr),
        # Sin mezclar USDT con USD: el diferencial USDT/USD no es arbitraje capturable con este método.
        "solo_usd": sim({e for e in no_kr if quotes[e] == "USD"}),
        "primas_corea": {e: prima(usd, e, sorted(no_kr)) for e in coreanos},
        "avisos": avisos + ["Cota optimista: cierres de vela, no precios ejecutables; sin spread ni profundidad.",
                            "Bitfinex 2017-18 cotizaba con prima por problemas para retirar USD: no era capturable."],
    }
    if coreanos and a.con_corea:
        res["con_corea"] = sim(set(usd))
    texto = json.dumps(res, indent=2, ensure_ascii=False)
    print(texto)
    if a.json:
        Path(a.json).write_text(texto, encoding="utf-8")


if __name__ == "__main__":
    main()
