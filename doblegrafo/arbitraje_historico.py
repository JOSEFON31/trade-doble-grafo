"""Simulación histórica de arbitraje entre exchanges con velas de 1 minuto (`trader-arbitraje-historico`).

Los libros de órdenes históricos casi nunca son públicos ni gratis. Esto usa lo
que sí lo es: velas de 1 minuto (ccxt `fetch_ohlcv`) de la misma moneda en
varios exchanges. Cada minuto compara precios (en USD) entre todos los pares de
exchanges y simula el modo inventario (estilo Alameda): saldo ya colocado en
ambos lados, compra en el barato y venta en el caro en el mismo minuto, con
comisión taker en las dos patas, un costo de rebalanceo amortizado y un tope de
tamaño como fracción del volumen del minuto.

Es una cota OPTIMISTA, y el informe lo dice:
* el cierre de la vela no es un precio ejecutable (falta el spread bid/ask);
* los cierres de dos exchanges no son del mismo instante (hasta ~1 minuto);
* no hay profundidad: el tope por volumen es una suposición.
Si aun así sale poco, en la realidad sale menos.

USDT se toma como 1 USD (en 2017-18 llegó a desviarse varios %; ese diferencial
no se captura sin convertir USDT↔USD). KRW se convierte con el tipo de cambio
oficial diario (Yahoo, KRW=X) o con --krw-usd fijo.

Ejemplos:
    trader-arbitraje-historico --moneda BTC --desde 2017-12-15 --dias 7
    trader-arbitraje-historico --moneda BTC --desde 2026-11-01 --dias 7 \\
        --fuentes binance:USDT,coinbase:USD,bitstamp:USD,bitfinex:USD,upbit:KRW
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

FUENTES_DEFECTO = "binance:USDT,coinbase:USD,bitstamp:USD,bitfinex:USD,kraken:USD,upbit:KRW"
MINUTO_MS = 60_000


# --- descarga con caché -----------------------------------------------------

def descargar_velas(exchange: str, simbolo: str, desde_ms: int, hasta_ms: int, cache: Path) -> dict[int, tuple[float, float]]:
    """{minuto_ms: (cierre, volumen_base)}. Guarda en CSV para no volver a bajar."""
    ruta = cache / f"{exchange}_{simbolo.replace('/', '-')}_{desde_ms}_{hasta_ms}.csv"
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
        velas = ex.fetch_ohlcv(simbolo, "1m", since=t, limit=1000)
        velas = [v for v in velas if desde_ms <= v[0] < hasta_ms]
        if not velas:
            vacias += 1
            if vacias >= 3:
                break  # el exchange no da historia tan antigua (p. ej. kraken: solo 720 velas)
            t += 1000 * MINUTO_MS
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
            pct_volumen: float, capital: float, excluir_de_inventario: set[str] = frozenset()) -> dict:
    """Modo inventario, una operación por par de exchanges y minuto."""
    exs = sorted(usd)
    minutos = sorted(set().union(*[set(v) for v in usd.values()])) if usd else []
    costo = 2 * comision + rebalanceo
    por_par: dict[str, dict] = {}
    diferenciales: list[float] = []
    total, ops = 0.0, 0
    for t in minutos:
        presentes = [e for e in exs if t in usd[e]]
        for a, b in permutations(presentes, 2):  # comprar en a, vender en b
            pa, va = usd[a][t]
            pb, vb = usd[b][t]
            dif = pb / pa - 1
            if a < b:
                diferenciales.append(abs(dif))
            neto = dif - costo
            if neto <= 0 or a in excluir_de_inventario or b in excluir_de_inventario:
                continue
            tam = min(capital, pct_volumen * min(va * pa, vb * pb))
            if tam < 1:
                continue
            g = tam * neto
            k = f"{a}->{b}"
            s = por_par.setdefault(k, {"minutos": 0, "ganancia_usd": 0.0, "max_dif_pct": 0.0})
            s["minutos"] += 1
            s["ganancia_usd"] += g
            s["max_dif_pct"] = max(s["max_dif_pct"], dif * 100)
            total += g
            ops += 1
    dias = (minutos[-1] - minutos[0]) / 86_400_000 + 1 / 1440 if minutos else 0
    d = sorted(diferenciales)
    q = (lambda p: round(d[min(len(d) - 1, int(p * len(d)))] * 1e4, 2)) if d else (lambda p: None)
    return {
        "exchanges": exs, "minutos": len(minutos), "dias": round(dias, 2),
        "costo_ida_vuelta_bps": round(costo * 1e4, 1),
        "diferencial_bps": {"mediana": q(0.5), "p90": q(0.9), "p99": q(0.99), "max": q(1.0)},
        "minutos_con_ganancia": ops, "ganancia_usd": round(total, 2),
        "ganancia_por_dia_usd": round(total / dias, 2) if dias else 0.0,
        "por_par": {k: {**v, "ganancia_usd": round(v["ganancia_usd"], 2), "max_dif_pct": round(v["max_dif_pct"], 2)}
                    for k, v in sorted(por_par.items(), key=lambda x: -x[1]["ganancia_usd"])[:8]},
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
    ap.add_argument("--krw-usd", type=float, help="KRW por USD fijo (si no, Yahoo diario)")
    ap.add_argument("--con-corea", action="store_true",
                    help="permitir operar exchanges coreanos en la simulación (exigen cuenta bancaria coreana)")
    ap.add_argument("--cache", default="velas_cache")
    ap.add_argument("--json", help="guardar el resultado en este archivo")
    a = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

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
    excl = set() if a.con_corea else coreanos
    res = {
        "moneda": a.moneda, "desde": a.desde, "dias": a.dias,
        "supuestos": {"comision_por_pata": a.comision, "rebalanceo_bps": a.rebalanceo,
                      "pct_volumen": a.pct_volumen, "capital_por_operacion_usd": a.capital,
                      "usdt_es_usd": True, "corea_operable": a.con_corea},
        "sin_corea": simular({e: s for e, s in usd.items() if e not in coreanos},
                             a.comision, a.rebalanceo / 1e4, a.pct_volumen, a.capital),
        "primas_corea": {e: prima(usd, e, [o for o in usd if o not in coreanos]) for e in coreanos},
        "avisos": avisos + ["Cota optimista: cierres de vela, no precios ejecutables; sin spread ni profundidad."],
    }
    if coreanos and a.con_corea:
        res["con_corea"] = simular(usd, a.comision, a.rebalanceo / 1e4, a.pct_volumen, a.capital)
    texto = json.dumps(res, indent=2, ensure_ascii=False)
    print(texto)
    if a.json:
        Path(a.json).write_text(texto, encoding="utf-8")


if __name__ == "__main__":
    main()
