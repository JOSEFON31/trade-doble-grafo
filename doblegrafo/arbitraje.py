"""Grafo de arbitraje entre monedas y exchanges (solo simulación).

Cada nodo es (exchange, moneda): "BTC en binance" y "BTC en kraken" son nodos
distintos. Las aristas son las formas reales de convertir uno en otro:

* **Operar** dentro de un exchange: vender BASE por QUOTE contra los bids, o
  comprar BASE con QUOTE contra los asks. La tasa sale de recorrer el libro de
  órdenes para el tamaño pedido (no del precio de la punta) y descuenta la
  comisión taker.
* **Transferir** la misma moneda a otro exchange: descuenta la comisión fija de
  retiro y una penalización por riesgo de precio mientras viaja
  (z · volatilidad · raíz del tiempo de tránsito).
* **Modo inventario** (lo que hacían las mesas tipo Alameda): tienes saldo ya
  colocado en ambos exchanges, compras en uno y vendes en el otro a la vez, y
  rebalanceas de vez en cuando. La transferencia pasa a costar solo un costo de
  rebalanceo amortizado y no hay espera.

Con peso −log(tasa), un ciclo cuyo producto de tasas es > 1 es un ciclo de peso
negativo. Bellman-Ford los detecta; además se enumeran los ciclos cortos para
ordenarlos. Cada ciclo candidato se vuelve a simular con montos reales (libro,
comisiones fijas) para varios tamaños y se reporta la ganancia neta en USD.

Esto no envía órdenes. No hay nada aquí que toque dinero real ni fondos de
terceros.
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from typing import Iterable

# --- parámetros por defecto (aproximados; cámbialos con un JSON) -------------

ESTABLES = {"USDT", "USDC", "DAI", "FDUSD", "TUSD", "USD"}
FIAT = {"USD", "EUR", "KRW", "JPY", "GBP", "TRY", "BRL", "ARS", "COP", "MXN"}

# Comisión de retiro típica (unidades de la moneda) y minutos hasta acreditarse
# en el destino por la red más barata. Son valores orientativos de 2025-26.
RETIROS_DEFECTO: dict[str, tuple[float, float]] = {
    "BTC": (0.0002, 40), "ETH": (0.0015, 8), "USDT": (1.0, 4), "USDC": (1.0, 4),
    "SOL": (0.01, 2), "XRP": (0.25, 2), "LTC": (0.001, 20), "DOGE": (4.0, 15),
    "ADA": (1.0, 8), "TRX": (1.0, 2), "BNB": (0.0008, 2), "AVAX": (0.01, 2),
    "DOT": (0.1, 5), "LINK": (0.3, 8), "XLM": (0.02, 2), "BCH": (0.0005, 40),
}

# Volatilidad anual aproximada para la penalización de tránsito.
VOL_DEFECTO: dict[str, float] = {
    "BTC": 0.50, "ETH": 0.70, "SOL": 0.90, "XRP": 0.85, "LTC": 0.75, "DOGE": 1.00,
    "ADA": 0.90, "TRX": 0.60, "BNB": 0.60, "AVAX": 0.95, "DOT": 0.85, "LINK": 0.90,
    "XLM": 0.80, "BCH": 0.80,
}

# Exchanges que exigen residencia / cuenta bancaria local (p. ej. Corea: nombre
# real + banco coreano). El "kimchi premium" existe justamente porque el capital
# no puede entrar y salir libremente: verlo en el grafo no significa que sea
# legal o posible para ti operarlo.
RESTRINGIDOS = {
    "upbit": "Corea: exige cuenta bancaria coreana con nombre real",
    "bithumb": "Corea: exige cuenta bancaria coreana con nombre real",
    "coinone": "Corea: exige cuenta bancaria coreana con nombre real",
    "korbit": "Corea: exige cuenta bancaria coreana con nombre real",
    "bitflyer": "Japón: exige residencia y verificación japonesa",
}

MINUTOS_ANIO = 365 * 24 * 60


# --- datos ------------------------------------------------------------------

@dataclass
class Libro:
    """Libro de órdenes de un par en un exchange."""
    exchange: str
    base: str
    quote: str
    bids: list[tuple[float, float]]  # (precio, cantidad), de mayor a menor
    asks: list[tuple[float, float]]  # (precio, cantidad), de menor a mayor
    comision: float = 0.001          # taker, fracción
    ts: float = 0.0                  # segundos epoch

    def a_dict(self) -> dict:
        return {"exchange": self.exchange, "base": self.base, "quote": self.quote,
                "bids": self.bids, "asks": self.asks, "comision": self.comision, "ts": self.ts}

    @classmethod
    def de_dict(cls, d: dict) -> "Libro":
        return cls(d["exchange"], d["base"], d["quote"], [tuple(x) for x in d["bids"]],
                   [tuple(x) for x in d["asks"]], d.get("comision", 0.001), d.get("ts", 0.0))


@dataclass
class Instantanea:
    """Todos los libros vistos en un momento."""
    ts: float
    libros: list[Libro]

    def a_dict(self) -> dict:
        return {"ts": self.ts, "libros": [l.a_dict() for l in self.libros]}

    @classmethod
    def de_dict(cls, d: dict) -> "Instantanea":
        return cls(d["ts"], [Libro.de_dict(x) for x in d["libros"]])


@dataclass
class Config:
    monto_usd: float = 100.0                 # tamaño de referencia para construir las aristas
    inventario: bool = False                 # modo Alameda: saldo ya colocado en cada exchange
    costo_rebalanceo: float = 0.0005         # fracción por transferencia en modo inventario
    z_riesgo: float = 1.0                    # desviaciones de precio a cubrir durante el tránsito
    transferencias: bool = True              # permitir aristas entre exchanges
    max_saltos: int = 4                      # longitud máxima de ciclo a enumerar
    retiros: dict[str, tuple[float, float]] = field(default_factory=lambda: dict(RETIROS_DEFECTO))
    vol: dict[str, float] = field(default_factory=lambda: dict(VOL_DEFECTO))
    excluir_restringidos: bool = False       # quitar exchanges que exigen residencia
    tamanos_usd: tuple[float, ...] = (25, 50, 100, 250, 500, 1000, 2500, 5000, 10000)


# --- precios en USD -----------------------------------------------------------

def _mid(l: Libro) -> float | None:
    if not l.bids or not l.asks:
        return None
    return (l.bids[0][0] + l.asks[0][0]) / 2


def precios_usd(libros: Iterable[Libro]) -> dict[str, float]:
    """Precio aproximado en USD de cada moneda (mediana entre exchanges).

    Empieza con USD = USDT = USDC = 1 y se propaga por los pares con precio medio.
    Solo sirve para convertir tamaños y ganancias a USD, no para decidir nada.
    """
    libros = [l for l in libros if _mid(l)]
    precio: dict[str, float] = {m: 1.0 for m in ("USD", "USDT", "USDC")}
    for _ in range(4):
        estimados: dict[str, list[float]] = {}
        for l in libros:
            m = _mid(l)
            if l.quote in precio and l.base not in ("USD", "USDT", "USDC"):
                estimados.setdefault(l.base, []).append(m * precio[l.quote])
            if l.base in precio and l.quote not in ("USD", "USDT", "USDC"):
                estimados.setdefault(l.quote, []).append(precio[l.base] / m)
        nuevos = {k: statistics.median(v) for k, v in estimados.items() if k not in precio}
        if not nuevos:
            break
        precio.update(nuevos)
    return precio


# --- recorrer el libro ----------------------------------------------------------

def vender(l: Libro, cantidad_base: float) -> float | None:
    """QUOTE recibido al vender `cantidad_base` contra los bids (tras comisión)."""
    restante, recibido = cantidad_base, 0.0
    for precio, cant in l.bids:
        tomo = min(restante, cant)
        recibido += tomo * precio
        restante -= tomo
        if restante <= 1e-15:
            return recibido * (1 - l.comision)
    return None  # no hay profundidad suficiente


def comprar(l: Libro, cantidad_quote: float) -> float | None:
    """BASE recibido al gastar `cantidad_quote` contra los asks (tras comisión)."""
    restante, recibido = cantidad_quote, 0.0
    for precio, cant in l.asks:
        costo_nivel = precio * cant
        if restante <= costo_nivel:
            recibido += restante / precio
            return recibido * (1 - l.comision)
        recibido += cant
        restante -= costo_nivel
    return None


# --- grafo ------------------------------------------------------------------------

Nodo = tuple[str, str]  # (exchange, moneda)


@dataclass
class Arista:
    origen: Nodo
    destino: Nodo
    tipo: str                 # "vender", "comprar", "transferir"
    libro: Libro | None = None
    tasa_ref: float = 0.0     # tasa al tamaño de referencia
    minutos: float = 0.0

    @property
    def peso(self) -> float:
        return -math.log(self.tasa_ref)

    def describir(self) -> str:
        (ea, ma), (eb, mb) = self.origen, self.destino
        if self.tipo == "transferir":
            return f"transferir {ma} {ea}->{eb}"
        return f"{self.tipo} en {ea}: {ma}->{mb}"


def _riesgo_transito(moneda: str, minutos: float, cfg: Config) -> float:
    if moneda in ESTABLES:
        return 0.0
    sigma = cfg.vol.get(moneda, 1.0)
    return cfg.z_riesgo * sigma * math.sqrt(minutos / MINUTOS_ANIO)


def aplicar_arista(a: Arista, cantidad: float, precio: dict[str, float], cfg: Config,
                   con_riesgo: bool = True) -> float | None:
    """Cantidad que llega al destino si entran `cantidad` unidades por la arista.

    `con_riesgo` descuenta el colchón por riesgo de tránsito (para estimar). Al ejecutar en papel se
    pasa False: ahí el riesgo ya se refleja en los precios reales posteriores."""
    if a.tipo == "vender":
        return vender(a.libro, cantidad)
    if a.tipo == "comprar":
        return comprar(a.libro, cantidad)
    moneda = a.origen[1]
    if cfg.inventario:
        return cantidad * (1 - cfg.costo_rebalanceo)
    fija, minutos = cfg.retiros[moneda]
    neto = cantidad - fija
    if con_riesgo:
        neto -= cantidad * _riesgo_transito(moneda, minutos, cfg)
    return neto if neto > 0 else None


def construir_grafo(inst: Instantanea, cfg: Config) -> tuple[list[Nodo], list[Arista], dict[str, float]]:
    libros = [l for l in inst.libros
              if l.bids and l.asks and not (cfg.excluir_restringidos and l.exchange in RESTRINGIDOS)]
    precio = precios_usd(libros)
    aristas: list[Arista] = []
    for l in libros:
        if l.base not in precio or l.quote not in precio:
            continue
        cant_base = cfg.monto_usd / precio[l.base]
        q = vender(l, cant_base)
        if q:
            aristas.append(Arista((l.exchange, l.base), (l.exchange, l.quote), "vender", l, q / cant_base))
        cant_quote = cfg.monto_usd / precio[l.quote]
        b = comprar(l, cant_quote)
        if b:
            aristas.append(Arista((l.exchange, l.quote), (l.exchange, l.base), "comprar", l, b / cant_quote))

    nodos = sorted({a.origen for a in aristas} | {a.destino for a in aristas})
    if cfg.transferencias:
        por_moneda: dict[str, list[str]] = {}
        for ex, m in nodos:
            por_moneda.setdefault(m, []).append(ex)
        for m, exs in por_moneda.items():
            if m in FIAT or m not in cfg.retiros or len(exs) < 2:
                continue  # el fiat no se mueve entre exchanges por cadena
            fija, minutos = cfg.retiros[m]
            for ea in exs:
                for eb in exs:
                    if ea == eb:
                        continue
                    if cfg.inventario:
                        tasa, mins = 1 - cfg.costo_rebalanceo, 0.0
                    else:
                        unidades = cfg.monto_usd / precio[m]
                        tasa = (1 - fija / unidades) - _riesgo_transito(m, minutos, cfg)
                        mins = minutos
                    if tasa > 0:
                        aristas.append(Arista((ea, m), (eb, m), "transferir", None, tasa, mins))
    return nodos, aristas, precio


def ciclos_negativos_bellman_ford(nodos: list[Nodo], aristas: list[Arista], max_ciclos: int = 20) -> list[list[Arista]]:
    """Ciclos de peso negativo (producto de tasas > 1) con Bellman-Ford.

    Tras encontrar uno, se retira su arista más débil y se repite, para sacar
    varios ciclos distintos.
    """
    activas = list(aristas)
    encontrados: list[list[Arista]] = []
    vistos: set[tuple] = set()
    for _ in range(max_ciclos):
        ciclo = _un_ciclo_bf(nodos, activas)
        if not ciclo:
            break
        clave = _clave_ciclo(ciclo)
        if clave not in vistos:
            vistos.add(clave)
            encontrados.append(ciclo)
        peor = max(ciclo, key=lambda a: a.peso)
        activas = [a for a in activas if a is not peor]
    return encontrados


def _un_ciclo_bf(nodos: list[Nodo], aristas: list[Arista]) -> list[Arista] | None:
    dist = {n: 0.0 for n in nodos}  # fuente virtual conectada a todos
    pred: dict[Nodo, Arista] = {}
    x = None
    for _ in range(len(nodos)):
        x = None
        for a in aristas:
            nd = dist[a.origen] + a.peso
            if nd < dist[a.destino] - 1e-12:
                dist[a.destino] = nd
                pred[a.destino] = a
                x = a.destino
        if x is None:
            return None
    for _ in range(len(nodos)):  # caminar hacia atrás hasta caer dentro del ciclo
        x = pred[x].origen
    ciclo, v = [], x
    while True:
        a = pred[v]
        ciclo.append(a)
        v = a.origen
        if v == x:
            break
    ciclo.reverse()
    return ciclo


def _clave_ciclo(ciclo: list[Arista]) -> tuple:
    pasos = [(a.origen, a.destino, a.tipo) for a in ciclo]
    i = pasos.index(min(pasos))
    return tuple(pasos[i:] + pasos[:i])


def ciclos_cortos(nodos: list[Nodo], aristas: list[Arista], max_saltos: int, umbral: float = 0.0) -> list[list[Arista]]:
    """Todos los ciclos simples de hasta `max_saltos` con producto de tasas > 1 + umbral.

    Cada ciclo se cuenta una vez (empieza en su nodo menor)."""
    salientes: dict[Nodo, list[Arista]] = {}
    for a in aristas:
        salientes.setdefault(a.origen, []).append(a)
    limite = -math.log(1 + umbral)
    res: list[list[Arista]] = []

    def dfs(inicio: Nodo, actual: Nodo, camino: list[Arista], peso: float, visitados: set[Nodo]):
        for a in salientes.get(actual, []):
            if a.destino == inicio:
                if peso + a.peso < limite:
                    res.append(camino + [a])
                continue
            if a.destino in visitados or a.destino < inicio or len(camino) + 1 >= max_saltos:
                continue
            visitados.add(a.destino)
            dfs(inicio, a.destino, camino + [a], peso + a.peso, visitados)
            visitados.discard(a.destino)

    for n in nodos:
        dfs(n, n, [], 0.0, {n})
    return res


# --- evaluación con montos reales -------------------------------------------

@dataclass
class Oportunidad:
    pasos: list[str]
    inicio: Nodo
    bruto_bps: float              # producto de tasas al tamaño de referencia, en bps
    mejor_usd: float              # ganancia neta en USD al mejor tamaño probado
    mejor_tamano_usd: float
    mejor_bps: float
    minutos: float               # tiempo total de tránsito
    usa_transferencia: bool
    exchanges: list[str]
    restricciones: list[str]
    por_tamano: dict[float, float]  # tamaño USD -> ganancia USD (None si no hay profundidad)

    def a_dict(self) -> dict:
        return {"pasos": self.pasos, "inicio": list(self.inicio), "bruto_bps": round(self.bruto_bps, 2),
                "mejor_usd": round(self.mejor_usd, 4), "mejor_tamano_usd": self.mejor_tamano_usd,
                "mejor_bps": round(self.mejor_bps, 2), "minutos": self.minutos,
                "usa_transferencia": self.usa_transferencia, "exchanges": self.exchanges,
                "restricciones": self.restricciones}


def simular_ciclo(ciclo: list[Arista], monto_usd: float, precio: dict[str, float], cfg: Config) -> float | None:
    """Ganancia neta en USD de recorrer el ciclo una vez con `monto_usd`."""
    moneda = ciclo[0].origen[1]
    inicial = monto_usd / precio[moneda]
    cant = inicial
    for a in ciclo:
        cant = aplicar_arista(a, cant, precio, cfg)
        if cant is None:
            return None
    return (cant - inicial) * precio[moneda]


def evaluar(ciclo: list[Arista], precio: dict[str, float], cfg: Config) -> Oportunidad:
    bruto = math.exp(-sum(a.peso for a in ciclo)) - 1
    por_tamano = {t: simular_ciclo(ciclo, t, precio, cfg) for t in cfg.tamanos_usd}
    validos = {t: g for t, g in por_tamano.items() if g is not None}
    if validos:
        t_mejor = max(validos, key=validos.get)
        g_mejor = validos[t_mejor]
    else:
        t_mejor, g_mejor = 0.0, 0.0
    exchanges = sorted({a.origen[0] for a in ciclo})
    return Oportunidad(
        pasos=[a.describir() for a in ciclo], inicio=ciclo[0].origen, bruto_bps=bruto * 1e4,
        mejor_usd=g_mejor, mejor_tamano_usd=t_mejor,
        mejor_bps=(g_mejor / t_mejor * 1e4) if t_mejor else 0.0,
        minutos=sum(a.minutos for a in ciclo),
        usa_transferencia=any(a.tipo == "transferir" for a in ciclo), exchanges=exchanges,
        restricciones=[f"{e}: {RESTRINGIDOS[e]}" for e in exchanges if e in RESTRINGIDOS],
        por_tamano=por_tamano)


def _rotar_a_estable(ciclo: list[Arista]) -> list[Arista]:
    """Empieza el ciclo en una moneda estable si pasa por una (más fácil de leer y medir)."""
    for i, a in enumerate(ciclo):
        if a.origen[1] in ESTABLES:
            return ciclo[i:] + ciclo[:i]
    return ciclo


def es_trivial(ciclo: list[Arista]) -> bool:
    """Ida y vuelta sin sentido: usa el mismo mercado dos veces o deshace una transferencia."""
    mercados, transfer = set(), set()
    for a in ciclo:
        if a.libro is not None:
            k = (a.libro.exchange, a.libro.base, a.libro.quote)
            if k in mercados:
                return True
            mercados.add(k)
        else:
            k = (a.origen[1], frozenset((a.origen[0], a.destino[0])))
            if k in transfer:
                return True
            transfer.add(k)
    return False


def mas_cercanos(nodos: list[Nodo], aristas: list[Arista], precio: dict[str, float], cfg: Config,
                 n: int = 3, umbral: float = -0.01) -> list[Oportunidad]:
    """Los `n` ciclos no triviales con mejor tasa bruta, aunque pierdan (hasta −100 bps por defecto)."""
    casi = [c for c in ciclos_cortos(nodos, aristas, cfg.max_saltos, umbral=umbral) if not es_trivial(c)]
    casi.sort(key=lambda c: sum(a.peso for a in c))
    return [evaluar(_rotar_a_estable(c), precio, cfg) for c in casi[:n]]


def escanear(inst: Instantanea, cfg: Config | None = None, top: int = 10) -> dict:
    """Busca arbitraje en una instantánea. Devuelve oportunidades y un resumen honesto."""
    cfg = cfg or Config()
    nodos, aristas, precio = construir_grafo(inst, cfg)
    bf = ciclos_negativos_bellman_ford(nodos, aristas)
    cortos = ciclos_cortos(nodos, aristas, cfg.max_saltos)
    unicos: dict[tuple, list[Arista]] = {}
    for c in bf + cortos:
        unicos.setdefault(_clave_ciclo(c), _rotar_a_estable(c))
    ops = [evaluar(c, precio, cfg) for c in unicos.values()]
    ops.sort(key=lambda o: o.mejor_usd, reverse=True)
    rentables = [o for o in ops if o.mejor_usd > 0]

    # ¿Qué tan cerca estuvo lo mejor? Útil cuando no hay nada (lo normal).
    casi_ops = [] if rentables else mas_cercanos(nodos, aristas, precio, cfg)
    return {
        "ts": inst.ts,
        "nodos": len(nodos), "aristas": len(aristas),
        "exchanges": sorted({n[0] for n in nodos}),
        "ciclos_bellman_ford": len(bf), "ciclos_candidatos": len(ops),
        "rentables_tras_costos": len(rentables),
        "oportunidades": [o.a_dict() for o in ops[:top]],
        "mas_cercanas_sin_ganancia": [o.a_dict() for o in casi_ops],
        "modo": "inventario" if cfg.inventario else ("transferencias" if cfg.transferencias else "solo intra-exchange"),
    }
