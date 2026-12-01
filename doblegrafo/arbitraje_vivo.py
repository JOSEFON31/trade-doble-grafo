"""CLI `trader-arbitraje`: escanear, paper trading y repetición de arbitraje con grafos.

Necesita `pip install ccxt` solo para descargar libros en vivo (datos públicos,
sin claves ni cuentas). Nunca envía órdenes.

Ejemplos:
    trader-arbitraje escanear
    trader-arbitraje escanear --exchanges binance,kraken,okx,bybit,kucoin,gateio --monto 500
    trader-arbitraje escanear --inventario          # modo Alameda: saldo ya repartido
    trader-arbitraje escanear --solo-triangular     # sin transferencias entre exchanges
    trader-arbitraje papel --cada 15 --minutos 60 --guardar instantaneas.jsonl
    trader-arbitraje repetir instantaneas.jsonl --inventario
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from .arbitraje import (Arista, Config, Instantanea, Libro, aplicar_arista, construir_grafo, escanear,
                        precios_usd, _clave_ciclo, ciclos_cortos, ciclos_negativos_bellman_ford,
                        _rotar_a_estable, evaluar, mas_cercanos)

EXCHANGES_DEFECTO = "binance,kraken,okx,bybit,kucoin,gateio"
MONEDAS_DEFECTO = "BTC,ETH,SOL,XRP,LTC,DOGE,ADA,TRX,USDT,USDC,EUR,USD"


# --- descarga en vivo (ccxt, datos públicos) ---------------------------------

class Descargador:
    def __init__(self, exchanges: list[str], monedas: set[str], profundidad: int = 20):
        try:
            import ccxt  # noqa: F401
        except ImportError as e:  # pragma: no cover
            raise SystemExit("Falta ccxt: pip install ccxt") from e
        import ccxt
        self.monedas = monedas
        self.profundidad = profundidad
        self.ex = {}
        self.simbolos: dict[str, list[tuple[str, dict]]] = {}
        for eid in exchanges:
            try:
                ex = getattr(ccxt, eid)({"enableRateLimit": True, "timeout": 15000})
                mk = ex.load_markets()
            except Exception as e:
                print(f"[aviso] {eid}: no se pudo cargar ({type(e).__name__}: {e})", file=sys.stderr)
                continue
            sel = [(s, m) for s, m in mk.items()
                   if m.get("spot") and m.get("active") is not False
                   and m.get("base") in monedas and m.get("quote") in monedas]
            self.ex[eid] = ex
            self.simbolos[eid] = sel

    def _libro(self, eid: str, simbolo: str, m: dict) -> Libro | None:
        try:
            ob = self.ex[eid].fetch_order_book(simbolo, limit=self.profundidad)
        except Exception:
            try:
                ob = self.ex[eid].fetch_order_book(simbolo)
            except Exception:
                return None
        bids = [(float(p), float(q)) for p, q, *_ in ob.get("bids", [])[: self.profundidad]]
        asks = [(float(p), float(q)) for p, q, *_ in ob.get("asks", [])[: self.profundidad]]
        if not bids or not asks:
            return None
        return Libro(eid, m["base"], m["quote"], bids, asks, float(m.get("taker") or 0.001), time.time())

    def _de_exchange(self, eid: str, solo: set[tuple[str, str]] | None) -> list[Libro]:
        out = []
        for s, m in self.simbolos[eid]:
            if solo is not None and (m["base"], m["quote"]) not in solo:
                continue
            l = self._libro(eid, s, m)
            if l:
                out.append(l)
        return out

    def instantanea(self, solo: dict[str, set[tuple[str, str]]] | None = None) -> Instantanea:
        """Libros de todos los exchanges (en paralelo, uno por hilo). `solo` limita a ciertos pares."""
        exs = [e for e in self.ex if solo is None or e in solo]
        with ThreadPoolExecutor(max_workers=max(1, len(exs))) as pool:
            partes = pool.map(lambda e: self._de_exchange(e, None if solo is None else solo[e]), exs)
        libros = [l for p in partes for l in p]
        return Instantanea(time.time(), libros)


# --- ejecución simulada honesta -------------------------------------------------

@dataclass
class Pendiente:
    """Un ciclo 'en ejecución' en papel. Cada paso se valora con libros posteriores a la decisión."""
    pasos: list[dict]
    moneda: str
    inicial: float
    cantidad: float
    precio_inicio: float
    t0: float
    eta: float
    idx: int = 0
    log: list[str] = field(default_factory=list)


def _paso_dict(a: Arista) -> dict:
    d = {"tipo": a.tipo, "origen": list(a.origen), "destino": list(a.destino), "minutos": a.minutos}
    if a.libro:
        d["mercado"] = [a.libro.exchange, a.libro.base, a.libro.quote]
    return d


def _avanzar(p: Pendiente, inst: Instantanea, cfg: Config, precio: dict) -> bool | None:
    """Avanza los pasos posibles con esta instantánea. True=terminó, None=falló, False=sigue."""
    indice = {(l.exchange, l.base, l.quote): l for l in inst.libros}
    while p.idx < len(p.pasos) and inst.ts >= p.eta:
        s = p.pasos[p.idx]
        if s["tipo"] == "transferir":
            a = Arista(tuple(s["origen"]), tuple(s["destino"]), "transferir", None, 1.0, s["minutos"])
        else:
            l = indice.get(tuple(s["mercado"]))
            if l is None:
                p.log.append(f"sin libro para {s['mercado']}")
                return None
            a = Arista(tuple(s["origen"]), tuple(s["destino"]), s["tipo"], l, 1.0)
        nueva = aplicar_arista(a, p.cantidad, precio, cfg, con_riesgo=False)
        if nueva is None:
            p.log.append(f"sin profundidad en {a.describir()}")
            return None
        p.log.append(f"{a.describir()}: {p.cantidad:.8g} -> {nueva:.8g}")
        p.cantidad = nueva
        p.idx += 1
        if s["tipo"] == "transferir" and not cfg.inventario:
            p.eta = inst.ts + s["minutos"] * 60
    return p.idx >= len(p.pasos)


class Papel:
    """Paper trading: detecta en una instantánea y ejecuta con las siguientes."""

    def __init__(self, cfg: Config, capital_usd: float = 1000.0, umbral_usd: float = 0.01,
                 latencia_seg: float = 1.0, historial: Path | None = None):
        self.cfg, self.capital, self.umbral, self.latencia = cfg, capital_usd, umbral_usd, latencia_seg
        self.capital_inicial = capital_usd
        self.pendientes: list[Pendiente] = []
        self.historial = historial
        self.stats = {"instantaneas": 0, "con_oportunidad": 0, "ejecutadas": 0, "ganadoras": 0,
                      "fallidas": 0, "esperado_usd": 0.0, "realizado_usd": 0.0}
        self.mejores_bps: list[float] = []

    def _escribir_escaneo(self, fila: dict) -> None:
        if self.historial:
            self._csv(self.historial.with_name(self.historial.stem + "_escaneos.csv"), fila)

    def _escribir(self, fila: dict) -> None:
        if self.historial:
            self._csv(self.historial, fila)

    @staticmethod
    def _csv(ruta: Path, fila: dict) -> None:
        nuevo = not ruta.exists()
        with ruta.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(fila))
            if nuevo:
                w.writeheader()
            w.writerow(fila)

    def detectar(self, inst: Instantanea) -> tuple[Pendiente, dict] | None:
        self.stats["instantaneas"] += 1
        nodos, aristas, precio = construir_grafo(inst, self.cfg)
        ciclos = {}
        for c in ciclos_negativos_bellman_ford(nodos, aristas) + ciclos_cortos(nodos, aristas, self.cfg.max_saltos):
            ciclos.setdefault(_clave_ciclo(c), _rotar_a_estable(c))
        ops = sorted(((evaluar(c, precio, self.cfg), c) for c in ciclos.values()),
                     key=lambda x: x[0].mejor_usd, reverse=True)
        if ops and ops[0][0].mejor_usd > 0:
            ref = ops[0][0]
        else:
            cerca = mas_cercanos(nodos, aristas, precio, self.cfg, n=1)
            ref = cerca[0] if cerca else None
        if ref is not None:
            self.mejores_bps.append(ref.mejor_bps if ref.mejor_usd > 0 else ref.bruto_bps)
        self._escribir_escaneo({"hora": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(inst.ts)),
                                "libros": len(inst.libros),
                                "mejor_bps": "" if ref is None else round(self.mejores_bps[-1], 2),
                                "rentable": bool(ops and ops[0][0].mejor_usd > self.umbral),
                                "ciclo": "" if ref is None else " | ".join(ref.pasos)})
        if not ops or ops[0][0].mejor_usd <= self.umbral:
            return None
        self.stats["con_oportunidad"] += 1
        if self.pendientes:  # un solo ciclo a la vez con el capital disponible
            return None
        op, ciclo = ops[0]
        tam = min(op.mejor_tamano_usd, self.capital)
        moneda = ciclo[0].origen[1]
        inicial = tam / precio[moneda]
        p = Pendiente([_paso_dict(a) for a in ciclo], moneda, inicial, inicial, precio[moneda],
                      inst.ts, inst.ts + self.latencia)
        esperado = op.por_tamano.get(tam)
        if esperado is None:
            esperado = op.mejor_usd * tam / op.mejor_tamano_usd
        self.pendientes.append(p)
        return p, {"esperado_usd": esperado, "tamano_usd": tam, "pasos": " | ".join(op.pasos)}

    def avanzar(self, inst: Instantanea, esperado: dict[int, dict]) -> None:
        precio = precios_usd(inst.libros)
        for p in list(self.pendientes):
            r = _avanzar(p, inst, self.cfg, precio)
            if r is False:
                continue
            self.pendientes.remove(p)
            meta = esperado.pop(id(p), {})
            if r is None:
                self.stats["fallidas"] += 1
                realizado = None
            else:
                realizado = (p.cantidad - p.inicial) * precio.get(p.moneda, p.precio_inicio)
                self.stats["ejecutadas"] += 1
                self.stats["ganadoras"] += realizado > 0
                self.stats["realizado_usd"] += realizado
                self.capital += realizado
            self.stats["esperado_usd"] += meta.get("esperado_usd", 0.0)
            self._escribir({
                "detectado": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(p.t0)),
                "segundos": round(inst.ts - p.t0, 1), "tamano_usd": round(meta.get("tamano_usd", 0), 2),
                "esperado_usd": round(meta.get("esperado_usd", 0), 4),
                "realizado_usd": "" if realizado is None else round(realizado, 4),
                "capital_usd": round(self.capital, 4), "pasos": meta.get("pasos", ""),
                "detalle": " ; ".join(p.log)})

    def resumen(self) -> dict:
        s = dict(self.stats)
        b = sorted(self.mejores_bps)
        s["capital_inicial_usd"] = self.capital_inicial
        s["capital_final_usd"] = round(self.capital, 4)
        s["realizado_usd"] = round(s["realizado_usd"], 4)
        s["esperado_usd"] = round(s["esperado_usd"], 4)
        s["pendientes_sin_cerrar"] = len(self.pendientes)
        if b:
            s["mejor_ciclo_bps_mediana"] = round(b[len(b) // 2], 2)
            s["mejor_ciclo_bps_max"] = round(b[-1], 2)
        return s


def correr_papel(fuente, cfg: Config, papel: Papel, refetch=None) -> dict:
    """`fuente` itera instantáneas. `refetch(pend)` (en vivo) baja de nuevo solo los libros del ciclo."""
    esperado: dict[int, dict] = {}
    for inst in fuente:
        papel.avanzar(inst, esperado)
        det = papel.detectar(inst)
        if det:
            p, meta = det
            esperado[id(p)] = meta
            if refetch:  # en vivo: ejecutar contra libros bajados DESPUÉS de decidir
                time.sleep(papel.latencia)
                papel.avanzar(refetch(p), esperado)
    return papel.resumen()


# --- CLI ------------------------------------------------------------------------

def _config(a) -> Config:
    cfg = Config(monto_usd=a.monto, inventario=a.inventario, costo_rebalanceo=a.rebalanceo / 1e4,
                 z_riesgo=a.z, transferencias=not a.solo_triangular, max_saltos=a.saltos,
                 excluir_restringidos=a.sin_restringidos)
    if a.retiros:
        extra = json.loads(Path(a.retiros).read_text(encoding="utf-8"))
        cfg.retiros.update({k: tuple(v) for k, v in extra.items()})
    return cfg


def _imprimir(res: dict) -> None:
    print(f"Modo: {res['modo']} | exchanges: {', '.join(res['exchanges'])} | "
          f"nodos {res['nodos']}, aristas {res['aristas']}")
    print(f"Ciclos negativos (Bellman-Ford): {res['ciclos_bellman_ford']} | candidatos: {res['ciclos_candidatos']} | "
          f"rentables tras costos: {res['rentables_tras_costos']}")
    for o in res["oportunidades"]:
        print(f"\n  {o['mejor_usd']:+.4f} USD con {o['mejor_tamano_usd']} USD ({o['mejor_bps']:+.1f} bps; "
              f"bruto a tamaño ref {o['bruto_bps']:+.1f} bps; tránsito {o['minutos']:.0f} min)")
        for p in o["pasos"]:
            print(f"     - {p}")
        for r in o["restricciones"]:
            print(f"     ! {r}")
    if not res["oportunidades"] and res["mas_cercanas_sin_ganancia"]:
        print("\nNada rentable. Lo más cercano:")
        for o in res["mas_cercanas_sin_ganancia"]:
            print(f"  {o['bruto_bps']:+.1f} bps: {' | '.join(o['pasos'])}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="trader-arbitraje", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("accion", choices=["escanear", "papel", "repetir"])
    ap.add_argument("archivo", nargs="?", help="JSONL de instantáneas (para repetir)")
    ap.add_argument("--exchanges", default=EXCHANGES_DEFECTO)
    ap.add_argument("--monedas", default=MONEDAS_DEFECTO)
    ap.add_argument("--monto", type=float, default=100.0, help="tamaño de referencia USD para las aristas")
    ap.add_argument("--inventario", action="store_true", help="modo Alameda: saldo ya colocado en cada exchange")
    ap.add_argument("--rebalanceo", type=float, default=5.0, help="costo de rebalanceo en bps (modo inventario)")
    ap.add_argument("--solo-triangular", action="store_true", help="sin transferencias entre exchanges")
    ap.add_argument("--sin-restringidos", action="store_true", help="excluir exchanges que exigen residencia")
    ap.add_argument("--z", type=float, default=1.0, help="desviaciones de precio a cubrir en tránsito")
    ap.add_argument("--saltos", type=int, default=4)
    ap.add_argument("--retiros", help='JSON {"BTC": [comision, minutos], ...} para sobrescribir')
    ap.add_argument("--profundidad", type=int, default=20)
    ap.add_argument("--cada", type=float, default=15.0, help="segundos entre instantáneas (papel)")
    ap.add_argument("--minutos", type=float, default=60.0, help="duración del paper trading")
    ap.add_argument("--capital", type=float, default=1000.0)
    ap.add_argument("--latencia", type=float, default=1.0, help="segundos entre decidir y ejecutar")
    ap.add_argument("--guardar", help="guardar instantáneas en este JSONL")
    ap.add_argument("--historial", default="arbitraje_historial.csv")
    ap.add_argument("--json", action="store_true")
    try:  # acentos bien en la consola de Windows (también en --help)
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    a = ap.parse_args(argv)
    cfg = _config(a)

    if a.accion == "repetir":
        if not a.archivo:
            ap.error("repetir necesita el archivo JSONL")
        def fuente():
            with open(a.archivo, encoding="utf-8") as f:
                for linea in f:
                    if linea.strip():
                        yield Instantanea.de_dict(json.loads(linea))
        papel = Papel(cfg, a.capital, latencia_seg=a.latencia, historial=Path(a.historial))
        print(json.dumps(correr_papel(fuente(), cfg, papel), indent=2, ensure_ascii=False))
        return

    monedas = {m.strip().upper() for m in a.monedas.split(",") if m.strip()}
    d = Descargador([e.strip() for e in a.exchanges.split(",") if e.strip()], monedas, a.profundidad)

    def guardar(inst: Instantanea) -> Instantanea:
        if a.guardar:
            with open(a.guardar, "a", encoding="utf-8") as f:
                f.write(json.dumps(inst.a_dict()) + "\n")
        return inst

    if a.accion == "escanear":
        res = escanear(guardar(d.instantanea()), cfg)
        print(json.dumps(res, indent=2, ensure_ascii=False) if a.json else "", end="")
        if not a.json:
            _imprimir(res)
        return

    fin = time.time() + a.minutos * 60

    def fuente():
        while time.time() < fin:
            t = time.time()
            inst = guardar(d.instantanea())
            dur = inst.ts - t
            aviso = (f" (más lento que --cada {a.cada:g}s: reduce --exchanges o --monedas)"
                     if dur > a.cada else "")
            print(f"[{time.strftime('%H:%M:%S')}] {len(inst.libros)} libros en {dur:.1f}s{aviso}", flush=True)
            yield inst
            time.sleep(max(0.0, a.cada - (time.time() - t)))

    def refetch(p: Pendiente) -> Instantanea:
        solo: dict[str, set[tuple[str, str]]] = {}
        for s in p.pasos:
            if "mercado" in s:
                ex, b, q = s["mercado"]
                solo.setdefault(ex, set()).add((b, q))
        return guardar(d.instantanea(solo))

    papel = Papel(cfg, a.capital, latencia_seg=a.latencia, historial=Path(a.historial))
    print(json.dumps(correr_papel(fuente(), cfg, papel, refetch), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
